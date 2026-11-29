"""3-Stage Reconciliation Engine for merging SMS drafts, OCR receipts, and Hometax records."""

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from sololedger.models import ReconcileItem
from sololedger.tax_engine import (
    calculate_supply_and_vat,
    evaluate_tax_rules,
    generate_default_memo,
)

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
    if item.tax_type_code == "EXEMPT":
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
    supply_val, vat_val = _resolve_supply_and_vat(item, vat_ded_type)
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
