"""Unit tests for the automated tax classification rule engine."""

import pytest

from sololedger.config import company_scope
from sololedger.dashboard import (
    auto_exclude_medical_pharmacy_transactions,
    reapply_tax_rules_to_ledger,
)
from sololedger.exporters import generate_tax_accountant_pack
from sololedger.models import ReconcileItem
from sololedger.reconciler import reconcile_single_item
from sololedger.scraper_service import generate_electronic_statement_for_tx
from sololedger.tax_engine import (
    calculate_supply_and_vat,
    evaluate_tax_rules,
    generate_default_memo,
    is_medical_or_pharmacy_merchant,
    is_uncertain_item_merchant,
)


def test_rule_pg_ecommerce_unclassified_until_item_confirmed(db_conn):
    cur = db_conn.cursor()
    res = evaluate_tax_rules(cur, "(주)쿠팡")
    assert res["account_code"] == "999"
    assert res["account_name"] == "미분류"
    assert res["vat_deduction_type"] == "PENDING"
    assert res["is_vehicle_expense"] is False
    assert res["require_memo_prompt"] is True
    assert generate_default_memo("999", "(주)쿠팡", True) is None


def test_rule_vehicle_expense_non_deductible(db_conn):
    cur = db_conn.cursor()
    for m_name in (
        "스피드메이트 대전용산점",
        "(주)지오에너지 명장주유소",
        "에이치디현대오일뱅크(주)직영 양화교셀프주유소",
        "아마노코리아(주)",
    ):
        res = evaluate_tax_rules(cur, m_name)
        assert res["account_code"] == "822"
        assert res["account_name"] == "차량유지비"
        assert res["vat_deduction_type"] == "NON_DEDUCTIBLE"
        assert res["non_deduct_reason"] == "PASSENGER_CAR"
        assert res["is_vehicle_expense"] is True
        assert res["require_memo_prompt"] is False

    assert generate_default_memo("822", "(주)지오에너지 명장주유소") == "업무용승용차 주유비"
    assert generate_default_memo("822", "아마노코리아(주)") == "차량 주차료"


def test_rule_saas_subscription(db_conn):
    cur = db_conn.cursor()
    res = evaluate_tax_rules(cur, "OPENAI CHATGPT")
    assert res["account_code"] == "831"
    assert res["account_name"] == "지급수수료"
    assert res["vat_deduction_type"] == "DEDUCTIBLE"
    assert res["require_memo_prompt"] is False


def test_rule_cafe_welfare_prompt(db_conn):
    cur = db_conn.cursor()
    res = evaluate_tax_rules(cur, "스타벅스 강남점")
    assert res["account_code"] == "811"
    assert res["account_name"] == "복리후생비"
    assert res["require_memo_prompt"] is True

    # Convenience store '이마트24' stays 811, whereas hypermarket '(주) 이마트' is 999 미분류
    res_cvs = evaluate_tax_rules(cur, "이마트24 역삼점")
    assert res_cvs["account_code"] == "811"
    res_mart = evaluate_tax_rules(cur, "(주) 이마트")
    assert res_mart["account_code"] == "999"


def test_rule_unclassified_fallback(db_conn):
    cur = db_conn.cursor()
    res = evaluate_tax_rules(cur, "알수없는특수가맹점")
    assert res["account_code"] == "999"
    assert res["account_name"] == "미분류"
    assert res["vat_deduction_type"] == "PENDING"
    assert res["require_memo_prompt"] is True


def test_vat_calculation():
    supply, vat = calculate_supply_and_vat(45000, "DEDUCTIBLE")
    assert supply == 40909
    assert vat == 4091
    assert supply + vat == 45000

    supply_ex, vat_ex = calculate_supply_and_vat(45000, "EXEMPT")
    assert supply_ex == 45000
    assert vat_ex == 0


def test_specific_businesses_vs_uncertain_item_merchants(db_conn):
    """Verify single-purpose businesses classify while uncertain-item marts/malls/PG stay 999."""
    cur = db_conn.cursor()

    # 1. Specific site material & hardware stores (including Daiso) -> 501 원재료비
    for m_name in (
        "성심철물건재",
        "던에드워드페인트강서점",
        "주식회사 유진홈센터 ACE Hardware 용산점",
        "크린대장(주)",
        "주식회사 아성다이소",
        "주식회사\u3000아성다이소",
        "아성다이소",
        "다이소영등포점",
    ):
        assert is_uncertain_item_merchant(m_name) is False
        res = evaluate_tax_rules(cur, m_name)
        assert res["account_code"] == "501"
        assert res["account_name"] == "원재료비"
        assert res["vat_deduction_type"] == "DEDUCTIBLE"
        assert res["require_memo_prompt"] is False

    assert (
        generate_default_memo("501", "성심철물건재")
        == "내장목공사·인테리어 현장 자재 및 공구 구입"
    )
    assert (
        generate_default_memo("501", "주식회사\u3000아성다이소")
        == "내장목공사·인테리어 현장 자재 및 공구 구입"
    )
    assert (
        generate_default_memo("501", "크린대장(주)")
        == "인테리어 현장 준공·마감 청소자재 구입"
    )

    # 2. Specific subcontracting, heavy equipment & freight -> 511 외주용역비
    for s_name in ("개미중기", "지에스건설（주）", "대신택배 강서가양 영업소", "럭키도배건축기술학원"):
        res = evaluate_tax_rules(cur, s_name)
        assert res["account_code"] == "511"
        assert res["account_name"] == "외주용역비"

    assert (
        generate_default_memo("511", "개미중기")
        == "인테리어·목공사 현장 중기·장비 임대료"
    )
    assert (
        generate_default_memo("511", "대신택배 강서가양 영업소")
        == "현장 시공자재 및 디자인 샘플 화물 운송료"
    )

    # 3. Uncertain-item merchants (marts, dept stores, multi-purpose stores, PG, ambiguous) -> 999 미분류
    uncertain_merchants = [
        "（주）이마트",
        "(주)농협유통 하나로마트 부전점",
        "대원할인마트 주식회사",
        "(주)신세계",
        "롯데쇼핑（주）부산점",
        "주식회사 현대백화점 THE HYUNDAI SEOUL(더현대서울)",
        "이케아코리아 유한회사",
        "(주)휴앤디 낙민점",
        "스마트홈",
        "삼성전자판매 주식회사",
        "씨제이올리브영 주식회사",
        "네이버파이낸셜 주식회사",
        "엔에이치엔케이씨피 주식회사",
        "한국정보통신（주）",
        "주식회사스마트로",
        "(주)케이지이니시스",
        "토스페이먼츠 주식회사",
        "(주) 다날",
        "주식회사 우리카드",
        "서울특별시",
        "대한예수교장로회 예봄교회",
        "우리동네 착한정육점",
        "청과 오보소",
    ]
    for u_name in uncertain_merchants:
        assert is_uncertain_item_merchant(u_name) is True
        res = evaluate_tax_rules(cur, u_name, biz_category="소매", biz_item="대형할인점")
        assert res["account_code"] == "999", f"{u_name} should be 999 미분류"
        assert res["account_name"] == "미분류"
        assert res["vat_deduction_type"] == "PENDING"
        assert res["require_memo_prompt"] is True
        assert generate_default_memo("830", u_name) is None


def test_reapply_tax_rules_reverts_unconfirmed_auto_memos_and_keeps_statements(
    db_conn, tmp_path
):
    """Verify reapply_tax_rules_to_ledger reverts over-classified marts while keeping STATEMENT rows."""
    cur = db_conn.cursor()

    cur.execute(
        """
        INSERT INTO merchants (biz_reg_no, merchant_name, tax_type_code, biz_status, is_pg_provider)
        VALUES
            ('2068650913', '(주) 이마트', 'GENERAL', 'ACTIVE', 0),
            ('4118601799', '토스페이먼츠 주식회사', 'GENERAL', 'ACTIVE', 1),
            ('1348739278', '주식회사 카카오모빌리티', 'GENERAL', 'ACTIVE', 1)
        """
    )

    # Row 1: Over-classified Emart row with fabricated auto-memo and no confirmed statement
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '7014', '10000001', '2026-03-29 12:00:00', '(주) 이마트', '2068650913',
            76280, 69345, 6935, '830', '소모품비',
            'DEDUCTIBLE', '현장 시공 부자재·마감용품 및 사무실 소모품 구입', 'HOMETAX_VERIFIED'
        )
        """
    )
    emart_tx_id = int(cur.lastrowid)

    # Row 2: Confirmed e-commerce lighting purchase with STATEMENT evidence
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '7014', '10000002', '2026-03-20 15:00:00', '토스페이먼츠 주식회사', '4118601799',
            159000, 144545, 14455, '999', '미분류',
            'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    stmt_tx_id = int(cur.lastrowid)
    generate_electronic_statement_for_tx(
        cur,
        tx_id=stmt_tx_id,
        item_name="머쉬룸 장스탠드 조명",
        archive_dir=tmp_path,
    )

    # Row 3: Confirmed Kakao Mobility parking statement -> 822 차량유지비 (NON_DEDUCTIBLE)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '7014', '10000003', '2026-03-21 16:00:00', '주식회사 카카오모빌리티', '1348739278',
            9900, 9000, 900, '999', '미분류',
            'PENDING', NULL, 'SMS_ONLY'
        )
        """
    )
    parking_tx_id = int(cur.lastrowid)
    generate_electronic_statement_for_tx(
        cur,
        tx_id=parking_tx_id,
        item_name="T 주차 운임",
        archive_dir=tmp_path,
    )

    reapply_res = reapply_tax_rules_to_ledger(cur)
    assert reapply_res["reclassified_count"] >= 1

    cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (emart_tx_id,))
    emart_row = dict(cur.fetchone())
    assert emart_row["account_code"] == "999"
    assert emart_row["account_name"] == "미분류"
    assert emart_row["vat_deduction_type"] == "PENDING"
    assert emart_row["counterparty_info"] is None

    cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (stmt_tx_id,))
    stmt_row = dict(cur.fetchone())
    assert stmt_row["account_code"] == "501"
    assert stmt_row["account_name"] == "원재료비"
    assert stmt_row["counterparty_info"] == "머쉬룸 장스탠드 조명"

    cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (parking_tx_id,))
    parking_row = dict(cur.fetchone())
    assert parking_row["account_code"] == "822"
    assert parking_row["account_name"] == "차량유지비"
    assert parking_row["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert bool(parking_row["is_vehicle_expense"]) is True


def test_branch_name_false_positives_pg_propagation_guard_and_exempt_sync(db_conn):
    """Verify park-city/stationery fixes, PG propagation guard, 900 exclusion, and EXEMPT sync."""
    from sololedger.dashboard import update_transaction_classification

    cur = db_conn.cursor()

    # 1. Branch names like '연산파크시티점' on cafes -> 811 복리후생비 (NOT 822 차량유지비)
    for cafe_name in ("메가엠지씨커피 연산파크시티점", "컴포즈커피 연산파크시티점"):
        res = evaluate_tax_rules(cur, cafe_name)
        assert res["account_code"] == "811"
        assert res["is_vehicle_expense"] is False

    # 2. '문구야놀자' -> 830 소모품비 (NOT 812 여비교통비)
    res_stat = evaluate_tax_rules(cur, "문구야놀자(연산파크시티점)")
    assert res_stat["account_code"] == "830"

    # 3. Court registry, public parking facility, and plumbing materials
    assert evaluate_tax_rules(cur, "법원행정처")["account_code"] == "831"
    assert evaluate_tax_rules(cur, "서울특별시영등포구시설관리공단")["account_code"] == "822"
    assert evaluate_tax_rules(cur, "주식회사 신호종합배관")["account_code"] == "501"

    # 4. PG / Mart propagation guard: saving 1 Coupang row must NOT overwrite sibling Coupang row
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, reconcile_status
        ) VALUES
            ('2949', '2026-10-10 12:00:00', '쿠팡페이 주식회사', 33000, 30000, 3000,
             '999', '미분류', 'PENDING', 'HOMETAX_VERIFIED'),
            ('2949', '2026-10-12 12:00:00', '쿠팡페이 주식회사', 55000, 50000, 5000,
             '999', '미분류', 'PENDING', 'HOMETAX_VERIFIED')
        """
    )
    cp_rows = cur.execute(
        "SELECT tx_id FROM card_transactions WHERE raw_merchant_name = '쿠팡페이 주식회사' ORDER BY tx_id"
    ).fetchall()
    cp1, cp2 = int(cp_rows[0][0]), int(cp_rows[1][0])

    upd_cp = update_transaction_classification(
        cur, tx_id=cp1, account_code="501", counterparty_info="현장 타카핀", apply_to_same_merchant=True
    )
    assert upd_cp["propagated_merchant_count"] == 0
    cp2_row = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (cp2,)).fetchone())
    assert cp2_row["account_code"] == "999"
    assert cp2_row["counterparty_info"] is None

    # 5. EXEMPT merchant consistency sync + 900 경비제외 protection across reapply
    cur.execute(
        """
        INSERT INTO merchants (biz_reg_no, merchant_name, tax_type_code, biz_status)
        VALUES ('2529202318', '문경청과', 'EXEMPT', 'ACTIVE')
        """
    )
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, reconcile_status
        ) VALUES
            ('2949', '2026-10-19 12:00:00', '문경청과', '2529202318',
             10000, 9091, 909, '999', '미분류', 'DEDUCTIBLE', 'HOMETAX_VERIFIED'),
            ('0445', '2026-05-28 12:00:00', '미&끼 헤어퍼밍', NULL,
             15000, 15000, 0, '999', '미분류', 'EXEMPT', 'HOMETAX_VERIFIED')
        """
    )
    mk_id = int(
        cur.execute("SELECT tx_id FROM card_transactions WHERE raw_merchant_name = '문경청과'").fetchone()[0]
    )
    hair_id = int(
        cur.execute("SELECT tx_id FROM card_transactions WHERE raw_merchant_name = '미&끼 헤어퍼밍'").fetchone()[0]
    )

    excl_res = update_transaction_classification(cur, tx_id=hair_id, account_code="900")
    assert excl_res["account_code"] == "900"
    assert excl_res["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert excl_res["non_deduct_reason"] == "PERSONAL_USE"
    assert excl_res["supply_value"] == 15000
    assert excl_res["vat_amount"] == 0
    assert "사적사용" in (excl_res["counterparty_info"] or "")

    reapply_out = reapply_tax_rules_to_ledger(cur)
    assert reapply_out["exempt_synced_count"] >= 1

    mk_after = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (mk_id,)).fetchone())
    assert mk_after["vat_deduction_type"] == "EXEMPT"
    assert mk_after["supply_value"] == 10000
    assert mk_after["vat_amount"] == 0

    hair_after = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (hair_id,)).fetchone())
    assert hair_after["account_code"] == "900"
    assert hair_after["non_deduct_reason"] == "PERSONAL_USE"


def test_public_transit_fullwidth_taxi_and_memo_override_classification(db_conn, tmp_path):
    """Verify bus/subway postpaid summaries, fullwidth Kakao T taxi, T-money, and memo override -> 812."""
    cur = db_conn.cursor()

    for transit_name in (
        "교통-버스 4건",
        "교통-지하철 8건",
        "대중교통 후불정산",
        "주식회사 티머니모빌리티",
        "모바일티머니_버스1건",
        "카카오Ｔ일반택시＿０",
        "카카오Ｔ택시＿가승인",
        "일반택시_영세_티머니",
        "티머니택시(법인)_4",
    ):
        res = evaluate_tax_rules(cur, transit_name)
        assert res["account_code"] == "812", f"{transit_name} should classify as 812 여비교통비"
        assert res["account_name"] == "여비교통비"
        assert res["vat_deduction_type"] == "NON_DEDUCTIBLE"
        assert res["non_deduct_reason"] == "PASSENGER_TRANSPORT"
        assert res["is_vehicle_expense"] is False

    # Branch names on convenience stores/cafes must NOT false-positive as 812 여비교통비
    for branch_store in ("씨유 한강버스 뚝섬선착장점", "스타벅스 신분당선강남역점", "ＧＳ２５현대강남대로"):
        res_store = evaluate_tax_rules(cur, branch_store)
        assert res_store["account_code"] == "811", f"{branch_store} should stay 811 복리후생비"

    # Kakao Mobility with taxi fare item statement -> 812 여비교통비 (NON_DEDUCTIBLE)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '44347772', '2026-11-17 09:49:00', '주식회사 카카오모빌리티',
            16400, 14909, 1491, '999', '미분류',
            'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    taxi_tx_id = int(cur.lastrowid)
    generate_electronic_statement_for_tx(
        cur,
        tx_id=taxi_tx_id,
        item_name="[주식회사 카카오모빌리티] 택시 운임",
        archive_dir=tmp_path,
    )
    taxi_row = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (taxi_tx_id,)).fetchone()
    )
    assert taxi_row["account_code"] == "812"
    assert taxi_row["account_name"] == "여비교통비"
    assert taxi_row["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert taxi_row["non_deduct_reason"] == "PASSENGER_TRANSPORT"


def test_daiso_reapply_upgrades_unclassified_ledger_rows_to_501(db_conn):
    """Verify existing unclassified Daiso rows upgrade to 501 원재료비 with site material memo."""
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO merchants (biz_reg_no, merchant_name, tax_type_code, biz_status)
        VALUES ('2138152063', '주식회사 아성다이소', 'GENERAL', 'ACTIVE')
        """
    )
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, reconcile_status, exported_year_month
        ) VALUES
            ('1175', NULL, '2026-03-28 12:00:00', '주식회사 아성다이소', '2138152063',
             5000, 4545, 455, '999', '미분류', 'PENDING', 'HOMETAX_VERIFIED', '202603'),
            ('2949', '76353816', '2026-11-27 17:26:00', '주식회사\u3000아성다이소', NULL,
             7000, 6364, 636, '999', '미분류', 'PENDING', 'HOMETAX_VERIFIED', NULL)
        """
    )

    res = reapply_tax_rules_to_ledger(cur)
    assert res["reclassified_count"] == 2
    assert res["auto_memo_filled_count"] == 2

    rows = [
        dict(r)
        for r in cur.execute(
            "SELECT * FROM card_transactions WHERE raw_merchant_name LIKE '%다이소%' ORDER BY tx_id"
        ).fetchall()
    ]
    assert len(rows) == 2
    for row in rows:
        assert row["account_code"] == "501"
        assert row["account_name"] == "원재료비"
        assert row["vat_deduction_type"] == "DEDUCTIBLE"
        assert row["non_deduct_reason"] is None
        assert row["counterparty_info"] == "내장목공사·인테리어 현장 자재 및 공구 구입"


def test_manual_save_uncertain_merchants_auto_memo_and_reapply_preservation(db_conn):
    """Verify manual save of 501/811/812 on PG/marts fills default memo, exits pending, and survives reapply."""
    from sololedger.dashboard import (
        build_dashboard_summary,
        bulk_update_transactions,
        update_transaction_classification,
    )

    cur = db_conn.cursor()

    # 1. Mart/mall food tenants & municipal management corps are NOT treated as uncertain marts
    for cafe_or_food in (
        "바나프레소 롯데마트 서초점",
        "바나프레소\u3000롯데마트",
        "브라운돈까스(롯데마트 서초점)",
    ):
        assert is_uncertain_item_merchant(cafe_or_food) is False
        eval_res = evaluate_tax_rules(cur, cafe_or_food)
        assert eval_res["account_code"] == "811"

    assert is_uncertain_item_merchant("서울특별시성동구도시관리공단") is False
    assert is_uncertain_item_merchant("서울특별시성동구도시") is False
    assert is_uncertain_item_merchant("서울특별시") is True
    assert evaluate_tax_rules(cur, "서울특별시성동구도시관리공단")["account_code"] == "822"

    # 2. Insert PG, mart, unknown-merchant, and entertainment rows in 2026-11
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES
            ('2949', '50100001', '2026-11-04 14:48:00', '네이버페이',
             641644, 583313, 58331, '999', '미분류', 'PENDING', NULL, 'SMS_ONLY'),
            ('2949', '50100002', '2026-11-20 17:17:00', '쿠팡\u3000주식회사',
             28700, 26091, 2609, '999', '미분류', 'PENDING', NULL, 'SMS_ONLY'),
            ('2949', '50100003', '2026-11-21 18:00:00', '쿠팡\u3000주식회사',
             15000, 13636, 1364, '999', '미분류', 'PENDING', NULL, 'SMS_ONLY'),
            ('2949', '50100004', '2026-11-15 12:00:00', '롯데쇼핑(주) 롯데마트 서초점',
             38960, 35418, 3542, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'),
            ('2949', '81100001', '2026-11-16 12:00:00', '（주）이마트',
             15140, 13764, 1376, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'),
            ('2949', '50100005', '2026-11-18 10:00:00', '알수없는특수자재상사',
             55000, 50000, 5000, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'),
            ('2949', '81300001', '2026-11-19 20:00:00', '미상라운지',
             88000, 80000, 8000, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED')
        """
    )
    id_map = {
        r["approval_no"]: int(r["tx_id"])
        for r in cur.execute("SELECT tx_id, approval_no FROM card_transactions").fetchall()
    }

    # Manual save of 501 원재료비 with empty memo on NaverPay, Coupang (#1), and LotteMart
    for app_no in ("50100001", "50100002", "50100004"):
        upd = update_transaction_classification(
            cur,
            tx_id=id_map[app_no],
            account_code="501",
            counterparty_info="",
            apply_to_same_merchant=True,
        )
        assert upd["account_code"] == "501"
        assert upd["account_name"] == "원재료비"
        assert upd["vat_deduction_type"] == "DEDUCTIBLE"
        assert upd["counterparty_info"] == "내장목공사·인테리어 현장 자재 및 공구 구입"
        assert upd["propagated_merchant_count"] == 0

    # Sibling Coupang row (#2) must remain untouched as 999 미분류
    cp_sibling = dict(
        cur.execute(
            "SELECT * FROM card_transactions WHERE tx_id = ?", (id_map["50100003"],)
        ).fetchone()
    )
    assert cp_sibling["account_code"] == "999"
    assert cp_sibling["counterparty_info"] is None

    # Manual save of 811 복리후생비 with empty memo on Emart
    upd_emart = update_transaction_classification(
        cur, tx_id=id_map["81100001"], account_code="811", counterparty_info=""
    )
    assert upd_emart["account_code"] == "811"
    assert upd_emart["counterparty_info"] == "현장 시공·디자인 업무 식대 및 복리후생"

    # Bulk update (apply_to_same_merchant=False) of 501 원재료비 on unknown merchant
    bulk_res = bulk_update_transactions(
        cur,
        tx_ids=[id_map["50100005"]],
        account_code="501",
        counterparty_info=None,
        apply_to_same_merchant=False,
    )
    assert bulk_res["updated_count"] == 1

    # Manual save of 813 기업업무추진비 with empty memo still requires attendee input
    upd_ent = update_transaction_classification(
        cur, tx_id=id_map["81300001"], account_code="813", counterparty_info=""
    )
    assert upd_ent["account_code"] == "813"
    assert upd_ent["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert upd_ent["counterparty_info"] is None

    # Dashboard pending list: saved 501 & 811 rows must exit pending_transactions immediately
    summary = build_dashboard_summary(cur, year_month="202611")
    pending_ids = {int(p["tx_id"]) for p in summary["pending_transactions"]}
    for completed_key in ("50100001", "50100002", "50100004", "81100001", "50100005"):
        assert id_map[completed_key] not in pending_ids
    assert id_map["50100003"] in pending_ids  # Unsaved Coupang sibling
    assert id_map["81300001"] in pending_ids  # 813 missing attendee

    # Reapply rules ('스마트 자동분류 실행') must NOT wipe manually saved 501 / 811 rows back to 999
    reapply_tax_rules_to_ledger(cur)
    for app_no in ("50100001", "50100002", "50100004", "50100005"):
        after_row = dict(
            cur.execute(
                "SELECT * FROM card_transactions WHERE tx_id = ?", (id_map[app_no],)
            ).fetchone()
        )
        assert after_row["account_code"] == "501"
        assert after_row["account_name"] == "원재료비"
        assert after_row["counterparty_info"] == "내장목공사·인테리어 현장 자재 및 공구 구입"

    emart_after = dict(
        cur.execute(
            "SELECT * FROM card_transactions WHERE tx_id = ?", (id_map["81100001"],)
        ).fetchone()
    )
    assert emart_after["account_code"] == "811"
    assert emart_after["counterparty_info"] == "현장 시공·디자인 업무 식대 및 복리후생"


@pytest.mark.parametrize(
    ("merchant_name", "expected_code", "expected_uncertain"),
    [
        # Frequently visited specialty cafes, bakeries & desserts -> 811 복리후생비
        ("옵션스페셜티 서초마제스타점", "811", False),
        ("옵션 서초마제스타", "811", False),
        ("메머드익스프레스 여", "811", False),
        ("（주）학산 테라로사", "811", False),
        ("주식회사 팡뮤제 강", "811", False),
        ("성수동 밀도", "811", False),
        ("아덴시그니처 안락점", "811", False),
        ("아이러니아이보리", "811", False),
        ("요우르", "811", False),
        ("에디션덴마크 녹사평", "811", False),
        ("에슬로우 라운지", "811", False),
        ("엔제리너스 제주공항", "811", False),
        ("설빙 부산안락온천천", "811", False),
        ("주식회사 더베이커스", "811", False),
        ("성수베이킹스튜디오", "811", False),
        ("르빵프레（Ｌｅ Ｐａ", "811", False),
        ("찰찰보리식빵 아차산", "811", False),
        ("쥬씨 서울숲점", "811", False),
        ("뻥튀기공작소 중곡점", "811", False),
        # Frequently visited Korean, Japanese, Chinese, Vietnamese & burger restaurants -> 811
        ("상황버섯 삼계탕", "811", False),
        ("오앤콩", "811", False),
        ("도쿄이찌바 서초점", "811", False),
        ("텐동하나비", "811", False),
        ("번패티번", "811", False),
        ("서청미역서초점", "811", False),
        ("여의도진진", "811", False),
        ("창신동매운족발", "811", False),
        ("육수당", "811", False),
        ("아방궁", "811", False),
        ("사랑밥상", "811", False),
        ("부베트", "811", False),
        ("월래순교자관", "811", False),
        ("소문난 옛날 잔치국수", "811", False),
        ("현이자카야", "811", False),
        ("성수완당 본점", "811", False),
        ("샤브연리지（안락점）", "811", False),
        ("호앙비엣 용산역점", "811", False),
        ("포시애틀 강남직영점", "811", False),
        ("원스타 올드패션드", "811", False),
        ("도야짬뽕 중곡점", "811", False),
        ("사루쇼텐", "811", False),
        ("광화문미진서초점", "811", False),
        ("외백", "811", False),
        ("주식회사 뼈탕집", "811", False),
        ("행복밀", "811", False),
        ("（주）호야쿡스", "811", False),
        # Mart / mall / holding-company food tenants & transit/park branch guards -> 811
        ("모스버거 롯데마트", "811", False),
        ("주식회사 빅바이트컴퍼니 쉐이크쉑 센텀", "811", False),
        ("테라로사 연산파크시티점", "811", False),
        ("엔제리너스 신분당선강남역점", "811", False),
        # Boundary guards: non-F&B lookalikes and bare uncertain retail/PG remain 999 미분류
        ("고밀도산업 주식회사", "999", False),
        ("노브랜드 파주아울렛점", "999", True),
        ("주식회사 빅바이트컴퍼니", "999", True),
        ("롯데쇼핑(주) 롯데마트 서초점", "999", True),
    ],
)
def test_frequent_fnb_merchants_and_tenant_guards_parametrized(
    db_conn, merchant_name, expected_code, expected_uncertain
):
    """Verify frequent F&B merchants, mall food tenants, branch guards, and 999 boundary cases."""
    cur = db_conn.cursor()
    assert is_uncertain_item_merchant(merchant_name) is expected_uncertain
    res = evaluate_tax_rules(cur, merchant_name)
    assert res["account_code"] == expected_code
    if expected_code == "811":
        assert res["account_name"] == "복리후생비"
        assert res["vat_deduction_type"] == "DEDUCTIBLE"
        assert res["is_vehicle_expense"] is False
        assert (
            generate_default_memo("811", merchant_name)
            == "현장 시공·디자인 업무 식대 및 복리후생"
        )
    else:
        assert res["account_name"] == "미분류"
        assert res["vat_deduction_type"] == "PENDING"

    # Also verify reapply_tax_rules_to_ledger upgrades 999 F&B rows to 811 with standard memo
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, reconcile_status
        ) VALUES (
            ?, '99900001', '2026-11-26 18:14:00', ?,
            24000, 21818, 2182, '999', '미분류', 'PENDING', 'HOMETAX_VERIFIED'
        )
        """,
        ("2949", merchant_name),
    )
    tx_id = int(cur.lastrowid)
    reapply_tax_rules_to_ledger(cur)
    after = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,)).fetchone())
    assert after["account_code"] == expected_code
    if expected_code == "811":
        assert after["counterparty_info"] == "현장 시공·디자인 업무 식대 및 복리후생"
    else:
        assert after["counterparty_info"] is None


@pytest.mark.parametrize("company_id", ["corporate", "personal"])
@pytest.mark.parametrize(
    ("merchant_name", "expected_code", "expected_medical"),
    [
        # Pharmacies -> 900 경비제외
        ("사랑손약국", "900", True),
        ("늘봄약국", "900", True),
        ("온누리365약국", "900", True),
        ("온정한약국", "900", True),
        # Hospitals, medical centers, public health & postnatal care -> 900 경비제외
        ("부산성소병원", "900", True),
        ("서울대학교병원", "900", True),
        ("서울의료원", "900", True),
        ("자생한방병원", "900", True),
        ("24시동물병원", "900", True),
        ("강남구보건소", "900", True),
        ("연세산후조리원", "900", True),
        ("한국건강검진센터", "900", True),
        # Clinics, specialties & 10-char truncated card merchant names -> 900 경비제외
        ("비에스정형외과의원", "900", True),
        ("대통한의원", "900", True),
        ("서울바른안과", "900", True),
        ("중곡연세이비인후과의", "900", True),
        ("서울마취통증의학과의", "900", True),
        ("바른이치과", "900", True),
        ("속편한내과", "900", True),
        ("고운세상피부과", "900", True),
        ("소망소아청소년과", "900", True),
        ("미래산부인과", "900", True),
        ("연세정신건강의학과", "900", True),
        # Hospital F&B / bakery / convenience store tenants MUST stay 811 복리후생비
        ("뚜레쥬르 건국대병원", "811", False),
        ("스타벅스 서울대병원점", "811", False),
        ("GS25 삼성서울병원점", "811", False),
        ("파리바게뜨 아산병원점", "811", False),
        # Hospital parking lots MUST stay 822 차량유지비
        ("건국대병원 주차장", "822", False),
        ("아마노코리아 서울대병원", "822", False),
        # Lookalike / boundary guards MUST stay 999 미분류
        ("국내과일 직판장", "999", False),
        ("멸치과자 공방", "999", False),
        ("평안과자점", "999", False),
        ("서울성모병원장례식장", "999", False),
        ("씨제이올리브영 강남점", "999", False),
    ],
)
def test_medical_pharmacy_auto_exclusion_and_hospital_tenant_guards_parametrized(
    db_conn,
    company_id,
    merchant_name,
    expected_code,
    expected_medical,
):
    """[CHK-TAX-02] Verify pharmacy & hospital auto-exclusion (900) and tenant/boundary guards."""
    cur = db_conn.cursor()
    with company_scope(company_id):
        assert is_medical_or_pharmacy_merchant(merchant_name) is expected_medical
        res = evaluate_tax_rules(cur, merchant_name)
        assert res["account_code"] == expected_code

        if expected_code == "900":
            assert res["account_name"] == "경비제외"
            assert res["vat_deduction_type"] == "NON_DEDUCTIBLE"
            assert res["non_deduct_reason"] == "PERSONAL_USE"
            assert res["is_vehicle_expense"] is False
            assert res["require_memo_prompt"] is False

        cur.execute(
            """
            INSERT INTO card_transactions (
                card_last4, approval_no, transacted_at, raw_merchant_name,
                total_amount, supply_value, vat_amount, account_code, account_name,
                vat_deduction_type, reconcile_status
            ) VALUES (
                '2949', '90010001', '2026-11-24 12:00:00', ?,
                10900, 9909, 991, '999', '미분류', 'PENDING', 'HOMETAX_VERIFIED'
            )
            """,
            (merchant_name,),
        )
        tx_id = int(cur.lastrowid)
        reapply_tax_rules_to_ledger(cur)
        after = dict(
            cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,)).fetchone()
        )
        assert after["account_code"] == expected_code
        if expected_code == "900":
            assert after["vat_deduction_type"] == "NON_DEDUCTIBLE"
            assert after["non_deduct_reason"] == "PERSONAL_USE"
            assert "사적사용" in (after["counterparty_info"] or "")


def test_medical_exempt_hometax_reconcile_startup_exclusion_and_tax_pack(db_conn, tmp_path):
    """Verify EXEMPT hospital reconcile, Hometax industry fallback, startup auto-exclude & tax pack."""
    cur = db_conn.cursor()

    # 1. EXEMPT hospital imported via Hometax reconcile -> 900 NON_DEDUCTIBLE PERSONAL_USE with 0 VAT
    rec_hosp = reconcile_single_item(
        cur,
        ReconcileItem(
            card_last4="2949",
            approval_no="H10001",
            transacted_at="2026-09-21 10:33:00",
            merchant_name="부산성소병원",
            biz_reg_no="6058201235",
            total_amount=5_000,
            supply_value=5_000,
            vat_amount=0,
            tax_type_code="EXEMPT",
            biz_category="보건업",
            biz_item="종합병원",
        ),
    )
    hosp_row = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (rec_hosp["tx_id"],)).fetchone()
    )
    assert hosp_row["account_code"] == "900"
    assert hosp_row["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert hosp_row["non_deduct_reason"] == "PERSONAL_USE"
    assert hosp_row["supply_value"] == 5_000
    assert hosp_row["vat_amount"] == 0

    # 2. Obscure merchant name with Hometax 업태/종목 '소매업 / 약국' -> 900 경비제외
    rec_pharm_ind = reconcile_single_item(
        cur,
        ReconcileItem(
            card_last4="2949",
            approval_no="P10002",
            transacted_at="2026-09-15 13:29:00",
            merchant_name="메디팜온누리",
            total_amount=11_000,
            biz_category="소매업",
            biz_item="약국",
        ),
    )
    pharm_row = dict(
        cur.execute(
            "SELECT * FROM card_transactions WHERE tx_id = ?", (rec_pharm_ind["tx_id"],)
        ).fetchone()
    )
    assert pharm_row["account_code"] == "900"
    assert pharm_row["non_deduct_reason"] == "PERSONAL_USE"

    # 3. Legacy 999 pharmacy/clinic rows + bakery tenant in hospital -> startup helper upgrades only medical
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES
            ('2949', 'M20001', '2026-09-18 14:00:00', '중곡연세이비인후과의',
             10900, 10900, 0, '999', '미분류', 'EXEMPT', NULL, 'HOMETAX_VERIFIED'),
            ('2949', 'B20002', '2026-09-07 13:39:00', '뚜레쥬르 건국대병원',
             13100, 11909, 1191, '811', '복리후생비', 'DEDUCTIBLE',
             '현장 시공·디자인 업무 식대 및 복리후생', 'HOMETAX_VERIFIED')
        """
    )
    startup_res = auto_exclude_medical_pharmacy_transactions(cur)
    assert startup_res["updated_count"] == 1

    # 4. Tax pack export puts medical/pharmacy rows in excluded_csv and bakery row in main csv
    pack = generate_tax_accountant_pack(cur, "202609", archive_dir=tmp_path)
    assert pack["exported_count"] == 1
    assert pack["excluded_count"] == 3
    assert pack["excluded_amount"] == 5_000 + 11_000 + 10_900
    assert pack["download_urls"]["excluded_csv"] is not None




