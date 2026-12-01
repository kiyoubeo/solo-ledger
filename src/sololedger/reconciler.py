"""3-Stage Reconciliation Engine for merging SMS drafts, OCR receipts, and Hometax records."""

import itertools
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from sololedger.merchant_service import ACCOUNT_CODE_NAMES
from sololedger.models import ReconcileItem
from sololedger.tax_engine import (
    calculate_supply_and_vat,
    evaluate_tax_rules,
    generate_default_memo,
    upsert_merchant_industry_profile,
)

VALID_CANCEL_FALLBACK_POLICIES: Tuple[str, ...] = (
    "auto_offset",
    "exclude_900",
    "matched_only",
)

_AUTO_CANCEL_MEMO_PREFIXES: Tuple[str, ...] = (
    "카드승인 전액취소 차감",
    "카드승인 분할취소 차감",
    "카드 부분취소·환불 차감",
    "카드승인 취소·환불 차감",
    "카드승인 취소대상 원거래",
)
_LINKED_ORIG_TX_RE = re.compile(r"원거래\s*#(\d+)")

_POSTPAID_ISSUER_AGGREGATOR_RE = re.compile(
    r"(우리카드|신한카드|국민카드|KB국민카드|삼성카드|현대카드|하나카드|롯데카드|"
    r"비씨카드|농협카드|기업은행|티머니모빌리티)",
    re.IGNORECASE,
)
_POSTPAID_DETAIL_MERCHANT_RE = re.compile(
    r"(교통[\s\-_]*(?:버스|지하철|전철|택시)|후불교통|대중교통|후불하이패스|"
    r"모바일티머니|(?:개인|일반|법인|모범|고급)[\s_]*택시|티머니[\s_]*택시)",
    re.IGNORECASE,
)
_PG_OR_BARE_MERCHANT_RE = re.compile(
    r"(쿠팡페이|쿠페이|네이버파이낸셜|네이버페이|토스페이먼츠|엔에이치엔케이씨피|"
    r"케이씨피|(?<![A-Za-z])KCP(?![A-Za-z])|한국정보통신|이지페이|나이스정보통신|"
    r"나이스페이먼츠|케이지이니시스|이니시스|헥토파이낸셜|(?<![가-힣])다날(?![가-힣])|"
    r"스마트로|케이에스넷|KSNET|카카오페이(?!손해보험)|엔에이치엔페이코|페이코|"
    r"갤럭시아머니트리|세틀뱅크|모빌리언스|다우데이타|비플페이|"
    r"^\s*\d{3}-?\d{2}-?\d{5}\s*$)",
    re.IGNORECASE,
)


def normalize_merchant_display_name(name: str) -> str:
    """Normalize full-width spaces and redundant whitespace in merchant names."""
    cleaned = re.sub(r"[\u3000\s]+", " ", str(name or "")).strip()
    cleaned = re.sub(r"\(\s*주\s*\)", "(주)", cleaned)
    cleaned = re.sub(r"\(\s*유\s*\)", "(유)", cleaned)
    return cleaned


def _norm_core_merchant(name: str) -> str:
    """Strip legal entity suffixes, punctuation, and full-width brackets for comparison."""
    return re.sub(
        r"[(\uff08]\s*주\s*[)\uff09]|㈜|주식회사|[(\uff08]\s*유\s*[)\uff09]|유한회사|"
        r"[\s\u3000\-_()\[\]\uff08\uff09.,/&]+",
        "",
        str(name or ""),
    ).lower()


def choose_preferred_merchant_name(slip_merchant: str, hometax_merchant: str) -> str:
    """Select the best display merchant name when merging a card slip and a Hometax record."""
    clean_slip = normalize_merchant_display_name(slip_merchant)
    clean_ht = normalize_merchant_display_name(hometax_merchant)
    if not clean_slip or clean_slip == "미상가맹점":
        return clean_ht or clean_slip
    if not clean_ht or clean_ht == "미상가맹점":
        return clean_slip

    if _POSTPAID_DETAIL_MERCHANT_RE.search(clean_slip) and _POSTPAID_ISSUER_AGGREGATOR_RE.search(
        clean_ht
    ):
        return clean_slip
    if _POSTPAID_ISSUER_AGGREGATOR_RE.search(clean_slip) and _POSTPAID_DETAIL_MERCHANT_RE.search(
        clean_ht
    ):
        return clean_ht

    if "보험" in clean_ht and "보험" not in clean_slip:
        return clean_ht
    if "보험" in clean_slip and "보험" not in clean_ht:
        return clean_slip

    ht_is_pg = bool(_PG_OR_BARE_MERCHANT_RE.search(clean_ht))
    slip_is_pg = bool(_PG_OR_BARE_MERCHANT_RE.search(clean_slip))
    if ht_is_pg and not slip_is_pg:
        return clean_slip
    if slip_is_pg and not ht_is_pg:
        return clean_ht

    has_unclosed_paren = ("(" in clean_slip and ")" not in clean_slip) or (
        "（" in clean_slip and "）" not in clean_slip
    )
    if has_unclosed_paren:
        return clean_ht

    core_s = _norm_core_merchant(clean_slip)
    core_h = _norm_core_merchant(clean_ht)
    complete_suffixes = (
        "점",
        "역",
        "소",
        "관",
        "원",
        "국",
        "사",
        "회",
        "당",
        "집",
        "센터",
        "리아",
        "마트",
        "커피",
        "카페",
        "식당",
        "치킨",
        "피자",
        "버거",
    )
    if (
        len(core_s) >= 4
        and core_h.startswith(core_s)
        and len(core_h) > len(core_s)
        and not clean_slip.endswith(complete_suffixes)
    ):
        return clean_ht

    return clean_slip


def _merchant_similarity_rank(m1: str, m2: str) -> int:
    """Return lower rank (0=strongest) for merchant similarity when pairing same-day rows."""
    c1 = _norm_core_merchant(m1)
    c2 = _norm_core_merchant(m2)
    if c1 and c2 and (c1 == c2 or (len(c1) >= 2 and c1 in c2) or (len(c2) >= 2 and c2 in c1)):
        return 0
    if ("쿠팡" in m1 or "쿠페이" in m1) and ("쿠팡" in m2 or "쿠페이" in m2):
        return 0
    if (
        _POSTPAID_DETAIL_MERCHANT_RE.search(m1) and _POSTPAID_ISSUER_AGGREGATOR_RE.search(m2)
    ) or (
        _POSTPAID_ISSUER_AGGREGATOR_RE.search(m1) and _POSTPAID_DETAIL_MERCHANT_RE.search(m2)
    ):
        return 0
    if (
        _PG_OR_BARE_MERCHANT_RE.search(m1)
        or _PG_OR_BARE_MERCHANT_RE.search(m2)
        or ("네이버" in m1 and "네이버" in m2)
    ):
        return 1
    return 2


def _resolve_supply_and_vat(item: ReconcileItem, vat_deduction_type: str) -> tuple[int, int]:
    """Use explicit Hometax supply_value/vat_amount when provided and valid, else calculate."""
    if (
        item.supply_value is not None
        and item.vat_amount is not None
        and (item.supply_value + item.vat_amount == item.total_amount)
    ):
        return item.supply_value, item.vat_amount
    return calculate_supply_and_vat(item.total_amount, vat_deduction_type)


def upsert_merchant(cursor: sqlite3.Cursor, item: ReconcileItem) -> None:
    """Insert or update merchant master record when biz_reg_no is provided."""
    if not item.biz_reg_no:
        return
    clean_biz_no = item.biz_reg_no.replace("-", "").strip()
    if not clean_biz_no:
        return
    cursor.execute(
        """
        INSERT INTO merchants (
            biz_reg_no, merchant_name, tax_type_code, biz_status, nts_verified_at
        )
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(biz_reg_no) DO UPDATE SET
            merchant_name = excluded.merchant_name,
            tax_type_code = CASE
                WHEN merchants.tax_type_code = 'EXEMPT' AND excluded.tax_type_code = 'GENERAL'
                THEN 'EXEMPT'
                ELSE excluded.tax_type_code
            END,
            biz_status = excluded.biz_status,
            nts_verified_at = CURRENT_TIMESTAMP
        """,
        (clean_biz_no, item.merchant_name, item.tax_type_code, item.biz_status),
    )
    if item.tax_type_code == "EXEMPT":
        cursor.execute(
            """
            UPDATE card_transactions
            SET supply_value = total_amount,
                vat_amount = 0,
                vat_deduction_type = CASE
                    WHEN account_code = '900' THEN 'NON_DEDUCTIBLE'
                    ELSE 'EXEMPT'
                END,
                non_deduct_reason = CASE
                    WHEN account_code = '900' THEN 'PERSONAL_USE'
                    ELSE COALESCE(non_deduct_reason, 'SIMPLIFIED_TAX')
                END,
                updated_at = CURRENT_TIMESTAMP
            WHERE biz_reg_no = ?
              AND (exported_year_month IS NULL OR exported_year_month = '')
              AND (
                vat_deduction_type IN ('DEDUCTIBLE', 'PENDING', 'PENDING_CHECK')
                OR (vat_deduction_type = 'EXEMPT' AND vat_amount != 0)
              )
            """,
            (clean_biz_no,),
        )


def reconcile_single_item(
    cursor: sqlite3.Cursor,
    item: ReconcileItem,
    exclude_tx_ids: Optional[set[int]] = None,
) -> Dict[str, Any]:
    """Reconcile an incoming Hometax / OCR item using the 3-stage matching algorithm:

    1. Stage 1 (Exact Approval Number + Amount match, or Approval Number match for FX settlement)
    2. Stage 2 (Exact Amount + Timestamp within ±10 minutes on SMS_ONLY record)
    3. Stage 3 (Force Insert new ledger record if no existing match found)
    """
    excluded = exclude_tx_ids or set()
    if item.merchant_name:
        item.merchant_name = normalize_merchant_display_name(item.merchant_name)
    clean_biz_no = item.biz_reg_no.replace("-", "").strip() if item.biz_reg_no else None
    if clean_biz_no:
        item.biz_reg_no = clean_biz_no
        upsert_merchant(cursor, item)
    if item.biz_category or item.biz_item:
        upsert_merchant_industry_profile(
            cursor,
            merchant_name=item.merchant_name,
            biz_reg_no=clean_biz_no,
            biz_category=item.biz_category,
            biz_item=item.biz_item,
        )

    nts_non_deductible = item.tax_type_code in ("SIMPLIFIED", "EXEMPT", "UNREGISTERED") or (
        item.biz_status in ("SUSPENDED", "CLOSED")
    )

    matched_tx_id = None
    match_stage = None

    # Stage 1: Approval number match (exact amount first, then approval_no fallback for FX settlement)
    if item.approval_no:
        cursor.execute(
            """
            SELECT tx_id FROM card_transactions
            WHERE approval_no = ? AND ABS(total_amount) = ABS(?)
            ORDER BY tx_id ASC
            """,
            (item.approval_no, item.total_amount),
        )
        rows = [r[0] for r in cursor.fetchall() if r[0] not in excluded]
        if not rows:
            cursor.execute(
                """
                SELECT tx_id FROM card_transactions
                WHERE approval_no = ?
                ORDER BY tx_id ASC
                """,
                (item.approval_no,),
            )
            rows = [r[0] for r in cursor.fetchall() if r[0] not in excluded]
        if rows:
            matched_tx_id = rows[0]
            match_stage = "STAGE_1_APPROVAL_NO"

    # Stage 2: Total amount + transacted_at within ±10 minutes (SMS_ONLY, EMAIL_ORDER, or CANCELED)
    if matched_tx_id is None:
        try:
            dt = datetime.strptime(item.transacted_at[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
            window_start = (dt - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
            window_end = (dt + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
            allowed_statuses = (
                ("SMS_ONLY", "EMAIL_ORDER", "CANCELED")
                if item.is_cancel
                else ("SMS_ONLY", "EMAIL_ORDER")
            )
            placeholders = ",".join("?" for _ in allowed_statuses)
            cursor.execute(
                f"""
                SELECT tx_id FROM card_transactions
                WHERE ABS(total_amount) = ABS(?)
                  AND reconcile_status IN ({placeholders})
                  AND transacted_at BETWEEN ? AND ?
                ORDER BY ABS(strftime('%s', transacted_at) - strftime('%s', ?)) ASC
                """,
                (
                    item.total_amount,
                    *allowed_statuses,
                    window_start,
                    window_end,
                    dt.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            rows = [r[0] for r in cursor.fetchall() if r[0] not in excluded]
            if rows:
                matched_tx_id = rows[0]
                match_stage = "STAGE_2_AMOUNT_TIME_WINDOW"
        except ValueError:
            pass

    # Stage 2b: Bidirectional same-day reconciliation between Hometax (no approval_no) and Card Slips (has approval_no)
    if (
        matched_tx_id is None
        and item.reconcile_source != "OCR_MATCHED"
        and len(item.transacted_at) >= 10
    ):
        date_prefix = item.transacted_at[:10]
        incoming_has_app = bool(item.approval_no and str(item.approval_no).strip())
        is_canc_int = 1 if item.is_cancel else 0
        cursor.execute(
            """
            SELECT tx_id, card_last4, approval_no, transacted_at, raw_merchant_name, reconcile_status
            FROM card_transactions
            WHERE SUBSTR(transacted_at, 1, 10) = ?
              AND (card_last4 = ? OR card_last4 = '0000' OR ? = '0000' OR reconcile_status = 'EMAIL_ORDER')
              AND total_amount = ?
              AND (
                  (? = 1 AND reconcile_status = 'CANCELED')
                  OR (? = 0 AND reconcile_status != 'CANCELED')
              )
            ORDER BY tx_id ASC
            """,
            (
                date_prefix,
                item.card_last4,
                item.card_last4,
                item.total_amount,
                is_canc_int,
                is_canc_int,
            ),
        )
        scored_cands: list[tuple[tuple[int, int, str, int], int]] = []
        for c_row in cursor.fetchall():
            cid = int(c_row["tx_id"])
            if cid in excluded:
                continue
            c_app = str(c_row["approval_no"] or "").strip()
            c_has_app = bool(c_app)
            c_status = str(c_row["reconcile_status"] or "")
            c_merch = str(c_row["raw_merchant_name"] or "")
            c_card = str(c_row["card_last4"] or "0000")
            c_dt = str(c_row["transacted_at"] or "")

            if incoming_has_app:
                if c_has_app:
                    continue
            else:
                if not (
                    c_status in ("SMS_ONLY", "EMAIL_ORDER")
                    or c_has_app
                    or normalize_merchant_display_name(c_merch) == item.merchant_name
                ):
                    continue

            sim_rank = _merchant_similarity_rank(item.merchant_name or "", c_merch)
            card_rank = 0 if c_card == item.card_last4 else 1
            inv_time = (
                "".join(chr(255 - ord(ch)) for ch in c_dt[:19])
                if (not incoming_has_app and c_has_app)
                else ""
            )
            scored_cands.append(((sim_rank, card_rank, inv_time, cid), cid))

        if scored_cands:
            scored_cands.sort(key=lambda x: x[0])
            matched_tx_id = scored_cands[0][1]
            match_stage = "STAGE_2_AMOUNT_TIME_WINDOW"

    target_status = "CANCELED" if item.is_cancel else item.reconcile_source

    if matched_tx_id is not None:
        cursor.execute(
            """
            SELECT card_last4, approval_no, transacted_at, biz_reg_no, raw_merchant_name,
                   account_code, account_name, vat_deduction_type, non_deduct_reason,
                   counterparty_info, reconcile_status
            FROM card_transactions WHERE tx_id = ?
            """,
            (matched_tx_id,),
        )
        existing_tx = cursor.fetchone()
        old_card = str(existing_tx["card_last4"] or "0000") if existing_tx else "0000"
        old_app = str(existing_tx["approval_no"] or "").strip() if existing_tx else ""
        old_dt = str(existing_tx["transacted_at"] or "") if existing_tx else ""
        old_biz = str(existing_tx["biz_reg_no"] or "").strip() if existing_tx else ""
        old_status = str(existing_tx["reconcile_status"] or "") if existing_tx else ""
        resolved_card = (
            item.card_last4
            if item.card_last4
            and item.card_last4 != "0000"
            and (old_card == "0000" or old_status == "EMAIL_ORDER")
            else old_card
        )
        inc_dt = item.transacted_at[:19].replace("T", " ")
        resolved_dt = (
            inc_dt
            if (
                len(inc_dt) >= 19
                and inc_dt[11:19] not in ("00:00:00", "12:00:00")
                and (len(old_dt) < 19 or old_dt[11:19] in ("00:00:00", "12:00:00"))
            )
            else (old_dt or inc_dt)
        )
        if old_biz == "1208800767" and clean_biz_no == "1058765162":
            resolved_biz_no: Optional[str] = old_biz
        else:
            resolved_biz_no = clean_biz_no or (old_biz or None)

        old_merchant = (
            normalize_merchant_display_name(existing_tx["raw_merchant_name"])
            if existing_tx
            else ""
        )
        old_code = str(existing_tx["account_code"] or "999") if existing_tx else "999"
        old_name = str(existing_tx["account_name"] or "미분류") if existing_tx else "미분류"
        old_vat = (
            str(existing_tx["vat_deduction_type"] or "DEDUCTIBLE")
            if existing_tx
            else "DEDUCTIBLE"
        )
        old_reason = existing_tx["non_deduct_reason"] if existing_tx else None
        old_memo = existing_tx["counterparty_info"] if existing_tx else None

        new_merchant = old_merchant
        is_statement_sync = item.reconcile_source != "OCR_MATCHED"
        incoming_m = normalize_merchant_display_name(item.merchant_name or "")
        inc_app = str(item.approval_no or "").strip()
        upgrade_aggregator_to_detail = bool(
            inc_app
            and _POSTPAID_DETAIL_MERCHANT_RE.search(incoming_m)
            and _POSTPAID_ISSUER_AGGREGATOR_RE.search(old_merchant)
        )
        if is_statement_sync and incoming_m and incoming_m != "미상가맹점":
            if old_status == "SMS_ONLY":
                if "보험" in incoming_m or old_code == "999" or upgrade_aggregator_to_detail:
                    new_merchant = incoming_m
            elif inc_app and not old_app:
                new_merchant = choose_preferred_merchant_name(incoming_m, old_merchant)
            elif old_app and not inc_app:
                new_merchant = choose_preferred_merchant_name(old_merchant, incoming_m)
            else:
                new_merchant = choose_preferred_merchant_name(incoming_m, old_merchant)

        prev_code = old_code
        prev_auto_memo = (
            generate_default_memo(prev_code, old_merchant, False) if prev_code != "999" else None
        )
        if (item.biz_category or item.biz_item) and new_merchant != item.merchant_name:
            upsert_merchant_industry_profile(
                cursor,
                merchant_name=new_merchant,
                biz_reg_no=resolved_biz_no,
                biz_category=item.biz_category,
                biz_item=item.biz_item,
            )
        re_eval = evaluate_tax_rules(
            cursor,
            new_merchant,
            resolved_biz_no,
            biz_category=item.biz_category,
            biz_item=item.biz_item,
        )
        if (
            is_statement_sync
            and old_code != "900"
            and (
                old_code == "999"
                or (
                    new_merchant != old_merchant
                    and re_eval["account_code"] != "999"
                    and (not old_memo or old_memo == prev_auto_memo or upgrade_aggregator_to_detail)
                )
            )
        ):
            old_code = re_eval["account_code"]
            old_name = re_eval["account_name"]
            old_vat = re_eval["vat_deduction_type"]
            old_reason = re_eval["non_deduct_reason"]

        code_upgraded_from_auto = old_code != prev_code and (
            not old_memo or old_memo == prev_auto_memo
        )
        if is_statement_sync and (
            not old_memo or upgrade_aggregator_to_detail or code_upgraded_from_auto
        ):
            old_memo = generate_default_memo(
                old_code, new_merchant, re_eval.get("require_memo_prompt", False)
            )

        is_veh = 1 if old_code == "822" else 0
        if item.tax_type_code == "EXEMPT":
            supply_val, vat_val = _resolve_supply_and_vat(item, "EXEMPT")
            cursor.execute(
                """
                UPDATE card_transactions
                SET card_last4 = ?,
                    approval_no = COALESCE(?, approval_no),
                    transacted_at = ?,
                    biz_reg_no = ?,
                    raw_merchant_name = ?,
                    account_code = ?,
                    account_name = ?,
                    is_vehicle_expense = ?,
                    counterparty_info = ?,
                    total_amount = ?,
                    supply_value = ?,
                    vat_amount = ?,
                    vat_deduction_type = CASE WHEN ? = '900' THEN 'NON_DEDUCTIBLE' ELSE 'EXEMPT' END,
                    non_deduct_reason = CASE
                        WHEN ? = '900' THEN 'PERSONAL_USE'
                        ELSE COALESCE(non_deduct_reason, 'SIMPLIFIED_TAX')
                    END,
                    reconcile_status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE tx_id = ?
                """,
                (
                    resolved_card,
                    item.approval_no,
                    resolved_dt,
                    resolved_biz_no,
                    new_merchant,
                    old_code,
                    old_name,
                    is_veh,
                    old_memo,
                    item.total_amount,
                    supply_val,
                    vat_val,
                    old_code,
                    old_code,
                    target_status,
                    matched_tx_id,
                ),
            )
        elif nts_non_deductible:
            supply_val, vat_val = _resolve_supply_and_vat(item, "NON_DEDUCTIBLE")
            cursor.execute(
                """
                UPDATE card_transactions
                SET card_last4 = ?,
                    approval_no = COALESCE(?, approval_no),
                    transacted_at = ?,
                    biz_reg_no = ?,
                    raw_merchant_name = ?,
                    account_code = ?,
                    account_name = ?,
                    is_vehicle_expense = ?,
                    counterparty_info = ?,
                    total_amount = ?,
                    supply_value = ?,
                    vat_amount = ?,
                    vat_deduction_type = 'NON_DEDUCTIBLE',
                    non_deduct_reason = CASE
                        WHEN ? = '900' THEN 'PERSONAL_USE'
                        ELSE COALESCE(non_deduct_reason, 'SIMPLIFIED_TAX')
                    END,
                    reconcile_status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE tx_id = ?
                """,
                (
                    resolved_card,
                    item.approval_no,
                    resolved_dt,
                    resolved_biz_no,
                    new_merchant,
                    old_code,
                    old_name,
                    is_veh,
                    old_memo,
                    item.total_amount,
                    supply_val,
                    vat_val,
                    old_code,
                    target_status,
                    matched_tx_id,
                ),
            )
        else:
            supply_val, vat_val = _resolve_supply_and_vat(item, old_vat)
            cursor.execute(
                """
                UPDATE card_transactions
                SET card_last4 = ?,
                    approval_no = COALESCE(?, approval_no),
                    transacted_at = ?,
                    biz_reg_no = ?,
                    raw_merchant_name = ?,
                    account_code = ?,
                    account_name = ?,
                    is_vehicle_expense = ?,
                    vat_deduction_type = ?,
                    non_deduct_reason = ?,
                    counterparty_info = ?,
                    total_amount = ?,
                    supply_value = ?,
                    vat_amount = ?,
                    reconcile_status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE tx_id = ?
                """,
                (
                    resolved_card,
                    item.approval_no,
                    resolved_dt,
                    resolved_biz_no,
                    new_merchant,
                    old_code,
                    old_name,
                    is_veh,
                    old_vat,
                    old_reason,
                    old_memo,
                    item.total_amount,
                    supply_val,
                    vat_val,
                    target_status,
                    matched_tx_id,
                ),
            )
        return {
            "tx_id": matched_tx_id,
            "action": "updated",
            "match_stage": match_stage,
            "reconcile_status": target_status,
        }

    # Stage 3: Force insert new transaction record
    rule_result = evaluate_tax_rules(
        cursor,
        item.merchant_name,
        clean_biz_no,
        biz_category=item.biz_category,
        biz_item=item.biz_item,
    )
    vat_ded_type = rule_result["vat_deduction_type"]
    non_ded_reason = rule_result["non_deduct_reason"]
    if rule_result["account_code"] == "900":
        vat_ded_type = "NON_DEDUCTIBLE"
        non_ded_reason = "PERSONAL_USE"
    elif item.tax_type_code == "EXEMPT":
        vat_ded_type = "EXEMPT"
        non_ded_reason = non_ded_reason or "SIMPLIFIED_TAX"
    elif nts_non_deductible:
        vat_ded_type = "NON_DEDUCTIBLE"
        non_ded_reason = non_ded_reason or "SIMPLIFIED_TAX"

    default_memo = (
        generate_default_memo(
            rule_result["account_code"],
            item.merchant_name,
            rule_result.get("require_memo_prompt", False),
        )
        if item.reconcile_source != "OCR_MATCHED"
        else None
    )
    supply_calc_type = "EXEMPT" if item.tax_type_code == "EXEMPT" else vat_ded_type
    supply_val, vat_val = _resolve_supply_and_vat(item, supply_calc_type)
    cursor.execute(
        """
        INSERT INTO card_transactions (
            card_last4, approval_no, transacted_at, raw_merchant_name,
            biz_reg_no, total_amount, supply_value, vat_amount,
            account_code, account_name, vat_deduction_type,
            non_deduct_reason, counterparty_info, is_vehicle_expense, reconcile_status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item.card_last4,
            item.approval_no,
            item.transacted_at[:19].replace("T", " "),
            item.merchant_name,
            clean_biz_no,
            item.total_amount,
            supply_val,
            vat_val,
            rule_result["account_code"],
            rule_result["account_name"],
            vat_ded_type,
            non_ded_reason,
            default_memo,
            rule_result["is_vehicle_expense"],
            target_status,
        ),
    )
    return {
        "tx_id": cursor.lastrowid,
        "action": "inserted",
        "match_stage": "STAGE_3_FORCE_INSERT",
        "reconcile_status": target_status,
    }


def is_auto_cancel_memo(memo: Optional[str]) -> bool:
    """Return True if counterparty_info was auto-generated for a card cancellation pair/offset."""
    txt = str(memo or "").strip()
    if not txt:
        return False
    return any(txt.startswith(p) for p in _AUTO_CANCEL_MEMO_PREFIXES)


def _parse_tx_date_ordinal(ts: Optional[str]) -> Optional[int]:
    """Parse YYYY-MM-DD prefix of transacted_at into a Gregorian ordinal integer."""
    s = str(ts or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return date(int(s[0:4]), int(s[5:7]), int(s[8:10])).toordinal()
    except ValueError:
        return None


def _is_compatible_cancel_card(c1: Optional[str], c2: Optional[str]) -> bool:
    """Return True when two card_last4 codes represent the same card or wildcard/unknown."""
    a = str(c1 or "0000").strip() or "0000"
    b = str(c2 or "0000").strip() or "0000"
    if a == b or a == "0000" or b == "0000":
        return True
    if len(a) == 4 and len(b) == 4:
        a_dig = sum(ch.isdigit() for ch in a)
        b_dig = sum(ch.isdigit() for ch in b)
        if (a_dig == 4 and b_dig >= 3) or (b_dig == 4 and a_dig >= 3):
            return all(ca == cb or ca == "*" or cb == "*" for ca, cb in zip(a, b))
    return False


def _cancel_merchant_group_key(name: Optional[str], biz_reg_no: Optional[str]) -> str:
    """Map merchant name / biz_reg_no into a canonical group key for cancellation pairing."""
    raw = str(name or "").strip()
    biz = re.sub(r"\D", "", str(biz_reg_no or ""))
    if "쿠팡이츠" not in raw and (
        "쿠팡" in raw or "쿠페이" in raw or biz in ("1208800767", "1058765162")
    ):
        return "PG:COUPANG"
    if "네이버파이낸셜" in raw or "네이버페이" in raw or biz == "5248601528":
        return "PG:NAVERPAY"
    if "십일번가" in raw or "11번가" in raw or biz == "8158101244":
        return "PG:11ST"
    if "카카오페이" in raw and "보험" not in raw:
        return "PG:KAKAOPAY"
    if "토스페이먼츠" in raw or biz == "4118601799":
        return "PG:TOSS"
    if len(biz) == 10:
        return f"BIZ:{biz}"
    norm = _norm_core_merchant(raw.replace("11번가", "십일번가"))
    return f"NAME:{norm}" if norm else "UNKNOWN"


def _is_compatible_cancel_merchant(
    m1: Optional[str],
    b1: Optional[str],
    m2: Optional[str],
    b2: Optional[str],
) -> bool:
    """Return True if a negative cancellation row and positive row belong to the same merchant."""
    g1 = _cancel_merchant_group_key(m1, b1)
    g2 = _cancel_merchant_group_key(m2, b2)
    if g1 != "UNKNOWN" and g1 == g2:
        return True
    c1 = _norm_core_merchant(str(m1 or "").replace("11번가", "십일번가"))
    c2 = _norm_core_merchant(str(m2 or "").replace("11번가", "십일번가"))
    if c1 and c2 and (
        c1 == c2 or (len(c1) >= 2 and c1 in c2) or (len(c2) >= 2 and c2 in c1)
    ):
        return True
    return False


def _truncate_memo_snippet(memo: Optional[str], max_len: int = 38) -> str:
    txt = str(memo or "").strip()
    if not txt or is_auto_cancel_memo(txt):
        return ""
    clean = re.sub(r"\s+", " ", txt)
    if len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    return f" · {clean}"


def _resolve_cancel_row_tax_fields(
    cursor: sqlite3.Cursor,
    tx_row: Dict[str, Any],
    target_code: str,
    preferred_vat_type: Optional[str] = None,
    preferred_reason: Optional[str] = None,
) -> Tuple[str, str, str, Optional[str], int, int, int]:
    """Compute consistent (code, name, vat_type, reason, is_veh, supply, vat) for a cancel pair row."""
    code = str(target_code or "830")
    acc_name = ACCOUNT_CODE_NAMES.get(code, str(tx_row.get("account_name") or "소모품비"))
    amt = int(tx_row["total_amount"])
    cur_sup = int(tx_row["supply_value"])
    cur_vat = int(tx_row["vat_amount"])
    status = str(tx_row.get("reconcile_status") or "")
    biz_no = re.sub(r"\D", "", str(tx_row.get("biz_reg_no") or ""))

    m_tax = ""
    m_status = ""
    if len(biz_no) == 10:
        cursor.execute(
            "SELECT tax_type_code, biz_status FROM merchants WHERE biz_reg_no = ?",
            (biz_no,),
        )
        m_row = cursor.fetchone()
        if m_row:
            m_tax = str(m_row["tax_type_code"] or "")
            m_status = str(m_row["biz_status"] or "")

    was_zero_vat_exempt = cur_vat == 0 and cur_sup == amt and amt != 0

    if code == "900":
        vat_type = "NON_DEDUCTIBLE"
        reason: Optional[str] = "PERSONAL_USE"
    elif m_tax == "EXEMPT" or (preferred_vat_type == "EXEMPT" and was_zero_vat_exempt):
        vat_type = "EXEMPT"
        reason = preferred_reason or "SIMPLIFIED_TAX"
    elif m_tax in ("SIMPLIFIED", "UNREGISTERED") or m_status in ("SUSPENDED", "CLOSED"):
        vat_type = "NON_DEDUCTIBLE"
        reason = preferred_reason or "SIMPLIFIED_TAX"
    elif code == "813":
        vat_type = "NON_DEDUCTIBLE"
        reason = preferred_reason or "ENTERTAINMENT"
    elif code == "822":
        vat_type = "NON_DEDUCTIBLE"
        reason = preferred_reason or "PASSENGER_CAR"
    elif code == "812":
        if was_zero_vat_exempt and preferred_vat_type == "EXEMPT":
            vat_type = "EXEMPT"
            reason = preferred_reason or "SIMPLIFIED_TAX"
        else:
            vat_type = "NON_DEDUCTIBLE"
            reason = preferred_reason or "PASSENGER_TRANSPORT"
    elif code == "821" or preferred_vat_type == "EXEMPT":
        vat_type = "EXEMPT"
        reason = preferred_reason or "SIMPLIFIED_TAX"
    elif preferred_vat_type == "NON_DEDUCTIBLE":
        vat_type = "NON_DEDUCTIBLE"
        reason = preferred_reason or "SIMPLIFIED_TAX"
    elif was_zero_vat_exempt and status == "HOMETAX_VERIFIED":
        vat_type = "EXEMPT"
        reason = preferred_reason or "SIMPLIFIED_TAX"
    else:
        vat_type = "DEDUCTIBLE"
        reason = None

    is_veh = 1 if code == "822" else 0
    if vat_type == "EXEMPT":
        sup_val, vat_val = amt, 0
    elif status == "HOMETAX_VERIFIED" and (cur_sup + cur_vat == amt) and not was_zero_vat_exempt:
        sup_val, vat_val = cur_sup, cur_vat
    elif was_zero_vat_exempt and status == "HOMETAX_VERIFIED" and code == "900":
        sup_val, vat_val = amt, 0
    else:
        sup_val, vat_val = calculate_supply_and_vat(amt, vat_type)

    return code, acc_name, vat_type, reason, is_veh, sup_val, vat_val


def _apply_tx_cancel_resolution(
    cursor: sqlite3.Cursor,
    tx_row: Dict[str, Any],
    target_code: str,
    memo: str,
    preferred_vat_type: Optional[str] = None,
    preferred_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Update a transaction row with resolved cancellation classification and refresh slip cache."""
    tx_id = int(tx_row["tx_id"])
    code, acc_name, vat_type, reason, is_veh, sup_val, vat_val = _resolve_cancel_row_tax_fields(
        cursor,
        tx_row=tx_row,
        target_code=target_code,
        preferred_vat_type=preferred_vat_type,
        preferred_reason=preferred_reason,
    )
    cursor.execute(
        """
        UPDATE card_transactions
        SET account_code = ?,
            account_name = ?,
            vat_deduction_type = ?,
            non_deduct_reason = ?,
            is_vehicle_expense = ?,
            supply_value = ?,
            vat_amount = ?,
            counterparty_info = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE tx_id = ?
        """,
        (code, acc_name, vat_type, reason, is_veh, sup_val, vat_val, memo, tx_id),
    )
    cursor.execute(
        "DELETE FROM receipt_ocr_metadata WHERE tx_id = ? AND source_channel = 'AUTO_SLIP'",
        (tx_id,),
    )
    cursor.execute(
        """
        UPDATE workflow_checkpoints
        SET status = 'COMPLETED',
            current_node = 'commit_ledger',
            updated_at = CURRENT_TIMESTAMP
        WHERE tx_id = ? AND status = 'INTERRUPTED'
        """,
        (tx_id,),
    )
    tx_row["account_code"] = code
    tx_row["account_name"] = acc_name
    tx_row["vat_deduction_type"] = vat_type
    tx_row["non_deduct_reason"] = reason
    tx_row["is_vehicle_expense"] = is_veh
    tx_row["supply_value"] = sup_val
    tx_row["vat_amount"] = vat_val
    tx_row["counterparty_info"] = memo
    return {
        "tx_id": tx_id,
        "account_code": code,
        "account_name": acc_name,
        "vat_deduction_type": vat_type,
        "total_amount": int(tx_row["total_amount"]),
        "counterparty_info": memo,
    }


def sync_linked_negative_cancellations_for_tx(
    cursor: sqlite3.Cursor,
    orig_tx_id: int,
) -> int:
    """Synchronize any unexported negative cancellation rows linked to orig_tx_id when it changes."""
    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (int(orig_tx_id),))
    orig = cursor.fetchone()
    if orig is None or int(orig["total_amount"]) <= 0:
        return 0
    orig_dict = dict(orig)
    orig_code = str(orig_dict.get("account_code") or "999")
    if orig_code == "999":
        return 0

    cursor.execute(
        """
        SELECT DISTINCT tx_id
        FROM workflow_checkpoints
        WHERE graph_name = 'manual_classification' AND status = 'COMPLETED'
        """
    )
    manual_ids = {int(r[0]) for r in cursor.fetchall()}

    cursor.execute(
        """
        SELECT * FROM card_transactions
        WHERE total_amount < 0
          AND reconcile_status != 'CANCELED'
          AND (exported_year_month IS NULL OR exported_year_month = '')
          AND counterparty_info LIKE ?
        """,
        (f"%원거래 #{int(orig_tx_id)}%",),
    )
    neg_rows = [dict(r) for r in cursor.fetchall()]
    synced_count = 0
    orig_ymd = str(orig_dict.get("transacted_at") or "")[:10]
    snip = _truncate_memo_snippet(orig_dict.get("counterparty_info"))

    for neg in neg_rows:
        nid = int(neg["tx_id"])
        if nid in manual_ids:
            continue
        m_link = _LINKED_ORIG_TX_RE.search(str(neg.get("counterparty_info") or ""))
        if not m_link or int(m_link.group(1)) != int(orig_tx_id):
            continue
        cur_memo = str(neg.get("counterparty_info") or "")
        if cur_memo.startswith("카드승인 분할취소"):
            new_memo = (
                f"카드승인 분할취소 차감 (원거래 #{orig_tx_id} {orig_ymd} "
                f"합계 {int(orig_dict['total_amount']):,}원 상계{snip})"
            )
        elif abs(int(neg["total_amount"])) < int(orig_dict["total_amount"]):
            new_memo = (
                f"카드 부분취소·환불 차감 (원거래 #{orig_tx_id} {orig_ymd} "
                f"{int(orig_dict['total_amount']):,}원 중 부분차감{snip})"
            )
        else:
            new_memo = f"카드승인 전액취소 차감 (원거래 #{orig_tx_id} {orig_ymd} 상계{snip})"

        _apply_tx_cancel_resolution(
            cursor,
            tx_row=neg,
            target_code=orig_code,
            memo=new_memo,
            preferred_vat_type=str(orig_dict.get("vat_deduction_type") or ""),
            preferred_reason=orig_dict.get("non_deduct_reason"),
        )
        synced_count += 1
    return synced_count


def cancel_matching_draft_for_realtime_sms(
    cursor: sqlite3.Cursor,
    card_last4: str,
    cancel_amount: int,
    raw_merchant_name: str,
    approval_no: Optional[str] = None,
    transacted_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Handle real-time cancellation SMS/Push against existing SMS_ONLY/EMAIL_ORDER or verified rows.

    Returns dict with:
      - `canceled_draft_tx_id`: tx_id of an SMS_ONLY/EMAIL_ORDER draft marked CANCELED (if exact match)
      - `should_record_active_offset`: True if no draft was canceled, meaning an active verified/partial
        positive counterpart exists so the negative SMS should be recorded as active SMS_ONLY offset.
    """
    abs_amt = abs(int(cancel_amount))
    app_clean = str(approval_no or "").strip()
    cancel_ord = _parse_tx_date_ordinal(transacted_at)

    cursor.execute(
        """
        SELECT tx_id, card_last4, approval_no, transacted_at, raw_merchant_name,
               biz_reg_no, total_amount, reconcile_status, exported_year_month
        FROM card_transactions
        WHERE total_amount > 0
          AND reconcile_status != 'CANCELED'
        ORDER BY transacted_at DESC, tx_id DESC
        """
    )
    pos_candidates = [dict(r) for r in cursor.fetchall()]

    # 1. Exact full cancellation against unexported SMS_ONLY / EMAIL_ORDER draft -> cancel both
    best_draft: Optional[Dict[str, Any]] = None
    best_draft_rank: Optional[Tuple[int, int, int]] = None
    for p in pos_candidates:
        if p["reconcile_status"] not in ("SMS_ONLY", "EMAIL_ORDER"):
            continue
        if str(p.get("exported_year_month") or "").strip():
            continue
        if int(p["total_amount"]) != abs_amt:
            continue
        if not _is_compatible_cancel_card(card_last4, p["card_last4"]):
            continue
        p_app = str(p.get("approval_no") or "").strip()
        same_app = bool(app_clean and p_app and app_clean == p_app)
        if not same_app and not _is_compatible_cancel_merchant(
            raw_merchant_name, None, p["raw_merchant_name"], p.get("biz_reg_no")
        ):
            continue
        p_ord = _parse_tx_date_ordinal(p["transacted_at"])
        day_diff = abs(cancel_ord - p_ord) if (cancel_ord and p_ord) else 0
        if day_diff > 60 and not same_app:
            continue
        rank = (0 if same_app else 1, day_diff, -int(p["tx_id"]))
        if best_draft_rank is None or rank < best_draft_rank:
            best_draft_rank = rank
            best_draft = p

    if best_draft is not None:
        draft_id = int(best_draft["tx_id"])
        cursor.execute(
            """
            UPDATE card_transactions
            SET reconcile_status = 'CANCELED',
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ?
            """,
            (draft_id,),
        )
        cursor.execute(
            """
            UPDATE workflow_checkpoints
            SET status = 'SUPERSEDED',
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ? AND status = 'INTERRUPTED'
            """,
            (draft_id,),
        )
        return {
            "canceled_draft_tx_id": draft_id,
            "should_record_active_offset": False,
        }

    # 2. Check if a verified positive counterpart or larger positive order (partial cancel) exists
    has_active_counterpart = False
    for p in pos_candidates:
        if int(p["total_amount"]) < abs_amt:
            continue
        if not _is_compatible_cancel_card(card_last4, p["card_last4"]):
            continue
        p_app = str(p.get("approval_no") or "").strip()
        same_app = bool(app_clean and p_app and app_clean == p_app)
        if not same_app and not _is_compatible_cancel_merchant(
            raw_merchant_name, None, p["raw_merchant_name"], p.get("biz_reg_no")
        ):
            continue
        p_ord = _parse_tx_date_ordinal(p["transacted_at"])
        if cancel_ord and p_ord and (cancel_ord - p_ord > 180 or p_ord - cancel_ord > 2):
            continue
        has_active_counterpart = True
        break

    return {
        "canceled_draft_tx_id": None,
        "should_record_active_offset": has_active_counterpart,
    }


def auto_process_negative_cancellations(
    cursor: sqlite3.Cursor,
    year_month: Optional[str] = None,
    unmatched_fallback_policy: str = "auto_offset",
    lookback_days: int = 180,
    force_resync: bool = False,
) -> Dict[str, Any]:
    """Automatically match and classify negative ('- 금액') card cancellation/refund rows.

    5-Tier Resolution Strategy:
      1. `EXACT_APPROVAL_NO`: Matches original positive transaction by approval_no.
      2. `EXACT_SINGLE_OFFSET`: 1:1 full cancellation (`pos.total_amount == abs(neg.total_amount)`).
         When the positive counterpart is also unclassified (`999`), resolves both rows together
         so the `0원` net pair leaves zero pending manual work.
      3. `SPLIT_GROUP_OFFSET`: Multi-row split refunds whose sum equals one positive order
         (e.g. `-92,590 + -13,210 == +105,800`).
      4. `PARTIAL_REFUND_OFFSET`: Partial refund / fee-deducted cancellation against a larger
         classified positive order on the same card & merchant.
      5. `STANDALONE_CANCEL_FALLBACK`: Prior-period refund without an in-DB positive counterpart,
         resolved via deterministic merchant rules, card-merchant history, or fallback policy.
    """
    policy = str(unmatched_fallback_policy or "auto_offset").strip().lower()
    if policy not in VALID_CANCEL_FALLBACK_POLICIES:
        raise ValueError(
            f"Unsupported unmatched_fallback_policy '{unmatched_fallback_policy}' "
            f"(expected one of {VALID_CANCEL_FALLBACK_POLICIES})."
        )

    clean_ym = str(year_month or "").strip().upper()
    ym_prefix: Optional[str] = None
    if clean_ym and clean_ym != "ALL":
        if not re.fullmatch(r"\d{6}", clean_ym) or not (1 <= int(clean_ym[4:6]) <= 12):
            raise ValueError(f"Invalid year_month format (expected YYYYMM or ALL): {year_month}")
        ym_prefix = f"{clean_ym[:4]}-{clean_ym[4:6]}-"

    max_lookback = max(1, int(lookback_days))

    cursor.execute(
        """
        SELECT DISTINCT tx_id
        FROM workflow_checkpoints
        WHERE graph_name = 'manual_classification' AND status = 'COMPLETED'
        """
    )
    manual_ids: Set[int] = {int(r[0]) for r in cursor.fetchall()}

    cursor.execute(
        """
        SELECT * FROM card_transactions
        WHERE reconcile_status != 'CANCELED'
        ORDER BY transacted_at ASC, tx_id ASC
        """
    )
    all_rows = [dict(r) for r in cursor.fetchall()]

    pos_by_id: Dict[int, Dict[str, Any]] = {}
    all_neg_rows: List[Dict[str, Any]] = []
    for r in all_rows:
        amt = int(r["total_amount"])
        if amt > 0:
            pos_by_id[int(r["tx_id"])] = r
        elif amt < 0:
            all_neg_rows.append(r)

    already_offset_by_pos: Dict[int, int] = {}
    synced_existing_links_count = 0
    target_neg_rows: List[Dict[str, Any]] = []

    for neg in all_neg_rows:
        nid = int(neg["tx_id"])
        in_scope = ym_prefix is None or str(neg.get("transacted_at") or "").startswith(ym_prefix)
        is_exported = bool(str(neg.get("exported_year_month") or "").strip())
        cur_code = str(neg.get("account_code") or "999")
        cur_vat = str(neg.get("vat_deduction_type") or "PENDING")
        cur_memo = str(neg.get("counterparty_info") or "").strip()

        m_orig = _LINKED_ORIG_TX_RE.search(cur_memo)
        linked_pid = int(m_orig.group(1)) if m_orig else None
        if linked_pid is not None and linked_pid in pos_by_id and not (force_resync and in_scope):
            already_offset_by_pos[linked_pid] = already_offset_by_pos.get(linked_pid, 0) + abs(
                int(neg["total_amount"])
            )
            orig_row = pos_by_id[linked_pid]
            orig_code = str(orig_row.get("account_code") or "999")
            if (
                in_scope
                and not is_exported
                and nid not in manual_ids
                and orig_code != "999"
                and (
                    cur_code != orig_code
                    or cur_vat in ("PENDING", "PENDING_CHECK")
                )
            ):
                sync_linked_negative_cancellations_for_tx(cursor, linked_pid)
                synced_existing_links_count += 1
            continue

        if not in_scope:
            continue
        if is_exported and cur_code != "999":
            continue
        if nid in manual_ids and cur_code != "999":
            continue

        is_orphan_auto_memo = cur_memo.startswith("카드승인 취소·환불 차감 전표 (원거래 이전기간")
        needs_processing = (
            cur_code == "999"
            or cur_vat in ("PENDING", "PENDING_CHECK")
            or (cur_code != "900" and not cur_memo)
            or is_orphan_auto_memo
            or (force_resync and (not cur_memo or is_auto_cancel_memo(cur_memo)))
        )
        if needs_processing:
            target_neg_rows.append(neg)

    tier_counts: Dict[str, int] = {
        "EXACT_APPROVAL_NO": 0,
        "EXACT_SINGLE_OFFSET": 0,
        "SPLIT_GROUP_OFFSET": 0,
        "PARTIAL_REFUND_OFFSET": 0,
        "STANDALONE_CANCEL_FALLBACK": 0,
    }
    processed_items: List[Dict[str, Any]] = []
    paired_positive_ids: Set[int] = set()
    skipped_matched_only_count = 0
    resolved_neg_ids: Set[int] = set()

    def _remaining_pos_amount(p_row: Dict[str, Any]) -> int:
        pid = int(p_row["tx_id"])
        return int(p_row["total_amount"]) - already_offset_by_pos.get(pid, 0)

    def _date_within_window(neg_row: Dict[str, Any], pos_row: Dict[str, Any]) -> Optional[int]:
        n_ord = _parse_tx_date_ordinal(neg_row.get("transacted_at"))
        p_ord = _parse_tx_date_ordinal(pos_row.get("transacted_at"))
        if n_ord is None or p_ord is None:
            return 0
        diff = n_ord - p_ord
        if diff < -2 or diff > max_lookback:
            return None
        return diff

    def _resolve_pair_account_for_unclassified_pos(pos_row: Dict[str, Any]) -> Optional[str]:
        ev = evaluate_tax_rules(
            cursor,
            str(pos_row.get("raw_merchant_name") or ""),
            pos_row.get("biz_reg_no"),
        )
        if ev["account_code"] != "999":
            return str(ev["account_code"])
        if policy == "matched_only":
            return None
        if policy == "exclude_900":
            return "900"
        return "830"

    # Tier 1: Exact Approval Number Match
    for neg in target_neg_rows:
        nid = int(neg["tx_id"])
        n_app = str(neg.get("approval_no") or "").strip()
        if not n_app:
            continue
        abs_amt = abs(int(neg["total_amount"]))
        matched_pos: Optional[Dict[str, Any]] = None
        for p in pos_by_id.values():
            if str(p.get("approval_no") or "").strip() != n_app:
                continue
            if _remaining_pos_amount(p) < abs_amt:
                continue
            matched_pos = p
            break
        if matched_pos is None:
            continue

        pid = int(matched_pos["tx_id"])
        p_code = str(matched_pos.get("account_code") or "999")
        p_ymd = str(matched_pos.get("transacted_at") or "")[:10]
        n_ymd = str(neg.get("transacted_at") or "")[:10]
        if p_code == "999":
            pair_code = _resolve_pair_account_for_unclassified_pos(matched_pos)
            if pair_code is None:
                skipped_matched_only_count += 1
                resolved_neg_ids.add(nid)
                continue
            p_exported = bool(str(matched_pos.get("exported_year_month") or "").strip())
            if not p_exported and pid not in manual_ids and int(matched_pos["total_amount"]) == abs_amt:
                _apply_tx_cancel_resolution(
                    cursor,
                    tx_row=matched_pos,
                    target_code=pair_code,
                    memo=f"카드승인 취소대상 원거래 (취소전표 #{nid} {n_ymd} 전액상계)",
                    preferred_vat_type=str(matched_pos.get("vat_deduction_type") or ""),
                    preferred_reason=matched_pos.get("non_deduct_reason"),
                )
                paired_positive_ids.add(pid)
            target_code = pair_code
            pref_vat = str(matched_pos.get("vat_deduction_type") or "")
            pref_rsn = matched_pos.get("non_deduct_reason")
        else:
            target_code = p_code
            pref_vat = str(matched_pos.get("vat_deduction_type") or "")
            pref_rsn = matched_pos.get("non_deduct_reason")

        snip = _truncate_memo_snippet(matched_pos.get("counterparty_info"))
        if int(matched_pos["total_amount"]) == abs_amt:
            memo = f"카드승인 전액취소 차감 (원거래 #{pid} {p_ymd} 상계{snip})"
        else:
            memo = (
                f"카드 부분취소·환불 차감 (원거래 #{pid} {p_ymd} "
                f"{int(matched_pos['total_amount']):,}원 중 부분차감{snip})"
            )
        upd = _apply_tx_cancel_resolution(
            cursor,
            tx_row=neg,
            target_code=target_code,
            memo=memo,
            preferred_vat_type=pref_vat,
            preferred_reason=pref_rsn,
        )
        already_offset_by_pos[pid] = already_offset_by_pos.get(pid, 0) + abs_amt
        resolved_neg_ids.add(nid)
        tier_counts["EXACT_APPROVAL_NO"] += 1
        processed_items.append({**upd, "match_tier": "EXACT_APPROVAL_NO", "matched_orig_tx_id": pid})

    # Tier 2: 1:1 Exact Single Full Cancellation Match (pos.total_amount == abs(neg.total_amount))
    for neg in target_neg_rows:
        nid = int(neg["tx_id"])
        if nid in resolved_neg_ids:
            continue
        abs_amt = abs(int(neg["total_amount"]))
        best_pos: Optional[Dict[str, Any]] = None
        best_rank: Optional[Tuple[int, int, int, int]] = None
        for p in pos_by_id.values():
            pid = int(p["tx_id"])
            if int(p["total_amount"]) != abs_amt or already_offset_by_pos.get(pid, 0) > 0:
                continue
            if not _is_compatible_cancel_card(neg.get("card_last4"), p.get("card_last4")):
                continue
            if not _is_compatible_cancel_merchant(
                neg.get("raw_merchant_name"),
                neg.get("biz_reg_no"),
                p.get("raw_merchant_name"),
                p.get("biz_reg_no"),
            ):
                continue
            diff = _date_within_window(neg, p)
            if diff is None:
                continue
            p_classified = 0 if str(p.get("account_code") or "999") != "999" else 1
            order_pen = 0 if diff >= 0 else 1
            rank = (p_classified, order_pen, abs(diff), -pid)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_pos = p

        if best_pos is None:
            continue

        pid = int(best_pos["tx_id"])
        p_code = str(best_pos.get("account_code") or "999")
        p_ymd = str(best_pos.get("transacted_at") or "")[:10]
        n_ymd = str(neg.get("transacted_at") or "")[:10]

        if p_code == "999":
            pair_code = _resolve_pair_account_for_unclassified_pos(best_pos)
            if pair_code is None:
                skipped_matched_only_count += 1
                resolved_neg_ids.add(nid)
                continue
            p_exported = bool(str(best_pos.get("exported_year_month") or "").strip())
            if not p_exported and pid not in manual_ids:
                _apply_tx_cancel_resolution(
                    cursor,
                    tx_row=best_pos,
                    target_code=pair_code,
                    memo=f"카드승인 취소대상 원거래 (취소전표 #{nid} {n_ymd} 전액상계)",
                    preferred_vat_type=str(best_pos.get("vat_deduction_type") or ""),
                    preferred_reason=best_pos.get("non_deduct_reason"),
                )
                paired_positive_ids.add(pid)
            target_code = pair_code
            pref_vat = str(best_pos.get("vat_deduction_type") or "")
            pref_rsn = best_pos.get("non_deduct_reason")
        else:
            target_code = p_code
            pref_vat = str(best_pos.get("vat_deduction_type") or "")
            pref_rsn = best_pos.get("non_deduct_reason")

        snip = _truncate_memo_snippet(best_pos.get("counterparty_info"))
        memo = f"카드승인 전액취소 차감 (원거래 #{pid} {p_ymd} 상계{snip})"
        upd = _apply_tx_cancel_resolution(
            cursor,
            tx_row=neg,
            target_code=target_code,
            memo=memo,
            preferred_vat_type=pref_vat,
            preferred_reason=pref_rsn,
        )
        already_offset_by_pos[pid] = already_offset_by_pos.get(pid, 0) + abs_amt
        resolved_neg_ids.add(nid)
        tier_counts["EXACT_SINGLE_OFFSET"] += 1
        processed_items.append(
            {**upd, "match_tier": "EXACT_SINGLE_OFFSET", "matched_orig_tx_id": pid}
        )

    # Tier 3: Split Group Sum Offset (e.g. -92,590 + -13,210 == +105,800; -269,785 + -20,000 == +289,785)
    unresolved_for_split = [n for n in target_neg_rows if int(n["tx_id"]) not in resolved_neg_ids]
    split_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for neg in unresolved_for_split:
        n_ymd = str(neg.get("transacted_at") or "")[:10]
        m_grp = _cancel_merchant_group_key(neg.get("raw_merchant_name"), neg.get("biz_reg_no"))
        split_buckets.setdefault((n_ymd, m_grp), []).append(neg)

    for bucket_rows in split_buckets.values():
        if len(bucket_rows) < 2 or len(bucket_rows) > 8:
            continue
        remaining_bucket = [b for b in bucket_rows if int(b["tx_id"]) not in resolved_neg_ids]
        subset_sizes = [len(remaining_bucket)] + list(
            range(min(4, len(remaining_bucket) - 1), 1, -1)
        )
        for sz in subset_sizes:
            if len(remaining_bucket) < sz:
                continue
            matched_in_size = False
            for combo in itertools.combinations(remaining_bucket, sz):
                if any(int(x["tx_id"]) in resolved_neg_ids for x in combo):
                    continue
                combo_sum = sum(abs(int(x["total_amount"])) for x in combo)
                best_split_pos: Optional[Dict[str, Any]] = None
                best_split_rank: Optional[Tuple[int, int, int, int]] = None
                for p in pos_by_id.values():
                    pid = int(p["tx_id"])
                    if int(p["total_amount"]) != combo_sum or already_offset_by_pos.get(pid, 0) > 0:
                        continue
                    if not all(
                        _is_compatible_cancel_card(x.get("card_last4"), p.get("card_last4"))
                        and _is_compatible_cancel_merchant(
                            x.get("raw_merchant_name"),
                            x.get("biz_reg_no"),
                            p.get("raw_merchant_name"),
                            p.get("biz_reg_no"),
                        )
                        for x in combo
                    ):
                        continue
                    diff = _date_within_window(combo[0], p)
                    if diff is None:
                        continue
                    p_classified = 0 if str(p.get("account_code") or "999") != "999" else 1
                    order_pen = 0 if diff >= 0 else 1
                    rank = (p_classified, order_pen, abs(diff), -pid)
                    if best_split_rank is None or rank < best_split_rank:
                        best_split_rank = rank
                        best_split_pos = p

                if best_split_pos is None:
                    continue

                pid = int(best_split_pos["tx_id"])
                p_code = str(best_split_pos.get("account_code") or "999")
                p_ymd = str(best_split_pos.get("transacted_at") or "")[:10]
                combo_ids_str = ",".join(f"#{int(x['tx_id'])}" for x in combo)
                if p_code == "999":
                    pair_code = _resolve_pair_account_for_unclassified_pos(best_split_pos)
                    if pair_code is None:
                        for x in combo:
                            resolved_neg_ids.add(int(x["tx_id"]))
                            skipped_matched_only_count += 1
                        continue
                    p_exported = bool(str(best_split_pos.get("exported_year_month") or "").strip())
                    if not p_exported and pid not in manual_ids:
                        _apply_tx_cancel_resolution(
                            cursor,
                            tx_row=best_split_pos,
                            target_code=pair_code,
                            memo=f"카드승인 취소대상 원거래 (분할취소 {combo_ids_str} 전액상계)",
                            preferred_vat_type=str(best_split_pos.get("vat_deduction_type") or ""),
                            preferred_reason=best_split_pos.get("non_deduct_reason"),
                        )
                        paired_positive_ids.add(pid)
                    target_code = pair_code
                    pref_vat = str(best_split_pos.get("vat_deduction_type") or "")
                    pref_rsn = best_split_pos.get("non_deduct_reason")
                else:
                    target_code = p_code
                    pref_vat = str(best_split_pos.get("vat_deduction_type") or "")
                    pref_rsn = best_split_pos.get("non_deduct_reason")

                snip = _truncate_memo_snippet(best_split_pos.get("counterparty_info"))
                for x in combo:
                    xid = int(x["tx_id"])
                    memo = (
                        f"카드승인 분할취소 차감 (원거래 #{pid} {p_ymd} "
                        f"합계 {combo_sum:,}원 상계{snip})"
                    )
                    upd = _apply_tx_cancel_resolution(
                        cursor,
                        tx_row=x,
                        target_code=target_code,
                        memo=memo,
                        preferred_vat_type=pref_vat,
                        preferred_reason=pref_rsn,
                    )
                    resolved_neg_ids.add(xid)
                    tier_counts["SPLIT_GROUP_OFFSET"] += 1
                    processed_items.append(
                        {**upd, "match_tier": "SPLIT_GROUP_OFFSET", "matched_orig_tx_id": pid}
                    )
                already_offset_by_pos[pid] = already_offset_by_pos.get(pid, 0) + combo_sum
                matched_in_size = True
                break
            if matched_in_size:
                remaining_bucket = [
                    b for b in remaining_bucket if int(b["tx_id"]) not in resolved_neg_ids
                ]

    # Tier 4: Partial Refund / Fee-Deducted Cancellation against Larger Classified Order
    for neg in target_neg_rows:
        nid = int(neg["tx_id"])
        if nid in resolved_neg_ids:
            continue
        abs_amt = abs(int(neg["total_amount"]))
        best_part_pos: Optional[Dict[str, Any]] = None
        best_part_rank: Optional[Tuple[int, int, int, int, int]] = None
        for p in pos_by_id.values():
            pid = int(p["tx_id"])
            p_code = str(p.get("account_code") or "999")
            if p_code == "999":
                continue
            if int(p["total_amount"]) <= abs_amt or _remaining_pos_amount(p) < abs_amt:
                continue
            if not _is_compatible_cancel_card(neg.get("card_last4"), p.get("card_last4")):
                continue
            if not _is_compatible_cancel_merchant(
                neg.get("raw_merchant_name"),
                neg.get("biz_reg_no"),
                p.get("raw_merchant_name"),
                p.get("biz_reg_no"),
            ):
                continue
            diff = _date_within_window(neg, p)
            if diff is None:
                continue
            order_pen = 0 if diff >= 0 else 1
            p_memo = str(p.get("counterparty_info") or "")
            multi_bonus = 0 if "외 " in p_memo else 1
            rank = (order_pen, abs(diff), multi_bonus, int(p["total_amount"]) - abs_amt, -pid)
            if best_part_rank is None or rank < best_part_rank:
                best_part_rank = rank
                best_part_pos = p

        if best_part_pos is None:
            continue

        pid = int(best_part_pos["tx_id"])
        p_code = str(best_part_pos["account_code"])
        p_ymd = str(best_part_pos.get("transacted_at") or "")[:10]
        snip = _truncate_memo_snippet(best_part_pos.get("counterparty_info"))
        memo = (
            f"카드 부분취소·환불 차감 (원거래 #{pid} {p_ymd} "
            f"{int(best_part_pos['total_amount']):,}원 중 부분차감{snip})"
        )
        upd = _apply_tx_cancel_resolution(
            cursor,
            tx_row=neg,
            target_code=p_code,
            memo=memo,
            preferred_vat_type=str(best_part_pos.get("vat_deduction_type") or ""),
            preferred_reason=best_part_pos.get("non_deduct_reason"),
        )
        already_offset_by_pos[pid] = already_offset_by_pos.get(pid, 0) + abs_amt
        resolved_neg_ids.add(nid)
        tier_counts["PARTIAL_REFUND_OFFSET"] += 1
        processed_items.append(
            {**upd, "match_tier": "PARTIAL_REFUND_OFFSET", "matched_orig_tx_id": pid}
        )

    # Tier 5: Standalone Prior-Period Cancellation Fallback
    for neg in target_neg_rows:
        nid = int(neg["tx_id"])
        if nid in resolved_neg_ids:
            continue
        m_name = str(neg.get("raw_merchant_name") or "")
        ev = evaluate_tax_rules(cursor, m_name, neg.get("biz_reg_no"))
        if ev["account_code"] != "999":
            t_code = str(ev["account_code"])
            t_vat = str(ev["vat_deduction_type"] or "")
            t_rsn = ev.get("non_deduct_reason")
            memo = f"카드승인 취소·환불 차감 ({ev['account_name']})"
        elif policy == "matched_only":
            skipped_matched_only_count += 1
            continue
        elif policy == "exclude_900":
            t_code = "900"
            t_vat = "NON_DEDUCTIBLE"
            t_rsn = "PERSONAL_USE"
            memo = "카드승인 취소·환불 차감 전표 (경비제외 상계)"
        else:
            # Check dominant classified positive history for same card & merchant group
            hist_counts: Dict[str, Tuple[int, str, Optional[str]]] = {}
            for p in pos_by_id.values():
                pc = str(p.get("account_code") or "999")
                if pc in ("999", "900"):
                    continue
                if not _is_compatible_cancel_card(neg.get("card_last4"), p.get("card_last4")):
                    continue
                if not _is_compatible_cancel_merchant(
                    m_name, neg.get("biz_reg_no"), p.get("raw_merchant_name"), p.get("biz_reg_no")
                ):
                    continue
                prev_cnt, pv, pr = hist_counts.get(
                    pc, (0, str(p.get("vat_deduction_type") or ""), p.get("non_deduct_reason"))
                )
                hist_counts[pc] = (prev_cnt + 1, pv, pr)
            if hist_counts:
                best_hc = max(hist_counts.items(), key=lambda kv: kv[1][0])
                t_code = best_hc[0]
                t_vat = best_hc[1][1]
                t_rsn = best_hc[1][2]
            else:
                t_code = "830"
                t_vat = "DEDUCTIBLE"
                t_rsn = None
            memo = "카드승인 취소·환불 차감 전표 (원거래 이전기간 상계)"

        upd = _apply_tx_cancel_resolution(
            cursor,
            tx_row=neg,
            target_code=t_code,
            memo=memo,
            preferred_vat_type=t_vat,
            preferred_reason=t_rsn,
        )
        resolved_neg_ids.add(nid)
        tier_counts["STANDALONE_CANCEL_FALLBACK"] += 1
        processed_items.append(
            {**upd, "match_tier": "STANDALONE_CANCEL_FALLBACK", "matched_orig_tx_id": None}
        )

    return {
        "status": "processed",
        "year_month": clean_ym or "ALL",
        "unmatched_fallback_policy": policy,
        "scanned_negative_count": len(all_neg_rows),
        "candidate_negative_count": len(target_neg_rows),
        "processed_negative_count": len(processed_items),
        "paired_positive_count": len(paired_positive_ids),
        "synced_existing_links_count": synced_existing_links_count,
        "skipped_matched_only_count": skipped_matched_only_count,
        "updated_total_count": (
            len(processed_items) + len(paired_positive_ids) + synced_existing_links_count
        ),
        "tier_breakdown": tier_counts,
        "items": processed_items,
    }
