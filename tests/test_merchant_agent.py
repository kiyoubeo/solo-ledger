"""Exhaustive unit and integration tests for Stage 1~3 Merchant Tax Classification Agent."""

import json

import httpx
import pytest

from sololedger.config import company_scope
from sololedger.dashboard import reapply_tax_rules_to_ledger, update_transaction_classification
from sololedger.merchant_agent import (
    build_company_domain_context,
    call_gemini_merchant_agent,
    can_auto_apply_suggestion,
)
from sololedger.models import ReconcileItem, WorkflowResumeRequest
from sololedger.reconciler import reconcile_single_item
from sololedger.tax_engine import (
    build_merchant_cluster_key,
    evaluate_tax_rules,
    generate_default_memo,
    is_uncertain_item_merchant,
    normalize_core_merchant_name,
)
from sololedger.workflow_graph import resume_transaction_workflow, run_transaction_workflow


def _seed_tx(
    cursor,
    *,
    raw_merchant_name: str,
    total_amount: int = 33_000,
    biz_reg_no: str | None = None,
    account_code: str = "999",
    account_name: str = "미분류",
    vat_deduction_type: str = "PENDING",
    counterparty_info: str | None = None,
    transacted_at: str = "2026-11-15 12:30:00",
    card_last4: str = "2949",
) -> int:
    sup = total_amount if vat_deduction_type == "EXEMPT" else int(round(total_amount / 1.1))
    vat = 0 if vat_deduction_type == "EXEMPT" else (total_amount - sup)
    if biz_reg_no:
        cursor.execute(
            "INSERT OR IGNORE INTO merchants (biz_reg_no, merchant_name) VALUES (?, ?)",
            (biz_reg_no, raw_merchant_name),
        )
    cursor.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount,
            account_code, account_name, vat_deduction_type,
            counterparty_info, reconcile_status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'HOMETAX_VERIFIED')
        """,
        (
            card_last4,
            transacted_at,
            raw_merchant_name,
            biz_reg_no,
            total_amount,
            sup,
            vat,
            account_code,
            account_name,
            vat_deduction_type,
            counterparty_info,
        ),
    )
    return int(cursor.lastrowid)


@pytest.mark.parametrize(
    ("merchant_name", "expected_code", "expected_uncertain", "expected_memo_substr"),
    [
        ("서울특별시영등포구시", "822", False, "차량 주차료"),
        ("부산광역시해운대구시설", "822", False, "차량 주차료"),
        ("（주）진에어", "812", False, "항공권 발권"),
        ("티웨이항공 주식회사", "812", False, "항공권 발권"),
        ("수민동 행정복지센터", "831", False, "관공서 제증명"),
        ("양평군청", "831", False, "관공서 제증명"),
        ("주식회사 유피소프트", "999", True, None),
        ("주식회사 비버웍스", "999", True, None),
        ("비플페이 주식회사", "999", True, None),
    ],
)
def test_stage1_truncation_guards_airlines_gov_and_sub_pg_parametrized(
    db_conn,
    merchant_name,
    expected_code,
    expected_uncertain,
    expected_memo_substr,
):
    """[CHK-AGT-01] Verify truncated municipal parking, airline names, gov offices & sub-PG guards."""
    cur = db_conn.cursor()
    assert is_uncertain_item_merchant(merchant_name) is expected_uncertain
    res = evaluate_tax_rules(cur, merchant_name)
    assert res["account_code"] == expected_code
    memo = generate_default_memo(expected_code, merchant_name)
    if expected_memo_substr is None:
        assert memo is None
    else:
        assert expected_memo_substr in (memo or "")


def test_stage1_persisted_hometax_industry_and_normalized_core_propagation(db_conn):
    """[CHK-AGT-01] Verify Hometax 업태/종목 persistence across reapply and core-name propagation."""
    cur = db_conn.cursor()

    # 1. Core normalization merges fullwidth/halfwidth/truncated legal entity variants
    assert normalize_core_merchant_name("（주）오아시스") == "오아시스"
    assert normalize_core_merchant_name("(주)오아시스") == "오아시스"
    assert normalize_core_merchant_name("주식회사 오아시스") == "오아시스"
    assert normalize_core_merchant_name("대원할인마트 주식회") == "대원할인마트"
    assert normalize_core_merchant_name("대원할인마트 주식회사") == "대원할인마트"
    assert build_merchant_cluster_key("（주）오아시스", "1138521083") == "CORENAME:오아시스"

    # 2. Reconcile unknown merchant name WITH Hometax 업태/종목 -> persists into merchant_tax_profiles
    rec_res = reconcile_single_item(
        cur,
        ReconcileItem(
            card_last4="2949",
            approval_no="77889900",
            transacted_at="2026-11-10 11:00:00",
            merchant_name="대림특수상사",
            biz_reg_no="1208147521",
            total_amount=55_000,
            biz_category="도소매",
            biz_item="건축자재 및 철물",
        ),
    )
    tx_ht = int(rec_res["tx_id"])

    # Force revert to 999 and run reapply_tax_rules_to_ledger WITHOUT passing biz_category/biz_item
    cur.execute(
        "UPDATE card_transactions SET account_code = '999', account_name = '미분류', "
        "counterparty_info = NULL WHERE tx_id = ?",
        (tx_ht,),
    )
    reapply_out = reapply_tax_rules_to_ledger(cur)
    assert reapply_out["reclassified_count"] >= 1
    restored = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_ht,)).fetchone())
    assert restored["account_code"] == "501"
    assert restored["account_name"] == "원재료비"

    # 3. Core-name propagation updates fullwidth/halfwidth variants WITHOUT polluting shared PG biz_reg_no
    tx_oa_full = _seed_tx(cur, raw_merchant_name="（주）오아시스", biz_reg_no="1138521083", total_amount=22_000)
    tx_oa_half = _seed_tx(cur, raw_merchant_name="(주)오아시스", biz_reg_no="1138521083", total_amount=33_000)
    tx_other_kcp = _seed_tx(
        cur, raw_merchant_name="연세대학교 연세유업", biz_reg_no="1138521083", total_amount=44_000
    )

    upd = update_transaction_classification(
        cur,
        tx_id=tx_oa_full,
        account_code="811",
        counterparty_info="현장 간식 구입",
        apply_to_same_merchant=True,
    )
    assert upd["propagated_merchant_count"] == 1

    half_after = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_oa_half,)).fetchone()
    )
    other_after = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_other_kcp,)).fetchone()
    )
    assert half_after["account_code"] == "811"
    assert half_after["counterparty_info"] == "현장 간식 구입"
    assert other_after["account_code"] == "999"

    # Learned priority-5 rule also matches future variant '주식회사 오아시스' via core-name match
    future_eval = evaluate_tax_rules(cur, "주식회사 오아시스")
    assert future_eval["account_code"] == "811"


@pytest.mark.parametrize("company_id", ["corporate", "personal"])
@pytest.mark.parametrize("use_search_grounding", [True, False])
@pytest.mark.parametrize(
    "transport_mode",
    ["grounded_ok", "grounding_400_fallback_json", "network_503_offline_fallback"],
)
@pytest.mark.asyncio
async def test_stage2_search_grounding_fallback_and_company_context_parametrized(
    db_conn,
    company_id,
    use_search_grounding,
    transport_mode,
):
    """[CHK-AGT-02] Exhaustively test Search Grounding, 400/503 fallbacks, and company domain context."""
    cur = db_conn.cursor()
    seen_payloads: list[dict] = []

    def _mock_gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        has_tools = "tools" in body

        if transport_mode == "network_503_offline_fallback":
            return httpx.Response(503, json={"error": {"message": "Service Unavailable"}})

        if transport_mode == "grounding_400_fallback_json" and has_tools:
            return httpx.Response(400, json={"error": {"message": "Tools not supported"}})

        fenced_json = (
            "```json\n"
            + json.dumps(
                {
                    "account_code": "822",
                    "vat_deduction_type": "NON_DEDUCTIBLE",
                    "non_deduct_reason": "PASSENGER_CAR",
                    "supply_value": 9091,
                    "vat_amount": 909,
                    "inferred_industry": "빌딩 부설주차장 위탁관리 운영업",
                    "counterparty_info": "차량 주차료",
                    "confidence": 0.92,
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        resp_obj: dict = {
            "candidates": [{"content": {"parts": [{"text": fenced_json}]}}]
        }
        if has_tools:
            resp_obj["candidates"][0]["groundingMetadata"] = {
                "webSearchQueries": ["씨앤에스자산관리 주차장 업종"],
                "groundingChunks": [
                    {
                        "web": {
                            "title": "씨앤에스자산관리 기업정보",
                            "uri": "https://example.com/cns-parking",
                        }
                    }
                ],
            }
        return httpx.Response(200, json=resp_obj)

    transport = httpx.MockTransport(_mock_gemini_handler)

    with company_scope(company_id):
        ctx_text = build_company_domain_context()
        if company_id == "corporate":
            assert "디자인도하다" in ctx_text
            assert "내장목공사" in ctx_text
        else:
            assert "이스케이프디" in ctx_text
            assert "가사경비/인출금" in ctx_text

        result = await call_gemini_merchant_agent(
            cur,
            merchant_name="씨앤에스자산관리",
            total_amount=10_000,
            use_search_grounding=use_search_grounding,
            api_key="test-gemini-key",
            transport=transport,
        )

    assert result["account_code"] == "822"
    assert result["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert result["supply_value"] + result["vat_amount"] == 10_000

    if transport_mode == "network_503_offline_fallback":
        assert result["inference_source"] == "OFFLINE_HEURISTIC"
    elif transport_mode == "grounded_ok" and use_search_grounding:
        assert result["inference_source"] == "GEMINI_GROUNDED"
        assert "씨앤에스자산관리" in (result["grounding_summary"] or "")
        assert len(result["grounding_sources"]) == 1
        assert "tools" in seen_payloads[0]
    else:
        assert result["inference_source"] == "GEMINI_DIRECT"


@pytest.mark.asyncio
async def test_stage2_workflow_graph_900_safety_guard_and_unknown_merchant_interrupt(db_conn):
    """[CHK-AGT-02] Verify 900 household inference never auto-commits without human confirmation."""
    cur = db_conn.cursor()

    # 1. Safety helper invariants (non-medical household stays human-gated; medical/pharmacy auto-excludes)
    assert can_auto_apply_suggestion("900", "미&끼 헤어퍼밍", 0.99) is False
    assert can_auto_apply_suggestion("900", "사랑손약국", 0.95) is True
    assert can_auto_apply_suggestion("900", "부산성소병원", 0.95) is True
    assert can_auto_apply_suggestion("813", "청담일식", 0.99) is False
    assert can_auto_apply_suggestion("999", "미상상호", 0.99) is False
    assert can_auto_apply_suggestion("830", "쿠팡 주식회사", 0.99) is False
    assert can_auto_apply_suggestion("811", "오앤콩", 0.92, 0.85) is True

    # 2a. Non-medical household merchant ('미&끼 헤어퍼밍') triggers HOUSEHOLD_EXPENSE_CONFIRMATION_900 & stays 999
    tx_salon = _seed_tx(cur, raw_merchant_name="미&끼 헤어퍼밍", total_amount=15_400)
    wf_salon = await run_transaction_workflow(cur, tx_salon)
    db_conn.commit()

    assert wf_salon["status"] == "INTERRUPTED"
    assert wf_salon["interrupt_reason"] == "HOUSEHOLD_EXPENSE_CONFIRMATION_900"
    assert wf_salon["suggested_account_code"] == "900"
    db_row = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_salon,)).fetchone())
    assert db_row["account_code"] == "999"

    # Resume confirming 900 -> commits 900 NON_DEDUCTIBLE PERSONAL_USE
    resumed = await resume_transaction_workflow(
        cur,
        tx_salon,
        WorkflowResumeRequest(account_code="900", learn_rule=True),
    )
    db_conn.commit()
    assert resumed["status"] == "COMPLETED"
    assert resumed["account_code"] == "900"
    assert resumed["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert resumed["non_deduct_reason"] == "PERSONAL_USE"

    # 2b. Pharmacy & hospital merchants deterministically auto-commit to 900 경비제외 without interrupting
    for med_name in ("사랑손약국", "부산성소병원", "중곡연세이비인후과의"):
        tx_med = _seed_tx(cur, raw_merchant_name=med_name, total_amount=11_000)
        wf_med = await run_transaction_workflow(cur, tx_med)
        db_conn.commit()
        assert wf_med["status"] == "COMPLETED"
        assert wf_med["account_code"] == "900"
        assert wf_med["vat_deduction_type"] == "NON_DEDUCTIBLE"
        assert wf_med["non_deduct_reason"] == "PERSONAL_USE"

    # 3. Unknown non-PG merchant triggers UNKNOWN_MERCHANT_INDUSTRY_REVIEW (distinct from PG memo)
    tx_unk = _seed_tx(cur, raw_merchant_name="주식회사 알수없는신규법인", total_amount=22_000)
    wf_unk = await run_transaction_workflow(cur, tx_unk)
    assert wf_unk["status"] == "INTERRUPTED"
    assert wf_unk["interrupt_reason"] == "UNKNOWN_MERCHANT_INDUSTRY_REVIEW"


@pytest.mark.parametrize("company_id", ["corporate", "personal"])
@pytest.mark.parametrize(
    "apply_policy",
    ["auto_high_confidence", "queue_only", "deterministic_only"],
)
def test_stage3_batch_classify_and_review_queue_option_matrix(
    client,
    company_id,
    apply_policy,
):
    """[CHK-AGT-03] Exhaustively verify batch-classify policies, queue filters, and review actions."""
    headers = {
        "X-API-Key": "test-secret-key",
        "X-SoloLedger-Company": company_id,
    }

    # Unauthenticated calls must return 401
    assert client.get("/api/v1/workflows/merchants/queue").status_code == 401
    assert client.post("/api/v1/workflows/merchants/batch-classify").status_code == 401
    assert (
        client.post(
            "/api/v1/workflows/merchants/review",
            json={"cluster_keys": ["CORENAME:x"], "action": "dismiss"},
        ).status_code
        == 401
    )

    # Seed 4 distinct merchant patterns via reconcile API in this company's isolated DB:
    # A) High-confidence security service ('에스케이쉴더스 주식회사' -> 831, conf 0.88)
    # B) Household fruit shop variants ('과일쟁이' & '(주)과일쟁이' -> 900 candidate, staged in queue)
    # C) Low-confidence parking management ('씨앤에스자산관리' -> 822 candidate, conf 0.78 -> queued)
    # D) Uncertain PG ('네이버페이' -> 999 -> queued)
    r_seed = client.post(
        "/api/v1/reconcile",
        headers=headers,
        json={
            "items": [
                {
                    "card_last4": "2949",
                    "approval_no": "A10001",
                    "transacted_at": "2026-11-05 10:00:00",
                    "merchant_name": "에스케이쉴더스 주식회사",
                    "total_amount": 55000,
                },
                {
                    "card_last4": "2949",
                    "approval_no": "B10001",
                    "transacted_at": "2026-11-06 11:00:00",
                    "merchant_name": "과일쟁이",
                    "total_amount": 30000,
                },
                {
                    "card_last4": "2949",
                    "approval_no": "B10002",
                    "transacted_at": "2026-11-07 11:00:00",
                    "merchant_name": "（주）과일쟁이",
                    "total_amount": 20000,
                },
                {
                    "card_last4": "2949",
                    "approval_no": "C10001",
                    "transacted_at": "2026-11-08 15:00:00",
                    "merchant_name": "씨앤에스자산관리",
                    "total_amount": 11000,
                },
                {
                    "card_last4": "2949",
                    "approval_no": "D10001",
                    "transacted_at": "2026-11-09 16:00:00",
                    "merchant_name": "네이버페이",
                    "total_amount": 44000,
                },
            ]
        },
    )
    assert r_seed.status_code == 200

    # Check UNANALYZED queue before running batch-classify
    q_init = client.get(
        "/api/v1/workflows/merchants/queue?status_filter=UNANALYZED",
        headers=headers,
    )
    assert q_init.status_code == 200
    assert q_init.json()["company_id"] == company_id
    assert q_init.json()["total_active_999_clusters"] == 4
    assert q_init.json()["total_active_999_tx_count"] == 5

    # Run batch-classify with the parametrized apply_policy
    r_batch = client.post(
        "/api/v1/workflows/merchants/batch-classify",
        headers=headers,
        json={
            "apply_policy": apply_policy,
            "use_search_grounding": False,
            "confidence_threshold": 0.85,
            "year_month": "202611",
        },
    )
    assert r_batch.status_code == 200
    b_data = r_batch.json()
    assert b_data["company_id"] == company_id
    assert b_data["apply_policy"] == apply_policy
    assert b_data["evaluated_clusters"] == 4

    if apply_policy in ("auto_high_confidence", "deterministic_only"):
        # 에스케이쉴더스 (conf 0.88, 831) auto-applies; 과일쟁이(900), 씨앤에스(0.78), 네이버페이(PG) stay queued!
        assert b_data["auto_applied_clusters"] == 1
        assert b_data["auto_applied_tx_count"] == 1
        assert b_data["queued_clusters"] == 3
        assert b_data["queued_tx_count"] == 4
    else:
        # queue_only stages all 4 clusters without mutating the ledger
        assert b_data["auto_applied_clusters"] == 0
        assert b_data["queued_clusters"] == 4
        assert b_data["queued_tx_count"] == 5

    # Verify all 6 status_filter options succeed without error
    for st_opt in ("ALL", "PENDING_REVIEW", "AUTO_APPLIED", "APPROVED", "DISMISSED", "UNANALYZED"):
        r_q = client.get(
            f"/api/v1/workflows/merchants/queue?status_filter={st_opt}",
            headers=headers,
        )
        assert r_q.status_code == 200, f"Failed on status_filter={st_opt}"
        assert r_q.json()["status_filter"] == st_opt

    # Review Action 1: 'approve' on 씨앤에스자산관리 -> updates ledger to 822
    r_app = client.post(
        "/api/v1/workflows/merchants/review",
        headers=headers,
        json={
            "cluster_keys": ["CORENAME:씨앤에스자산관리"],
            "action": "approve",
            "account_code": "822",
            "counterparty_info": "현장 방문 주차비",
            "learn_rule": True,
        },
    )
    assert r_app.status_code == 200
    assert r_app.json()["updated_tx_count"] == 1

    # Review Action 2: 'exclude_900' on 과일쟁이 cluster -> updates BOTH variants (2 rows) to 900!
    r_excl = client.post(
        "/api/v1/workflows/merchants/review",
        headers=headers,
        json={
            "cluster_keys": ["CORENAME:과일쟁이"],
            "action": "exclude_900",
            "learn_rule": True,
        },
    )
    assert r_excl.status_code == 200
    assert r_excl.json()["updated_tx_count"] == 2

    # Review Action 3: 'dismiss' on 네이버페이 -> marks DISMISSED and keeps 999
    r_dis = client.post(
        "/api/v1/workflows/merchants/review",
        headers=headers,
        json={
            "cluster_keys": ["CORENAME:네이버페이"],
            "action": "dismiss",
        },
    )
    assert r_dis.status_code == 200
    assert r_dis.json()["updated_tx_count"] == 0

    q_dis = client.get(
        "/api/v1/workflows/merchants/queue?status_filter=DISMISSED",
        headers=headers,
    )
    assert q_dis.status_code == 200
    assert q_dis.json()["count"] == 1

    # Other company workspace remains completely untouched (0 active clusters)
    other_company = "personal" if company_id == "corporate" else "corporate"
    q_other = client.get(
        "/api/v1/workflows/merchants/queue",
        headers={"X-API-Key": "test-secret-key", "X-SoloLedger-Company": other_company},
    )
    assert q_other.status_code == 200
    assert q_other.json()["total_active_999_clusters"] == 0


def test_stage3_invalid_options_validation_and_dashboard_modal_contract(client):
    """[CHK-AGT-04] Verify HTTP 400 validation guards and dashboard UI progress/modal wiring."""
    headers = {"X-API-Key": "test-secret-key"}

    assert (
        client.get(
            "/api/v1/workflows/merchants/queue?status_filter=INVALID_STATUS",
            headers=headers,
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/workflows/merchants/batch-classify",
            headers=headers,
            json={"apply_policy": "wrong_policy"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/workflows/merchants/batch-classify",
            headers=headers,
            json={"year_month": "202613"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/workflows/merchants/review",
            headers=headers,
            json={"cluster_keys": ["CORENAME:테스트"], "action": "unknown_action"},
        ).status_code
        == 400
    )

    # Seed 1 row and verify 813 approval without attendee memo is blocked with 400
    client.post(
        "/api/v1/reconcile",
        headers=headers,
        json={
            "items": [
                {
                    "card_last4": "2949",
                    "approval_no": "E81301",
                    "transacted_at": "2026-11-12 20:00:00",
                    "merchant_name": "미상고급다이닝",
                    "total_amount": 110000,
                }
            ]
        },
    )
    r_813_no_memo = client.post(
        "/api/v1/workflows/merchants/review",
        headers=headers,
        json={
            "cluster_keys": ["CORENAME:미상고급다이닝"],
            "action": "approve",
            "account_code": "813",
            "counterparty_info": "   ",
        },
    )
    assert r_813_no_memo.status_code == 400

    # Verify dashboard HTML exposes the merchant agent button, modal, and tracked progress handlers
    for path in ("/dashboard/corporate", "/dashboard/personal"):
        resp = client.get(path, headers=headers)
        assert resp.status_code == 200
        html_body = resp.text
        assert 'id="btn-open-merchant-agent-modal"' in html_body
        assert 'id="merchant-agent-modal-backdrop"' in html_body
        assert "function runMerchantBatchClassify()" in html_body
        assert "function reviewSingleMerchantCluster(" in html_body
        assert "function reviewSelectedMerchantClusters(" in html_body
        assert "⏳ 미분류 가맹점 일괄 AI·업종 분류 진행 중..." in html_body
        assert "✅ 상호명 기반 일괄 분류 분석 완료" in html_body
