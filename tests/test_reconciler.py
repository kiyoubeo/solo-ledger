"""Unit tests for the 3-stage reconciliation engine."""

from sololedger.models import ReconcileItem
from sololedger.reconciler import reconcile_single_item


def test_reconcile_stage1_approval_no_match(db_conn):
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, reconcile_status
        ) VALUES (
            '1234', '87654321', '2026-10-20 12:00:00', '스타벅스',
            11000, 10000, 1000, '811', '복리후생비', 'DEDUCTIBLE', 'SMS_ONLY'
        )
        """
    )
    tx_id = cur.lastrowid

    item = ReconcileItem(
        card_last4="1234",
        approval_no="87654321",
        transacted_at="2026-10-20 12:05:00",
        merchant_name="스타벅스 코리아",
        biz_reg_no="201-81-21515",
        total_amount=11000,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    res = reconcile_single_item(cur, item)
    assert res["tx_id"] == tx_id
    assert res["action"] == "updated"
    assert res["match_stage"] == "STAGE_1_APPROVAL_NO"

    cur.execute("SELECT biz_reg_no, reconcile_status FROM card_transactions WHERE tx_id = ?", (tx_id,))
    row = cur.fetchone()
    assert row["biz_reg_no"] == "2018121515"
    assert row["reconcile_status"] == "HOMETAX_VERIFIED"


def test_reconcile_stage2_time_window_match_and_simplified_tax_override(db_conn):
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, reconcile_status
        ) VALUES (
            '9876', NULL, '2026-10-20 18:30:00', '동네식당',
            22000, 20000, 2000, '811', '복리후생비', 'DEDUCTIBLE', 'SMS_ONLY'
        )
        """
    )
    tx_id = cur.lastrowid

    # Timestamp 4 minutes later, simplified taxpayer -> should override to NON_DEDUCTIBLE
    item = ReconcileItem(
        card_last4="9876",
        approval_no="99887766",
        transacted_at="2026-10-20 18:34:00",
        merchant_name="동네식당",
        biz_reg_no="123-45-67890",
        total_amount=22000,
        tax_type_code="SIMPLIFIED",
        biz_status="ACTIVE",
    )
    res = reconcile_single_item(cur, item)
    assert res["tx_id"] == tx_id
    assert res["action"] == "updated"
    assert res["match_stage"] == "STAGE_2_AMOUNT_TIME_WINDOW"

    cur.execute(
        "SELECT approval_no, vat_deduction_type, non_deduct_reason FROM card_transactions WHERE tx_id = ?",
        (tx_id,),
    )
    row = cur.fetchone()
    assert row["approval_no"] == "99887766"
    assert row["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert row["non_deduct_reason"] == "SIMPLIFIED_TAX"


def test_reconcile_stage3_force_insert(db_conn):
    cur = db_conn.cursor()
    item = ReconcileItem(
        card_last4="5555",
        approval_no="11223344",
        transacted_at="2026-10-21 15:00:00",
        merchant_name="AWS CLOUD",
        biz_reg_no="999-88-77777",
        total_amount=33000,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    res = reconcile_single_item(cur, item)
    assert res["action"] == "inserted"
    assert res["match_stage"] == "STAGE_3_FORCE_INSERT"

    cur.execute("SELECT account_code, account_name FROM card_transactions WHERE tx_id = ?", (res["tx_id"],))
    row = cur.fetchone()
    assert row["account_code"] == "831"
    assert row["account_name"] == "지급수수료"


def test_reconcile_postpaid_card_issuer_and_transit_detail_merge(db_conn):
    """Verify Hometax issuer row merges 1:1 with postpaid transit/Hi-Pass slip."""
    cur = db_conn.cursor()

    # 1. Hometax row imported first without approval_no -> upgraded when card statement arrives
    hometax_bus = ReconcileItem(
        card_last4="7014",
        approval_no=None,
        transacted_at="2026-10-31 12:00:00",
        merchant_name="주식회사 우리카드",
        biz_reg_no="1018679070",
        total_amount=5700,
        supply_value=5182,
        vat_amount=518,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r1 = reconcile_single_item(cur, hometax_bus)
    assert r1["action"] == "inserted"
    tx_bus_id = r1["tx_id"]

    slip_bus = ReconcileItem(
        card_last4="7014",
        approval_no="80198074",
        transacted_at="2026-10-31 09:10:00",
        merchant_name="교통-버스 4건",
        biz_reg_no=None,
        total_amount=5700,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r2 = reconcile_single_item(cur, slip_bus)
    assert r2["action"] == "updated"
    assert r2["tx_id"] == tx_bus_id

    row_bus = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_bus_id,)).fetchone()
    )
    assert row_bus["raw_merchant_name"] == "교통-버스 4건"
    assert row_bus["approval_no"] == "80198074"
    assert row_bus["biz_reg_no"] == "1018679070"
    assert row_bus["account_code"] == "812"
    assert row_bus["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert row_bus["non_deduct_reason"] == "PASSENGER_TRANSPORT"

    # 2. Card statement imported first -> preserved when Hometax aggregator row arrives later
    slip_hipass = ReconcileItem(
        card_last4="7620",
        approval_no="80831133",
        transacted_at="2026-10-21 12:11:00",
        merchant_name="후불하이패스 1건",
        biz_reg_no=None,
        total_amount=3600,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r3 = reconcile_single_item(cur, slip_hipass)
    assert r3["action"] == "inserted"
    tx_hp_id = r3["tx_id"]

    hometax_hipass = ReconcileItem(
        card_last4="7620",
        approval_no=None,
        transacted_at="2026-10-21 12:00:00",
        merchant_name="주식회사 우리카드",
        biz_reg_no="1018679070",
        total_amount=3600,
        supply_value=3273,
        vat_amount=327,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r4 = reconcile_single_item(cur, hometax_hipass)
    assert r4["action"] == "updated"
    assert r4["tx_id"] == tx_hp_id

    row_hp = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_hp_id,)).fetchone()
    )
    assert row_hp["raw_merchant_name"] == "후불하이패스 1건"
    assert row_hp["approval_no"] == "80831133"
    assert row_hp["biz_reg_no"] == "1018679070"
    assert row_hp["account_code"] == "822"
    assert bool(row_hp["is_vehicle_expense"]) is True


def test_reconcile_bidirectional_coupang_hometax_and_card_slip_merge(db_conn):
    """Verify Coupang Pay (Hometax) and Coupang Corp (Card Slip) merge in either upload order."""
    cur = db_conn.cursor()

    # Case A: Hometax (no approval_no, 12:00:00, 쿠팡페이 주식회사) -> Card Slip (46439734, 16:32:00, 쿠팡　주식회사)
    ht_item = ReconcileItem(
        card_last4="2949",
        approval_no=None,
        transacted_at="2026-10-02 12:00:00",
        merchant_name="쿠팡페이 주식회사",
        biz_reg_no="1208800767",
        total_amount=14420,
        supply_value=13109,
        vat_amount=1311,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r_ht = reconcile_single_item(cur, ht_item)
    assert r_ht["action"] == "inserted"
    tx_a = r_ht["tx_id"]

    slip_item = ReconcileItem(
        card_last4="2949",
        approval_no="46439734",
        transacted_at="2026-10-02 16:32:00",
        merchant_name="쿠팡\u3000주식회사",
        biz_reg_no=None,
        total_amount=14420,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r_slip = reconcile_single_item(cur, slip_item)
    assert r_slip["action"] == "updated"
    assert r_slip["tx_id"] == tx_a

    merged_a = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_a,)).fetchone()
    )
    assert merged_a["raw_merchant_name"] == "쿠팡 주식회사"
    assert merged_a["approval_no"] == "46439734"
    assert merged_a["transacted_at"] == "2026-10-02 16:32:00"
    assert merged_a["biz_reg_no"] == "1208800767"

    # Case B: Reverse order — Card Slip first -> Hometax second
    slip_first = ReconcileItem(
        card_last4="2949",
        approval_no="46577202",
        transacted_at="2026-10-02 16:55:00",
        merchant_name="쿠팡\u3000주식회사",
        biz_reg_no=None,
        total_amount=38900,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r_b1 = reconcile_single_item(cur, slip_first)
    assert r_b1["action"] == "inserted"
    tx_b = r_b1["tx_id"]

    ht_second = ReconcileItem(
        card_last4="2949",
        approval_no=None,
        transacted_at="2026-10-02 12:00:00",
        merchant_name="쿠팡페이 주식회사",
        biz_reg_no="1058765162",
        total_amount=38900,
        supply_value=35364,
        vat_amount=3536,
        tax_type_code="GENERAL",
        biz_status="ACTIVE",
    )
    r_b2 = reconcile_single_item(cur, ht_second)
    assert r_b2["action"] == "updated"
    assert r_b2["tx_id"] == tx_b

    merged_b = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_b,)).fetchone()
    )
    assert merged_b["raw_merchant_name"] == "쿠팡 주식회사"
    assert merged_b["approval_no"] == "46577202"
    assert merged_b["transacted_at"] == "2026-10-02 16:55:00"
    assert merged_b["biz_reg_no"] == "1058765162"

    cnt = cur.execute("SELECT COUNT(*) FROM card_transactions").fetchone()[0]
    assert cnt == 2


def test_deduplicate_ledger_transactions_and_ecommerce_matching(db_conn, tmp_path):
    """Verify existing duplicate Coupang/PG/Email pairs merge cleanly and orphaned HTMLs are pruned."""
    from sololedger.scraper_service import (
        deduplicate_ledger_transactions,
        generate_electronic_statement_for_tx,
        reconcile_scraped_ecommerce_orders,
    )
    from sololedger.sms_parser import register_corp_card, save_corp_card_policy

    cur = db_conn.cursor()
    archive_dir = tmp_path / "archive"
    save_corp_card_policy({"corp_only_mode": True}, archive_dir=archive_dir)
    register_corp_card("2949", issuer="CORP", archive_dir=archive_dir)
    register_corp_card("1175", issuer="WOORI", archive_dir=archive_dir)

    cur.execute(
        "INSERT INTO merchants (biz_reg_no, merchant_name, tax_type_code, biz_status) "
        "VALUES ('1208800767', '쿠팡 주식회사', 'GENERAL', 'ACTIVE')"
    )

    # Pre-existing duplicate pair (#849-style Hometax + #1835-style Card Slip) + EMAIL_ORDER triple
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status, exported_year_month
        ) VALUES (
            '2949', NULL, '2026-10-02 12:00:00', '쿠팡페이 주식회사', '1208800767',
            14420, 13109, 1311, '830', '소모품비', 'DEDUCTIBLE',
            '르그랑 아펠라 SIMPLE 2구 매입콘센트 마그네슘, 4개', 'HOMETAX_VERIFIED', '202610'
        )
        """
    )
    ht_id = int(cur.lastrowid)
    generate_electronic_statement_for_tx(
        cur,
        tx_id=ht_id,
        item_name="르그랑 아펠라 SIMPLE 2구 매입콘센트 마그네슘, 4개",
        line_items=[{"item": "르그랑 아펠라 SIMPLE 2구 매입콘센트 마그네슘, 4개", "qty": 1, "price": 14420}],
        archive_dir=archive_dir,
    )

    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '46439734', '2026-10-02 16:32:00', '쿠팡\u3000주식회사', NULL,
            14420, 13109, 1311, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    slip_id = int(cur.lastrowid)

    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '1175', NULL, '2026-10-02 16:32:18', '쿠팡\u3000주식회사', '1208800767',
            14420, 13109, 1311, '830', '소모품비', 'DEDUCTIBLE',
            '르그랑 아펠라 SIMPLE 2구 매입콘센트 마그네슘, 4개', 'EMAIL_ORDER'
        )
        """
    )

    # Also insert full-width '（주）오아시스' slip to verify e-commerce order shop matching
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '53898197', '2026-07-05 21:31:00', '（주）오아시스', NULL,
            24410, 22191, 2219, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    oasis_id = int(cur.lastrowid)

    dedup_res = deduplicate_ledger_transactions(cur, archive_dir=archive_dir)
    assert dedup_res["merged_count"] == 2

    rows = [dict(r) for r in cur.execute("SELECT * FROM card_transactions ORDER BY tx_id").fetchall()]
    assert len(rows) == 2

    cp_row = next(r for r in rows if r["tx_id"] == slip_id)
    assert cp_row["raw_merchant_name"] == "쿠팡 주식회사"
    assert cp_row["approval_no"] == "46439734"
    assert cp_row["transacted_at"] == "2026-10-02 16:32:00"
    assert cp_row["biz_reg_no"] == "1208800767"
    assert cp_row["account_code"] == "830"
    assert cp_row["exported_year_month"] == "202610"
    assert "르그랑 아펠라" in cp_row["counterparty_info"]

    # Verify orphaned 쿠팡페이 statement file was cleaned up and only 쿠팡 statement remains
    by_card_htmls = list((archive_dir / "normalized" / "by_card").rglob("거래명세서_*.html"))
    assert len(by_card_htmls) == 1
    assert "쿠팡페이" not in by_card_htmls[0].name
    assert "쿠팡_" in by_card_htmls[0].name
    all_norm_htmls = list((archive_dir / "normalized").rglob("거래명세서_*.html"))
    assert all("쿠팡페이" not in f.name for f in all_norm_htmls)

    # Verify full-width '（주）오아시스' matches '오아시스마켓' email order without creating a duplicate
    ecom_res = reconcile_scraped_ecommerce_orders(
        cur,
        "",
        archive_dir=archive_dir,
        orders_list=[
            {
                "주문일시": "2026-07-05 21:31:10",
                "상품명": "쫄깃한 우리밀 쫄면 외 5건",
                "결제금액": 24410,
                "상점명": "오아시스마켓",
                "카드사": "우리법인(2949)",
                "법인카드확정여부": True,
            }
        ],
        auto_create_all=True,
    )
    assert ecom_res["created_count"] == 0
    assert oasis_id in ecom_res["updated_tx_ids"]


def test_auto_process_negative_cancellations_all_five_tiers_and_live_sync(db_conn):
    """Verify all 5 tiers of negative ('- 금액') card cancellation auto-processing, live sync, and audit."""
    import asyncio

    from sololedger.audit_graph import run_pre_export_tax_audit
    from sololedger.dashboard import reapply_tax_rules_to_ledger, update_transaction_classification
    from sololedger.importers import import_and_reconcile_hometax_csv
    from sololedger.reconciler import auto_process_negative_cancellations

    cur = db_conn.cursor()

    # Seed merchants (includingGENERAL & SIMPLIFIED/EXEMPT check)
    cur.executemany(
        "INSERT INTO merchants (biz_reg_no, merchant_name, tax_type_code, biz_status) VALUES (?, ?, ?, ?)",
        [
            ("1058765162", "쿠팡페이 주식회사", "GENERAL", "ACTIVE"),
            ("8158101244", "십일번가 주식회사", "GENERAL", "ACTIVE"),
            ("5248601528", "네이버파이낸셜 주식회사", "GENERAL", "ACTIVE"),
            ("2178114493", "주식회사스마트로", "GENERAL", "ACTIVE"),
            ("2308200679", "영중농협 하나로마트", "GENERAL", "ACTIVE"),
        ],
    )

    # 1. Tier 1 (EXACT_APPROVAL_NO): same approval_no 90001111 (+22,000 / -22,000)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '90001111', '2026-10-01 10:15:00', '쿠팡 주식회사', '1058765162',
            22000, 20000, 2000, '501', '원재료비', 'DEDUCTIBLE', '현장 타카핀 세트', 'HOMETAX_VERIFIED'
        )
        """
    )
    t1_pos_id = int(cur.lastrowid)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '90001111', '2026-10-01 12:00:00', '쿠팡페이 주식회사', '1058765162',
            -22000, -20000, -2000, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t1_neg_id = int(cur.lastrowid)

    # 2a. Tier 2 (EXACT_SINGLE_OFFSET - classified counterpart): Coupang +38,900 <-> Coupay -38,900
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '46577202', '2026-10-02 16:55:00', '쿠팡 주식회사', '1058765162',
            38900, 35364, 3536, '830', '소모품비', 'DEDUCTIBLE',
            '퓨레코 스탠다드 싱크대 올스텐배수구 교체 세트', 'HOMETAX_VERIFIED'
        )
        """
    )
    t2_pos_id = int(cur.lastrowid)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', NULL, '2026-10-02 12:00:00', '쿠팡페이 주식회사', '1058765162',
            -38900, -35364, -3536, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t2_neg_id = int(cur.lastrowid)

    # 2b. Tier 2 (EXACT_SINGLE_OFFSET - BOTH 999 unclassified pair): Hanaro Mart +62,630 <-> -62,630
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '71566053', '2026-10-18 12:25:00', '영중농협 하나로마트', '2308200679',
            62630, 56936, 5694, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t2b_pos_id = int(cur.lastrowid)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', NULL, '2026-10-18 12:00:00', '영중농협 하나로마트', '2308200679',
            -62630, -56936, -5694, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t2b_neg_id = int(cur.lastrowid)

    # 3. Tier 3 (SPLIT_GROUP_OFFSET): 11st +105,800 <-> (-92,590 + -13,210)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', '42528487', '2026-10-13 14:45:00', '십일번가 주식회사', '8158101244',
            105800, 96182, 9618, '830', '소모품비', 'DEDUCTIBLE',
            '[더엠제이] 2026-10-13 주문번호 20261013108321467', 'HOMETAX_VERIFIED'
        )
        """
    )
    t3_pos_id = int(cur.lastrowid)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', NULL, '2026-10-13 12:00:00', '십일번가 주식회사', '8158101244',
            -92590, -84173, -8417, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t3_neg1_id = int(cur.lastrowid)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '2949', NULL, '2026-10-13 12:00:00', '십일번가 주식회사', '8158101244',
            -13210, -12009, -1201, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t3_neg2_id = int(cur.lastrowid)

    # 4. Tier 4 (PARTIAL_REFUND_OFFSET): Smartro SRT ticket +49,400 (812 NON_DEDUCTIBLE) <-> -47,300 refund
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, non_deduct_reason, counterparty_info, reconcile_status
        ) VALUES (
            '1175', NULL, '2026-10-05 12:00:00', '주식회사스마트로', '2178114493',
            49400, 44909, 4491, '812', '여비교통비', 'NON_DEDUCTIBLE', 'PASSENGER_TRANSPORT',
            '[(주)이네이블] SRT 승차권 예매', 'HOMETAX_VERIFIED'
        )
        """
    )
    t4_pos_id = int(cur.lastrowid)
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '1175', NULL, '2026-10-08 12:00:00', '주식회사스마트로', '2178114493',
            -47300, -43000, -4300, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t4_neg_id = int(cur.lastrowid)

    # 5. Tier 5 (STANDALONE_CANCEL_FALLBACK): prior-year NaverPay refund -8,900 with no positive row
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name, biz_reg_no,
            total_amount, supply_value, vat_amount, account_code, account_name,
            vat_deduction_type, counterparty_info, reconcile_status
        ) VALUES (
            '7014', NULL, '2026-10-03 12:00:00', '네이버파이낸셜 주식회사', '5248601528',
            -8900, -8091, -809, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
        )
        """
    )
    t5_neg_id = int(cur.lastrowid)

    outcome = auto_process_negative_cancellations(cur)
    assert outcome["processed_negative_count"] == 7
    assert outcome["paired_positive_count"] == 1
    assert outcome["tier_breakdown"]["EXACT_APPROVAL_NO"] == 1
    assert outcome["tier_breakdown"]["EXACT_SINGLE_OFFSET"] == 2
    assert outcome["tier_breakdown"]["SPLIT_GROUP_OFFSET"] == 2
    assert outcome["tier_breakdown"]["PARTIAL_REFUND_OFFSET"] == 1
    assert outcome["tier_breakdown"]["STANDALONE_CANCEL_FALLBACK"] == 1

    # Check Tier 1..5 DB states
    r_t1 = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (t1_neg_id,)).fetchone())
    assert r_t1["account_code"] == "501"
    assert f"#{t1_pos_id}" in r_t1["counterparty_info"]

    r_t2 = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (t2_neg_id,)).fetchone())
    assert r_t2["account_code"] == "830"
    assert r_t2["vat_deduction_type"] == "DEDUCTIBLE"
    assert f"#{t2_pos_id}" in r_t2["counterparty_info"]

    r_t2b_p = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (t2b_pos_id,)).fetchone())
    r_t2b_n = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (t2b_neg_id,)).fetchone())
    assert r_t2b_p["account_code"] == "830"
    assert r_t2b_n["account_code"] == "830"
    assert r_t2b_p["total_amount"] + r_t2b_n["total_amount"] == 0

    for sid in (t3_neg1_id, t3_neg2_id):
        r_s = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (sid,)).fetchone())
        assert r_s["account_code"] == "830"
        assert "분할취소" in r_s["counterparty_info"]
        assert f"#{t3_pos_id}" in r_s["counterparty_info"]

    r_t4 = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (t4_neg_id,)).fetchone())
    assert r_t4["account_code"] == "812"
    assert r_t4["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert r_t4["non_deduct_reason"] == "PASSENGER_TRANSPORT"
    assert f"#{t4_pos_id}" in r_t4["counterparty_info"]

    r_t5 = dict(cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (t5_neg_id,)).fetchone())
    assert r_t5["account_code"] == "830"
    assert r_t5["vat_deduction_type"] == "DEDUCTIBLE"

    # Verify zero remaining 999 rows and reapply_tax_rules_to_ledger preserves all resolved cancellations
    reapply_res = reapply_tax_rules_to_ledger(cur)
    assert reapply_res["status"] == "reapplied"
    rem_999 = cur.execute("SELECT COUNT(*) FROM card_transactions WHERE account_code = '999'").fetchone()[0]
    assert rem_999 == 0

    # Verify live reclassification sync: changing original t2b_pos_id -> '900' updates t2b_neg_id -> '900'!
    upd_pos = update_transaction_classification(cur, tx_id=t2b_pos_id, account_code="900")
    assert upd_pos["synced_cancel_count"] == 1
    r_t2b_n_after = dict(
        cur.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (t2b_neg_id,)).fetchone()
    )
    assert r_t2b_n_after["account_code"] == "900"
    assert r_t2b_n_after["vat_deduction_type"] == "NON_DEDUCTIBLE"
    assert r_t2b_n_after["non_deduct_reason"] == "PERSONAL_USE"

    # Verify Hometax CSV import auto-processes negative rows immediately without manual step
    ht_csv = (
        "거래일자,카드번호,카드사,가맹점사업자번호,가맹점명,가맹점유형,업태,업종,공급가액,세액,봉사료,합계,공제여부결정,비고\n"
        "2026-10-25,2949,우리카드,1058765162,쿠팡페이 주식회사,일반과세자,전자상거래,소매,18182,1818,0,20000,공제,\n"
        "2026-10-26,2949,우리카드,1058765162,쿠팡페이 주식회사,일반과세자,전자상거래,소매,-18182,-1818,0,-20000,공제,\n"
    )
    imp_res = import_and_reconcile_hometax_csv(cur, ht_csv)
    assert imp_res["auto_canceled_summary"]["processed_negative_count"] >= 1
    assert cur.execute("SELECT COUNT(*) FROM card_transactions WHERE account_code = '999'").fetchone()[0] == 0

    # Verify pre-export parallel tax audit passes cleanly with 0 errors
    audit_report = asyncio.run(run_pre_export_tax_audit(cur, "202610"))
    assert audit_report["ready_for_export"] is True, audit_report["issues"]
    assert audit_report["error_count"] == 0



