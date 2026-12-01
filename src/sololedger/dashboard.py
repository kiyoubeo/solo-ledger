"""Lightweight Web Dashboard and Inline Ledger Management for SoloLedger."""

import calendar
import html
import json
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sololedger import __version__
from sololedger.archiver import compute_sha256_hex, save_receipt_files
from sololedger.config import settings
from sololedger.reconciler import (
    auto_process_negative_cancellations,
    sync_linked_negative_cancellations_for_tx,
)
from sololedger.sms_parser import (
    format_card_label,
    load_corp_card_policy,
    sanitize_card_folder_name,
)
from sololedger.tax_engine import (
    calculate_supply_and_vat,
    evaluate_tax_rules,
    generate_default_memo,
    is_medical_or_pharmacy_merchant,
    is_uncertain_item_merchant,
    learn_merchant_rule,
    normalize_core_merchant_name,
)
from sololedger.telegram_bot import _detect_memo_account_override, _refresh_receipt_archived_filename
from sololedger.vehicle_tracker import get_vehicle_expense_summary

ACCOUNT_CODE_CATALOG: Dict[str, str] = {
    "501": "원재료비",
    "511": "외주용역비",
    "811": "복리후생비",
    "812": "여비교통비",
    "813": "기업업무추진비",
    "821": "보험료",
    "822": "차량유지비",
    "826": "도서인쇄비",
    "830": "소모품비",
    "831": "지급수수료",
    "212": "비품",
    "900": "경비제외(가지급금/사적사용)",
    "999": "가계정(미분류)",
}


def _record_manual_classification(
    cursor: sqlite3.Cursor, tx_id: int, account_code: str
) -> None:
    """Persist or clear manual user confirmation marker so reapply_rules preserves saved choices."""
    cursor.execute(
        "DELETE FROM workflow_checkpoints WHERE tx_id = ? AND graph_name = 'manual_classification'",
        (tx_id,),
    )
    if account_code != "999":
        cursor.execute(
            """
            INSERT INTO workflow_checkpoints (
                tx_id, graph_name, current_node, status, state_json
            ) VALUES (?, 'manual_classification', 'user_saved', 'COMPLETED', ?)
            """,
            (tx_id, json.dumps({"account_code": account_code}, ensure_ascii=False)),
        )


def update_transaction_classification(
    cursor: sqlite3.Cursor,
    tx_id: int,
    account_code: Optional[str] = None,
    account_name: Optional[str] = None,
    vat_deduction_type: Optional[str] = None,
    non_deduct_reason: Optional[str] = None,
    counterparty_info: Optional[str] = None,
    apply_to_same_merchant: bool = True,
) -> Dict[str, Any]:
    """Update a transaction's account classification, VAT deduction status, or memo."""
    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
    row = cursor.fetchone()
    if row is None:
        raise ValueError(f"Transaction #{tx_id} not found.")

    resolved_code = account_code or row["account_code"]
    resolved_name = account_name or ACCOUNT_CODE_CATALOG.get(resolved_code, row["account_name"])
    resolved_vat_type = vat_deduction_type or row["vat_deduction_type"]
    resolved_reason = non_deduct_reason if non_deduct_reason is not None else row["non_deduct_reason"]
    was_exempt = (
        row["vat_deduction_type"] == "EXEMPT"
        and int(row["vat_amount"]) == 0
        and int(row["supply_value"]) == int(row["total_amount"])
    )

    if resolved_code == "900":
        resolved_vat_type = "NON_DEDUCTIBLE"
        resolved_reason = "PERSONAL_USE"
    elif resolved_code == "813" and vat_deduction_type is None:
        resolved_vat_type = "NON_DEDUCTIBLE"
        resolved_reason = resolved_reason or "ENTERTAINMENT"
    elif resolved_code == "822" and vat_deduction_type is None:
        resolved_vat_type = "NON_DEDUCTIBLE"
        resolved_reason = resolved_reason or "PASSENGER_CAR"
    elif resolved_code == "812" and vat_deduction_type is None and not was_exempt:
        resolved_vat_type = "NON_DEDUCTIBLE"
        resolved_reason = resolved_reason or "PASSENGER_TRANSPORT"
    elif resolved_code != "999" and resolved_vat_type in ("PENDING", "PENDING_CHECK"):
        resolved_vat_type = "DEDUCTIBLE"

    if resolved_code not in ("900", "813", "822", "812") and resolved_reason in (
        "PERSONAL_USE",
        "ENTERTAINMENT",
        "PASSENGER_CAR",
        "PASSENGER_TRANSPORT",
    ) and non_deduct_reason is None:
        resolved_reason = None

    is_vehicle = 1 if resolved_code == "822" else 0
    if was_exempt:
        supply_value, vat_amount = int(row["total_amount"]), 0
    else:
        supply_value, vat_amount = calculate_supply_and_vat(
            int(row["total_amount"]), resolved_vat_type
        )
    raw_memo = counterparty_info if counterparty_info is not None else row["counterparty_info"]
    resolved_memo = (
        raw_memo
        if (raw_memo or "").strip()
        else generate_default_memo(
            resolved_code,
            row["raw_merchant_name"],
            require_memo_prompt=False,
            allow_uncertain_merchant=True,
        )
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
        (
            resolved_code,
            resolved_name,
            resolved_vat_type,
            resolved_reason,
            is_vehicle,
            supply_value,
            vat_amount,
            resolved_memo,
            tx_id,
        ),
    )
    _record_manual_classification(cursor, tx_id, resolved_code)

    propagated_count = 0
    can_propagate = (
        apply_to_same_merchant
        and resolved_code != "999"
        and not is_uncertain_item_merchant(row["raw_merchant_name"])
    )
    if can_propagate:
        learn_merchant_rule(
            cursor,
            row["raw_merchant_name"],
            resolved_code,
            resolved_name,
            resolved_vat_type,
            resolved_reason,
        )
        target_raw_m = str(row["raw_merchant_name"] or "")
        target_core_m = normalize_core_merchant_name(target_raw_m)
        cursor.execute(
            """
            SELECT tx_id, raw_merchant_name, total_amount, supply_value, vat_amount,
                   vat_deduction_type, counterparty_info
            FROM card_transactions
            WHERE tx_id != ?
              AND account_code = '999'
            """,
            (tx_id,),
        )
        candidate_peers = cursor.fetchall()
        peer_rows = []
        for cand in candidate_peers:
            cand_m = str(cand["raw_merchant_name"] or "")
            if cand_m == target_raw_m:
                peer_rows.append(cand)
            elif (
                target_core_m
                and len(target_core_m) >= 2
                and normalize_core_merchant_name(cand_m) == target_core_m
                and not is_uncertain_item_merchant(cand_m)
            ):
                peer_rows.append(cand)
        for peer in peer_rows:
            peer_exempt = (
                peer["vat_deduction_type"] == "EXEMPT"
                and int(peer["vat_amount"]) == 0
                and int(peer["supply_value"]) == int(peer["total_amount"])
            )
            if peer_exempt:
                p_supply, p_vat = int(peer["total_amount"]), 0
                p_vat_type = "NON_DEDUCTIBLE" if resolved_code == "900" else "EXEMPT"
            else:
                p_vat_type = resolved_vat_type
                p_supply, p_vat = calculate_supply_and_vat(int(peer["total_amount"]), p_vat_type)
            p_memo = (peer["counterparty_info"] or "").strip() or resolved_memo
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
                (
                    resolved_code,
                    resolved_name,
                    p_vat_type,
                    resolved_reason,
                    is_vehicle,
                    p_supply,
                    p_vat,
                    p_memo,
                    peer["tx_id"],
                ),
            )
            _record_manual_classification(cursor, int(peer["tx_id"]), resolved_code)
            _refresh_receipt_archived_filename(cursor, int(peer["tx_id"]))
            sync_linked_negative_cancellations_for_tx(cursor, int(peer["tx_id"]))
            propagated_count += 1

    synced_cancel_count = sync_linked_negative_cancellations_for_tx(cursor, tx_id)
    archived_file_name = _refresh_receipt_archived_filename(cursor, tx_id)
    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
    updated = dict(cursor.fetchone())
    updated["archived_file_name"] = archived_file_name
    updated["propagated_merchant_count"] = propagated_count
    updated["synced_cancel_count"] = synced_cancel_count
    return updated


def bulk_update_transactions(
    cursor: sqlite3.Cursor,
    tx_ids: List[int],
    account_code: str,
    account_name: Optional[str] = None,
    vat_deduction_type: Optional[str] = None,
    non_deduct_reason: Optional[str] = None,
    counterparty_info: Optional[str] = None,
    apply_to_same_merchant: bool = False,
) -> Dict[str, Any]:
    """Batch update account classification and memo across multiple selected transactions."""
    clean_ids = sorted({int(tid) for tid in tx_ids if int(tid) > 0})
    updated_items: List[Dict[str, Any]] = []
    skipped_ids: List[int] = []
    memo_arg = counterparty_info if (counterparty_info or "").strip() else None

    for tid in clean_ids:
        cursor.execute("SELECT tx_id FROM card_transactions WHERE tx_id = ?", (tid,))
        if cursor.fetchone() is None:
            skipped_ids.append(tid)
            continue
        res = update_transaction_classification(
            cursor,
            tx_id=tid,
            account_code=account_code,
            account_name=account_name,
            vat_deduction_type=vat_deduction_type,
            non_deduct_reason=non_deduct_reason,
            counterparty_info=memo_arg,
            apply_to_same_merchant=apply_to_same_merchant,
        )
        updated_items.append(res)

    return {
        "status": "bulk_updated",
        "requested_count": len(clean_ids),
        "updated_count": len(updated_items),
        "skipped_ids": skipped_ids,
        "account_code": account_code,
        "updated_tx_ids": [int(it["tx_id"]) for it in updated_items],
    }


def delete_transactions_by_ids(
    cursor: sqlite3.Cursor,
    tx_ids: List[int],
) -> Dict[str, Any]:
    """Delete specified transactions (e.g. demo/test/duplicate rows) and linked receipt metadata."""
    clean_ids = sorted({int(tid) for tid in tx_ids if int(tid) > 0})
    if not clean_ids:
        return {"status": "deleted", "deleted_count": 0, "deleted_tx_ids": []}

    placeholders = ",".join("?" for _ in clean_ids)
    cursor.execute(
        f"SELECT tx_id FROM card_transactions WHERE tx_id IN ({placeholders})",
        clean_ids,
    )
    existing_ids = [int(r[0]) for r in cursor.fetchall()]
    if not existing_ids:
        return {"status": "deleted", "deleted_count": 0, "deleted_tx_ids": []}

    ex_ph = ",".join("?" for _ in existing_ids)
    cursor.execute(f"DELETE FROM receipt_ocr_metadata WHERE tx_id IN ({ex_ph})", existing_ids)
    cursor.execute(f"DELETE FROM workflow_checkpoints WHERE tx_id IN ({ex_ph})", existing_ids)
    cursor.execute(f"DELETE FROM card_transactions WHERE tx_id IN ({ex_ph})", existing_ids)
    return {
        "status": "deleted",
        "deleted_count": len(existing_ids),
        "deleted_tx_ids": existing_ids,
    }


_SYSTEM_AUTO_MEMOS = {
    "내장목공사·인테리어 현장 자재 및 공구 구입",
    "인테리어 현장 준공·마감 청소자재 구입",
    "인테리어·목공사 현장 중기·장비 임대료",
    "현장 시공자재 및 디자인 샘플 화물 운송료",
    "도배·내장목공사 시공 기술연수 및 외주용역",
    "인테리어·내장목공사 현장 시공 외주용역비",
    "사무실 소모품 및 생활잡화 구입",
    "업무용 IT구독·통신·교통 수수료",
    "업무용 IT구독·통신 수수료",
    "법인카드 알림서비스 수수료",
    "업무용 우편·등기 발송 수수료",
    "대표자(임직원) 식대 및 복리후생",
    "현장 시공·디자인 업무 식대 및 복리후생",
    "현장 시공 부자재·마감용품 및 사무실 소모품 구입",
    "공간디자인·인테리어 현장 스타일링 소품 및 샘플 구입",
    "디자인·현장 업무용 IT 주변기기 및 소모품 구입",
    "디자인·현장 소모품 및 사무용품 구입",
    "인테리어·공간디자인 현장 가구·조명·스타일링 자재 구입",
    "사무용 문구 및 소모품 구입",
    "사무용 비품 취득",
    "업무용 보험료(여행자·배상책임 등)",
    "업무용 도서 구입 및 인쇄",
    "업무용승용차 주유비",
    "차량 주차료",
    "업무용승용차 정비·유지",
    "하이패스 통행료",
    "업무용승용차 자동차세 납부",
    "업무용 대중교통·여비교통비",
    "대중교통(버스·지하철) 교통카드 이용",
    "출장·여비 항공권 발권",
    "출장·여비 선박권 발권",
    "출장·여비 여행플랫폼 수수료",
    "법인 등기부등본·제증명 발급 수수료",
    "관공서 제증명 발급 및 행정 수수료",
    "사적사용·가사경비 제외 (대표자 가지급금/가수금 정산)",
}


def auto_exclude_medical_pharmacy_transactions(cursor: sqlite3.Cursor) -> Dict[str, Any]:
    """Automatically reclassify unconfirmed '999' pharmacy & hospital rows to '900' 경비제외."""
    cursor.execute(
        """
        SELECT tx_id, raw_merchant_name, biz_reg_no, total_amount,
               supply_value, vat_amount, vat_deduction_type,
               counterparty_info, reconcile_status
        FROM card_transactions
        WHERE account_code = '999'
          AND reconcile_status != 'CANCELED'
          AND total_amount > 0
        """
    )
    rows = cursor.fetchall()
    updated_ids: List[int] = []
    for r in rows:
        tx_id = int(r["tx_id"])
        m_name = str(r["raw_merchant_name"] or "")
        cur_memo = str(r["counterparty_info"] or "").strip()
        if cur_memo and cur_memo not in _SYSTEM_AUTO_MEMOS:
            continue
        if not is_medical_or_pharmacy_merchant(m_name):
            rule_eval = evaluate_tax_rules(cursor, m_name, r["biz_reg_no"])
            if rule_eval["account_code"] != "900":
                continue
        was_exempt = (
            r["vat_deduction_type"] == "EXEMPT"
            and int(r["vat_amount"]) == 0
            and int(r["supply_value"]) == int(r["total_amount"])
        )
        if r["reconcile_status"] == "HOMETAX_VERIFIED" or was_exempt:
            sup, vat = int(r["supply_value"]), int(r["vat_amount"])
        else:
            sup, vat = calculate_supply_and_vat(int(r["total_amount"]), "NON_DEDUCTIBLE")
        excl_memo = generate_default_memo("900", m_name, require_memo_prompt=False)
        cursor.execute(
            """
            UPDATE card_transactions
            SET account_code = '900',
                account_name = '경비제외',
                vat_deduction_type = 'NON_DEDUCTIBLE',
                non_deduct_reason = 'PERSONAL_USE',
                is_vehicle_expense = 0,
                supply_value = ?,
                vat_amount = ?,
                counterparty_info = COALESCE(?, counterparty_info),
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ?
            """,
            (sup, vat, excl_memo, tx_id),
        )
        _refresh_receipt_archived_filename(cursor, tx_id)
        sync_linked_negative_cancellations_for_tx(cursor, tx_id)
        updated_ids.append(tx_id)
    return {
        "updated_count": len(updated_ids),
        "updated_tx_ids": updated_ids,
    }


def reapply_tax_rules_to_ledger(cursor: sqlite3.Cursor) -> Dict[str, Any]:
    """Re-evaluate tax classification rules and populate smart default memos across ledger rows."""
    # First normalize VAT on unexported rows belonging to EXEMPT merchants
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
        WHERE biz_reg_no IN (SELECT biz_reg_no FROM merchants WHERE tax_type_code = 'EXEMPT')
          AND reconcile_status != 'CANCELED'
          AND (exported_year_month IS NULL OR exported_year_month = '')
          AND (
            vat_deduction_type IN ('DEDUCTIBLE', 'PENDING', 'PENDING_CHECK')
            OR (vat_deduction_type = 'EXEMPT' AND vat_amount != 0)
          )
        """
    )
    exempt_synced_count = cursor.rowcount

    cursor.execute(
        """
        SELECT DISTINCT tx_id
        FROM receipt_ocr_metadata
        WHERE tx_id IS NOT NULL AND source_channel != 'AUTO_SLIP'
        """
    )
    confirmed_tx_ids = {int(row[0]) for row in cursor.fetchall()}

    cursor.execute(
        """
        SELECT DISTINCT tx_id
        FROM workflow_checkpoints
        WHERE graph_name = 'manual_classification' AND status = 'COMPLETED'
        """
    )
    manually_confirmed_tx_ids = {int(row[0]) for row in cursor.fetchall()}
    confirmed_tx_ids |= manually_confirmed_tx_ids

    cursor.execute(
        """
        SELECT tx_id, raw_merchant_name, biz_reg_no, total_amount,
               supply_value, vat_amount, reconcile_status, exported_year_month,
               account_code, account_name, vat_deduction_type,
               non_deduct_reason, counterparty_info
        FROM card_transactions
        WHERE reconcile_status != 'CANCELED'
        """
    )
    rows = cursor.fetchall()
    reclassified_count = 0
    auto_memo_filled_count = 0

    for r in rows:
        if int(r["total_amount"]) < 0:
            continue
        tx_id = int(r["tx_id"])
        m_name = str(r["raw_merchant_name"] or "")
        cur_code = str(r["account_code"] or "999")
        cur_memo = str(r["counterparty_info"] or "").strip()
        is_exported = bool(str(r["exported_year_month"] or "").strip())
        if cur_code == "900":
            if not cur_memo:
                excl_memo = generate_default_memo("900", m_name, False)
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET counterparty_info = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE tx_id = ?
                    """,
                    (excl_memo, tx_id),
                )
                _refresh_receipt_archived_filename(cursor, tx_id)
                auto_memo_filled_count += 1
            continue

        if is_exported and cur_code != "999":
            continue

        has_confirmed_evidence = tx_id in confirmed_tx_ids
        has_user_custom_memo = bool(cur_memo) and (cur_memo not in _SYSTEM_AUTO_MEMOS)

        rule_eval = evaluate_tax_rules(cursor, m_name, r["biz_reg_no"])
        new_code = cur_code
        should_reclassify = False

        if not has_confirmed_evidence and not has_user_custom_memo:
            if rule_eval["account_code"] == "999" and cur_code != "999":
                if is_uncertain_item_merchant(m_name):
                    should_reclassify = True
            elif rule_eval["account_code"] != "999":
                if (
                    cur_code == "999"
                    or (
                        cur_code in ("830", "831", "812", "822")
                        and rule_eval["account_code"] != cur_code
                    )
                    or (rule_eval["account_code"] == "900" and cur_code != "900")
                ):
                    should_reclassify = True
        elif cur_memo and cur_code in ("999", "830", "831"):
            memo_override = _detect_memo_account_override(cur_memo)
            if memo_override and memo_override[0] == "812" and cur_code != "812":
                rule_eval = {
                    "account_code": "812",
                    "account_name": "여비교통비",
                    "vat_deduction_type": "NON_DEDUCTIBLE",
                    "non_deduct_reason": "PASSENGER_TRANSPORT",
                    "is_vehicle_expense": False,
                    "require_memo_prompt": False,
                }
                should_reclassify = True

        if should_reclassify:
            new_code = rule_eval["account_code"]
            new_name = rule_eval["account_name"]
            if new_code == "999":
                keep_tax_status = r["vat_deduction_type"] == "EXEMPT" or (
                    r["vat_deduction_type"] == "NON_DEDUCTIBLE"
                    and r["non_deduct_reason"] == "SIMPLIFIED_TAX"
                )
                new_vat_type = r["vat_deduction_type"] if keep_tax_status else "PENDING"
                new_reason = r["non_deduct_reason"] if keep_tax_status else None
                is_veh = 0
                if r["reconcile_status"] == "HOMETAX_VERIFIED":
                    sup, vat = int(r["supply_value"]), int(r["vat_amount"])
                else:
                    sup, vat = calculate_supply_and_vat(int(r["total_amount"]), new_vat_type)
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET account_code = '999',
                        account_name = '미분류',
                        vat_deduction_type = ?,
                        non_deduct_reason = ?,
                        is_vehicle_expense = 0,
                        supply_value = ?,
                        vat_amount = ?,
                        counterparty_info = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE tx_id = ?
                    """,
                    (new_vat_type, new_reason, sup, vat, tx_id),
                )
                cur_memo = ""
            else:
                was_pass_car_or_ent = r["non_deduct_reason"] in (
                    "PASSENGER_CAR",
                    "ENTERTAINMENT",
                    "PASSENGER_TRANSPORT",
                )
                was_exempt_row = (
                    r["vat_deduction_type"] == "EXEMPT"
                    and int(r["vat_amount"]) == 0
                    and int(r["supply_value"]) == int(r["total_amount"])
                )
                keep_hometax_non_ded = (
                    r["reconcile_status"] == "HOMETAX_VERIFIED"
                    and r["vat_deduction_type"] in ("EXEMPT", "NON_DEDUCTIBLE")
                    and not (was_pass_car_or_ent and rule_eval["vat_deduction_type"] == "DEDUCTIBLE")
                )
                if new_code == "900":
                    new_vat_type = "NON_DEDUCTIBLE"
                    new_reason = "PERSONAL_USE"
                    is_veh = 0
                else:
                    new_vat_type = (
                        r["vat_deduction_type"]
                        if keep_hometax_non_ded
                        else rule_eval["vat_deduction_type"]
                    )
                    new_reason = (
                        r["non_deduct_reason"]
                        if keep_hometax_non_ded and rule_eval["non_deduct_reason"] is None
                        else rule_eval["non_deduct_reason"]
                    )
                    is_veh = 1 if rule_eval["is_vehicle_expense"] else 0
                if r["reconcile_status"] == "HOMETAX_VERIFIED" or was_exempt_row:
                    sup, vat = int(r["supply_value"]), int(r["vat_amount"])
                else:
                    sup, vat = calculate_supply_and_vat(int(r["total_amount"]), new_vat_type)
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
                        updated_at = CURRENT_TIMESTAMP
                    WHERE tx_id = ?
                    """,
                    (new_code, new_name, new_vat_type, new_reason, is_veh, sup, vat, tx_id),
                )
                if new_code == "900":
                    sync_linked_negative_cancellations_for_tx(cursor, tx_id)
            _refresh_receipt_archived_filename(cursor, tx_id)
            reclassified_count += 1

        if new_code == "999":
            if not has_confirmed_evidence and not has_user_custom_memo and cur_memo:
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET counterparty_info = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE tx_id = ?
                    """,
                    (tx_id,),
                )
                _refresh_receipt_archived_filename(cursor, tx_id)
        elif not cur_memo or cur_memo in _SYSTEM_AUTO_MEMOS or (
            should_reclassify and not has_user_custom_memo
        ):
            req_prompt = bool(rule_eval.get("require_memo_prompt", False))
            allow_uncertain = tx_id in manually_confirmed_tx_ids
            auto_memo = generate_default_memo(
                new_code,
                m_name,
                False if allow_uncertain else req_prompt,
                allow_uncertain_merchant=allow_uncertain,
            )
            if auto_memo and auto_memo != cur_memo:
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET counterparty_info = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE tx_id = ?
                    """,
                    (auto_memo, tx_id),
                )
                _refresh_receipt_archived_filename(cursor, tx_id)
                auto_memo_filled_count += 1

    cancel_res = auto_process_negative_cancellations(cursor)
    cancel_updated = int(cancel_res.get("updated_total_count") or 0)
    total_updated = reclassified_count + auto_memo_filled_count + cancel_updated

    return {
        "status": "reapplied",
        "total_scanned": len(rows),
        "scanned_count": len(rows),
        "updated_count": total_updated,
        "reclassified_count": reclassified_count,
        "auto_memo_filled_count": auto_memo_filled_count,
        "exempt_synced_count": exempt_synced_count,
        "cancel_processed_count": int(cancel_res.get("processed_negative_count") or 0),
        "cancel_paired_positive_count": int(cancel_res.get("paired_positive_count") or 0),
        "auto_canceled_summary": cancel_res,
    }


def _normalize_date_str(val: Optional[str]) -> Optional[str]:
    """Normalize YYYY-MM-DD or YYYYMMDD date input string."""
    if not val:
        return None
    s = val.strip()
    if not s:
        return None
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def _quarter_date_bounds(year_val: int, quarter_val: int) -> Tuple[str, str]:
    """Return ('YYYY-MM-DD', 'YYYY-MM-DD') start/end bounds for a calendar quarter (1..4)."""
    q = max(1, min(4, int(quarter_val)))
    s_month = (q - 1) * 3 + 1
    e_month = q * 3
    last_day = calendar.monthrange(year_val, e_month)[1]
    return f"{year_val:04d}-{s_month:02d}-01", f"{year_val:04d}-{e_month:02d}-{last_day:02d}"


def _parse_quarter_spec(
    raw_spec: Optional[str], fallback_year: int
) -> Optional[Tuple[int, int, str, str]]:
    """Parse quarter token (e.g. '2026Q1', '2026-Q2', 'Q3', '4분기', '1') into (year, q, start, end)."""
    if not raw_spec:
        return None
    token = raw_spec.strip().upper()
    if not token:
        return None

    m_yq = re.fullmatch(r"(\d{4})\s*[-_/\s년]*\s*(?:Q([1-4])|([1-4])\s*(?:Q|분기))", token)
    if m_yq:
        y_i = int(m_yq.group(1))
        q_i = int(m_yq.group(2) or m_yq.group(3))
        s_dt, e_dt = _quarter_date_bounds(y_i, q_i)
        return y_i, q_i, s_dt, e_dt

    m_q = re.fullmatch(r"(?:Q([1-4])|([1-4])\s*(?:Q|분기)?)", token)
    if m_q:
        q_i = int(m_q.group(1) or m_q.group(2))
        s_dt, e_dt = _quarter_date_bounds(fallback_year, q_i)
        return fallback_year, q_i, s_dt, e_dt

    return None


def _detect_exact_quarter(start_ymd: str, end_ymd: str) -> Optional[str]:
    """Return 'YYYYQn' if start_ymd..end_ymd exactly spans one calendar quarter, else None."""
    if len(start_ymd) < 10 or len(end_ymd) < 10:
        return None
    if not (start_ymd[:4].isdigit() and end_ymd[:4].isdigit()):
        return None
    s_y, e_y = int(start_ymd[:4]), int(end_ymd[:4])
    if s_y != e_y:
        return None
    for q_i in (1, 2, 3, 4):
        qs, qe = _quarter_date_bounds(s_y, q_i)
        if start_ymd == qs and end_ymd == qe:
            return f"{s_y:04d}Q{q_i}"
    return None


def build_dashboard_summary(
    cursor: sqlite3.Cursor,
    year_month: Optional[str] = None,
    year: Optional[int] = None,
    card_last4: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    account_code: Optional[str] = None,
    quarter: Optional[str] = None,
) -> Dict[str, Any]:
    """Build aggregated dashboard metrics, per-card breakdown, pending action items, and vehicle limit."""
    now = datetime.now()
    target_card = (card_last4 or "ALL").strip()
    target_account = (account_code or "ALL").strip()

    cursor.execute(
        """
        SELECT MIN(SUBSTR(transacted_at, 1, 10)), MAX(SUBSTR(transacted_at, 1, 10))
        FROM card_transactions
        WHERE LENGTH(transacted_at) >= 10
          AND reconcile_status != 'CANCELED'
        """
    )
    bound_row = cursor.fetchone()
    today_str = now.strftime("%Y-%m-%d")
    min_tx_date = (bound_row[0] if bound_row and bound_row[0] else None) or f"{now.year}-01-01"
    bound_max = bound_row[1] if bound_row and bound_row[1] else None
    max_tx_date = max(str(bound_max), today_str) if bound_max else today_str

    cursor.execute(
        """
        SELECT SUBSTR(transacted_at, 1, 4) || SUBSTR(transacted_at, 6, 2) AS ym,
               COUNT(*) AS cnt
        FROM card_transactions
        WHERE LENGTH(transacted_at) >= 7
          AND reconcile_status != 'CANCELED'
        GROUP BY ym
        ORDER BY ym DESC
        """
    )
    ym_rows = cursor.fetchall()
    monthly_counts: Dict[str, int] = {str(r[0]): int(r[1]) for r in ym_rows if r[0]}
    available_months = [str(r[0]) for r in ym_rows if r[0]]
    current_ym = now.strftime("%Y%m")
    if current_ym not in available_months:
        available_months.insert(0, current_ym)

    monthly_periods: List[Dict[str, Any]] = []
    for ym_val in available_months:
        if len(ym_val) >= 6 and ym_val[:4].isdigit() and ym_val[4:6].isdigit():
            y_i = int(ym_val[:4])
            m_i = int(ym_val[4:6])
            if 1 <= m_i <= 12:
                last_d = calendar.monthrange(y_i, m_i)[1]
                m_start = f"{y_i:04d}-{m_i:02d}-01"
                m_end = f"{y_i:04d}-{m_i:02d}-{last_d:02d}"
                cnt = monthly_counts.get(ym_val, 0)
                monthly_periods.append(
                    {
                        "ym": ym_val,
                        "year": y_i,
                        "month": m_i,
                        "label": f"{y_i}년 {m_i:02d}월 ({cnt}건)",
                        "short_label": f"{str(y_i)[2:]}.{m_i:02d}월",
                        "start_date": m_start,
                        "end_date": m_end,
                        "tx_count": cnt,
                    }
                )

    norm_start = _normalize_date_str(start_date)
    norm_end = _normalize_date_str(end_date)
    parsed_quarter = _parse_quarter_spec(quarter, year or now.year)
    if parsed_quarter is None and year_month and (
        "Q" in year_month.upper() or "분기" in year_month
    ):
        parsed_quarter = _parse_quarter_spec(year_month, year or now.year)

    active_quarter: Optional[str] = None

    if norm_start is not None or norm_end is not None:
        resolved_start = norm_start or min_tx_date
        resolved_end = norm_end or max_tx_date
        if resolved_start > resolved_end:
            resolved_start, resolved_end = resolved_end, resolved_start
        end_yr = int(resolved_end[:4]) if resolved_end[:4].isdigit() else now.year
        target_year = year or end_yr
        default_ym = (
            resolved_end[:4] + resolved_end[5:7]
            if len(resolved_end) >= 7
            else now.strftime("%Y%m")
        )
        clean_ym = (year_month or "").strip().upper()
        target_ym = (
            clean_ym
            if (clean_ym == "ALL" or (len(clean_ym) == 6 and clean_ym.isdigit()))
            else default_ym
        )
        active_quarter = _detect_exact_quarter(resolved_start, resolved_end)
        cursor.execute(
            """
            SELECT t.*,
                   (
                       SELECT r.archived_file_name
                       FROM receipt_ocr_metadata r
                       WHERE r.tx_id = t.tx_id
                       ORDER BY r.receipt_id DESC
                       LIMIT 1
                   ) AS archived_file_name
            FROM card_transactions t
            WHERE SUBSTR(t.transacted_at, 1, 10) >= ?
              AND SUBSTR(t.transacted_at, 1, 10) <= ?
              AND t.reconcile_status != 'CANCELED'
            ORDER BY t.transacted_at DESC, t.tx_id DESC
            """,
            (resolved_start, resolved_end),
        )
    elif parsed_quarter is not None:
        q_year, q_num, resolved_start, resolved_end = parsed_quarter
        target_year = year or q_year
        target_ym = f"{q_year:04d}{q_num * 3:02d}"
        active_quarter = f"{q_year:04d}Q{q_num}"
        cursor.execute(
            """
            SELECT t.*,
                   (
                       SELECT r.archived_file_name
                       FROM receipt_ocr_metadata r
                       WHERE r.tx_id = t.tx_id
                       ORDER BY r.receipt_id DESC
                       LIMIT 1
                   ) AS archived_file_name
            FROM card_transactions t
            WHERE SUBSTR(t.transacted_at, 1, 10) >= ?
              AND SUBSTR(t.transacted_at, 1, 10) <= ?
              AND t.reconcile_status != 'CANCELED'
            ORDER BY t.transacted_at DESC, t.tx_id DESC
            """,
            (resolved_start, resolved_end),
        )
    else:
        if year_month and year_month.strip():
            target_ym = year_month.strip().upper()
        elif monthly_counts.get(current_ym, 0) > 0 or not ym_rows:
            target_ym = current_ym
        else:
            target_ym = str(ym_rows[0][0]).strip().upper()
        if target_ym == "ALL":
            target_year = year or now.year
            resolved_start = min_tx_date
            resolved_end = max_tx_date
            ym_prefix = "%"
        else:
            y_int = int(target_ym[:4]) if target_ym[:4].isdigit() else now.year
            m_int = (
                int(target_ym[4:6])
                if len(target_ym) >= 6 and target_ym[4:6].isdigit()
                else now.month
            )
            target_year = year or y_int
            last_day = calendar.monthrange(y_int, m_int)[1]
            resolved_start = f"{y_int:04d}-{m_int:02d}-01"
            resolved_end = f"{y_int:04d}-{m_int:02d}-{last_day:02d}"
            ym_prefix = f"{y_int:04d}-{m_int:02d}-%"

        cursor.execute(
            """
            SELECT t.*,
                   (
                       SELECT r.archived_file_name
                       FROM receipt_ocr_metadata r
                       WHERE r.tx_id = t.tx_id
                       ORDER BY r.receipt_id DESC
                       LIMIT 1
                   ) AS archived_file_name
            FROM card_transactions t
            WHERE t.transacted_at LIKE ?
              AND t.reconcile_status != 'CANCELED'
            ORDER BY t.transacted_at DESC, t.tx_id DESC
            """,
            (ym_prefix,),
        )
    all_period_rows = [dict(r) for r in cursor.fetchall()]

    quarterly_counts: Dict[str, int] = {}
    for ym_val, cnt in monthly_counts.items():
        if len(ym_val) >= 6 and ym_val[:4].isdigit() and ym_val[4:6].isdigit():
            y_i = int(ym_val[:4])
            m_i = int(ym_val[4:6])
            if 1 <= m_i <= 12:
                q_i = (m_i - 1) // 3 + 1
                yq_key = f"{y_i:04d}Q{q_i}"
                quarterly_counts[yq_key] = quarterly_counts.get(yq_key, 0) + cnt

    quarter_keys_set = set(quarterly_counts.keys())
    for base_y in {now.year, target_year}:
        for q_i in (1, 2, 3, 4):
            quarter_keys_set.add(f"{base_y:04d}Q{q_i}")
    if active_quarter:
        quarter_keys_set.add(active_quarter)

    available_quarters = sorted(quarter_keys_set, reverse=True)
    quarterly_periods: List[Dict[str, Any]] = []
    for yq_val in available_quarters:
        y_i = int(yq_val[:4])
        q_i = int(yq_val[5:6])
        q_start, q_end = _quarter_date_bounds(y_i, q_i)
        s_m = (q_i - 1) * 3 + 1
        e_m = q_i * 3
        cnt = quarterly_counts.get(yq_val, 0)
        quarterly_periods.append(
            {
                "yq": yq_val,
                "year": y_i,
                "quarter": q_i,
                "label": f"{y_i}년 {q_i}분기 ({s_m:02d}~{e_m:02d}월, {cnt}건)",
                "short_label": f"{str(y_i)[2:]}.{q_i}분기",
                "start_date": q_start,
                "end_date": q_end,
                "tx_count": cnt,
            }
        )

    card_stats: Dict[str, Dict[str, Any]] = {}
    for r in all_period_rows:
        c_code = str(r.get("card_last4") or "0000")
        c_label = format_card_label(c_code)
        r["card_label"] = c_label
        r["card_folder"] = sanitize_card_folder_name(c_code)

        entry = card_stats.setdefault(
            c_code,
            {
                "card_last4": c_code,
                "card_label": c_label,
                "card_folder": r["card_folder"],
                "tx_count": 0,
                "total_expenditure": 0,
                "deductible_vat": 0,
                "non_deductible_total": 0,
                "receipt_count": 0,
            },
        )
        amt = int(r["total_amount"])
        vat = int(r["vat_amount"])
        entry["tx_count"] += 1
        entry["total_expenditure"] += amt
        if r["vat_deduction_type"] == "DEDUCTIBLE":
            entry["deductible_vat"] += vat
        elif r["vat_deduction_type"] == "NON_DEDUCTIBLE":
            entry["non_deductible_total"] += amt
        if r.get("archived_file_name"):
            entry["receipt_count"] += 1

    card_breakdown = sorted(
        card_stats.values(),
        key=lambda x: (str(x["card_label"]), str(x["card_last4"])),
    )

    if target_card and target_card != "ALL":
        card_rows = [
            r for r in all_period_rows if str(r.get("card_last4") or "0000") == target_card
        ]
    else:
        card_rows = all_period_rows

    acc_stats: Dict[str, Dict[str, Any]] = {}
    account_transactions: Dict[str, List[Dict[str, Any]]] = {}
    card_total_expenditure = 0

    for r in card_rows:
        amt = int(r["total_amount"])
        sup = int(r["supply_value"])
        vat = int(r["vat_amount"])
        a_code = str(r.get("account_code") or "999")
        a_name = str(r.get("account_name") or ACCOUNT_CODE_CATALOG.get(a_code, "미분류"))

        a_entry = acc_stats.setdefault(
            a_code,
            {
                "account_code": a_code,
                "account_name": a_name,
                "tx_count": 0,
                "total_expenditure": 0,
                "supply_value": 0,
                "deductible_vat": 0,
                "non_deductible_total": 0,
                "ratio_pct": 0.0,
            },
        )
        a_entry["tx_count"] += 1
        a_entry["total_expenditure"] += amt
        a_entry["supply_value"] += sup
        card_total_expenditure += amt
        if r["vat_deduction_type"] == "DEDUCTIBLE":
            a_entry["deductible_vat"] += vat
        elif r["vat_deduction_type"] == "NON_DEDUCTIBLE":
            a_entry["non_deductible_total"] += amt
        account_transactions.setdefault(a_code, []).append(r)

    for a_entry in acc_stats.values():
        if card_total_expenditure > 0:
            a_entry["ratio_pct"] = round(
                a_entry["total_expenditure"] * 100.0 / card_total_expenditure, 1
            )

    account_breakdown = sorted(
        acc_stats.values(),
        key=lambda x: (x["total_expenditure"], x["tx_count"]),
        reverse=True,
    )

    if target_account and target_account != "ALL":
        rows = [r for r in card_rows if str(r.get("account_code") or "999") == target_account]
    else:
        rows = card_rows

    total_expenditure = 0
    deductible_vat = 0
    non_deductible_vat = 0
    non_deductible_total = 0
    excluded_personal_count = 0
    excluded_personal_total = 0
    negative_cancel_count = 0
    negative_cancel_total = 0
    pending_items: List[Dict[str, Any]] = []

    for r in rows:
        amt = int(r["total_amount"])
        vat = int(r["vat_amount"])
        total_expenditure += amt
        if amt < 0:
            negative_cancel_count += 1
            negative_cancel_total += amt
        if str(r.get("account_code") or "") == "900" or str(r.get("non_deduct_reason") or "") == "PERSONAL_USE":
            excluded_personal_count += 1
            excluded_personal_total += amt
        if r["vat_deduction_type"] == "DEDUCTIBLE":
            deductible_vat += vat
        elif r["vat_deduction_type"] == "NON_DEDUCTIBLE":
            non_deductible_vat += vat
            non_deductible_total += amt

        memo = (r.get("counterparty_info") or "").strip()
        if r["account_code"] == "999" or (r["account_code"] != "900" and not memo):
            pending_items.append(r)

    pending_negative_count = sum(1 for r in pending_items if int(r["total_amount"]) < 0)
    recognized_expense_total = total_expenditure - excluded_personal_total
    vehicle_summary = get_vehicle_expense_summary(cursor, year=target_year)
    company_prof = settings.active_company_profile

    return {
        "app_env": settings.app_env,
        "runtime_role": settings.runtime_role,
        "cloud_mode": settings.cloud_mode,
        "company_id": company_prof["company_id"],
        "company_name": company_prof["company_name"],
        "entity_type": company_prof["entity_type"],
        "entity_label": company_prof["entity_label"],
        "taxpayer_label": company_prof["taxpayer_label"],
        "db_path": str(settings.db_path),
        "nas_backup_dir": str(settings.nas_backup_dir),
        "year_month": target_ym,
        "quarter": active_quarter,
        "start_date": resolved_start,
        "end_date": resolved_end,
        "min_tx_date": min_tx_date,
        "max_tx_date": max_tx_date,
        "card_last4": target_card,
        "account_code": target_account,
        "available_months": available_months,
        "monthly_periods": monthly_periods,
        "available_quarters": available_quarters,
        "quarterly_periods": quarterly_periods,
        "card_breakdown": card_breakdown,
        "account_breakdown": account_breakdown,
        "account_transactions": account_transactions,
        "year": target_year,
        "total_tx_count": len(rows),
        "total_expenditure": total_expenditure,
        "recognized_expense_total": recognized_expense_total,
        "excluded_personal_count": excluded_personal_count,
        "excluded_personal_total": excluded_personal_total,
        "deductible_vat": deductible_vat,
        "non_deductible_vat": non_deductible_vat,
        "non_deductible_total": non_deductible_total,
        "negative_cancel_count": negative_cancel_count,
        "negative_cancel_total": negative_cancel_total,
        "pending_negative_count": pending_negative_count,
        "pending_action_count": len(pending_items),
        "pending_transactions": pending_items,
        "transactions": rows,
        "vehicle_limit": vehicle_summary,
        "corp_card_policy": load_corp_card_policy(),
    }


def seed_demo_transactions(
    cursor: sqlite3.Cursor,
    year_month: Optional[str] = None,
    archive_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Insert realistic 1-person corp test transactions and sample receipt files for sandbox testing."""
    now = datetime.now()
    ym = year_month or now.strftime("%Y%m")
    y_str, m_str = ym[:4], ym[4:6]

    demo_rows = [
        (
            "9876",
            "DEMO1001",
            f"{y_str}-{m_str}-05 10:30:00",
            "쿠팡(주)",
            "1208800767",
            45000,
            40909,
            4091,
            "830",
            "소모품비",
            "DEDUCTIBLE",
            None,
            0,
            "모니터암 외 1건",
            "OCR_MATCHED",
        ),
        (
            "1234",
            "DEMO1002",
            f"{y_str}-{m_str}-08 14:20:00",
            "네이버페이",
            "2208162517",
            330000,
            300000,
            30000,
            "212",
            "비품",
            "DEDUCTIBLE",
            None,
            0,
            "LG 27인치 4K 모니터",
            "OCR_MATCHED",
        ),
        (
            "1234",
            "DEMO1003",
            f"{y_str}-{m_str}-12 12:15:00",
            "스타벅스역삼점",
            "2018121515",
            12000,
            10909,
            1091,
            "811",
            "복리후생비",
            "DEDUCTIBLE",
            None,
            0,
            "대표자 단독 식사",
            "HOMETAX_VERIFIED",
        ),
        (
            "1234",
            "DEMO1004",
            f"{y_str}-{m_str}-15 19:10:00",
            "한우명가역삼점",
            "2118754321",
            165000,
            150000,
            15000,
            "813",
            "기업업무추진비",
            "NON_DEDUCTIBLE",
            "ENTERTAINMENT",
            0,
            "A사 김철수 대표 프로젝트 킥오프 미팅",
            "HOMETAX_VERIFIED",
        ),
        (
            "9876",
            "DEMO1005",
            f"{y_str}-{m_str}-18 09:00:00",
            "SK에너지주유소",
            "1168118745",
            110000,
            100000,
            10000,
            "822",
            "차량유지비",
            "NON_DEDUCTIBLE",
            "PASSENGER_CAR",
            1,
            "업무용승용차 주유 60L",
            "HOMETAX_VERIFIED",
        ),
        (
            "5678",
            "DEMO1006",
            f"{y_str}-{m_str}-22 16:40:00",
            "알수없는문구점",
            "2148539210",
            15000,
            13636,
            1364,
            "999",
            "미분류",
            "PENDING_CHECK",
            None,
            0,
            None,
            "SMS_ONLY",
        ),
    ]

    inserted_ids: List[int] = []
    for row in demo_rows:
        cursor.execute(
            "SELECT tx_id FROM card_transactions WHERE approval_no = ?",
            (row[1],),
        )
        if cursor.fetchone():
            continue
        if row[4]:
            cursor.execute(
                """
                INSERT OR IGNORE INTO merchants (
                    biz_reg_no, merchant_name, tax_type_code, biz_status, nts_verified_at
                ) VALUES (?, ?, 'GENERAL', 'ACTIVE', CURRENT_TIMESTAMP)
                """,
                (row[4], row[3]),
            )
        cursor.execute(
            """
            INSERT INTO card_transactions (
                card_last4, approval_no, transacted_at, raw_merchant_name,
                biz_reg_no, total_amount, supply_value, vat_amount,
                account_code, account_name, vat_deduction_type,
                non_deduct_reason, is_vehicle_expense, counterparty_info, reconcile_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row,
        )
        tx_id = int(cursor.lastrowid)
        inserted_ids.append(tx_id)

        # Attach sample receipt for DEMO1001
        if row[1] == "DEMO1001":
            sample_bytes = f"DEMO-RECEIPT-COUPANG-{ym}".encode("utf-8")
            file_hash = compute_sha256_hex(sample_bytes)
            cursor.execute(
                "SELECT receipt_id FROM receipt_ocr_metadata WHERE file_hash_sha256 = ?",
                (file_hash,),
            )
            if not cursor.fetchone():
                arch_name = f"{y_str}{m_str}05_쿠팡_소모품비_모니터암외1건_45000.jpg"
                orig_path, _ = save_receipt_files(
                    sample_bytes,
                    original_file_name="demo_coupang.jpg",
                    archived_file_name=arch_name,
                    archive_dir=archive_dir,
                )
                cursor.execute(
                    """
                    INSERT INTO receipt_ocr_metadata (
                        tx_id, source_channel, original_file_path, archived_file_name,
                        file_hash_sha256, ocr_biz_reg_no, ocr_total_amount,
                        line_items_json, raw_ocr_response, ocr_confidence
                    ) VALUES (?, 'WEB_UPLOAD', ?, ?, ?, '1208800767', 45000, '[]', '{}', 0.99)
                    """,
                    (tx_id, orig_path, arch_name, file_hash),
                )

    return {
        "status": "seeded",
        "year_month": ym,
        "inserted_count": len(inserted_ids),
        "inserted_tx_ids": inserted_ids,
    }


def reset_test_ledger(
    cursor: sqlite3.Cursor,
    archive_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Clear all transaction, receipt, and merchant rows in the test ledger."""
    cursor.execute("SELECT COUNT(*) FROM card_transactions")
    deleted_tx_count = int(cursor.fetchone()[0])

    cursor.execute("DELETE FROM receipt_ocr_metadata")
    cursor.execute("DELETE FROM card_transactions")
    cursor.execute("DELETE FROM merchants")
    cursor.execute("DELETE FROM tax_classification_rules WHERE priority = 5")
    try:
        cursor.execute(
            "DELETE FROM sqlite_sequence WHERE name IN ('card_transactions', 'receipt_ocr_metadata')"
        )
    except sqlite3.OperationalError:
        pass

    target_archive = archive_dir or settings.archive_dir
    for sub in ("original", "normalized", "exports", "by_card"):
        sub_path = target_archive / sub
        if sub_path.exists():
            shutil.rmtree(sub_path, ignore_errors=True)
            if sub != "by_card":
                sub_path.mkdir(parents=True, exist_ok=True)

    return {
        "status": "reset",
        "deleted_transactions": deleted_tx_count,
        "archive_dir_cleaned": str(target_archive),
    }


def render_dashboard_html(
    cursor: sqlite3.Cursor,
    year_month: Optional[str] = None,
    year: Optional[int] = None,
    card_last4: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    account_code: Optional[str] = None,
    quarter: Optional[str] = None,
    page_base_path: Optional[str] = None,
    download_token: str = "",
) -> str:
    """Render server-side HTML5 management dashboard for SoloLedger."""
    summary = build_dashboard_summary(
        cursor,
        year_month=year_month,
        year=year,
        card_last4=card_last4,
        start_date=start_date,
        end_date=end_date,
        account_code=account_code,
        quarter=quarter,
    )
    company_prof = settings.active_company_profile
    active_cid = str(company_prof["company_id"])
    is_personal = active_cid == "personal"
    resolved_base_path = (
        page_base_path
        if page_base_path
        else ("/dashboard/personal" if is_personal else "/dashboard")
    )
    veh = summary["vehicle_limit"]
    gauge_pct = min(100.0, float(veh["usage_ratio_pct"]))
    s_date = html.escape(str(summary["start_date"]))
    e_date = html.escape(str(summary["end_date"]))
    min_d = html.escape(str(summary["min_tx_date"]))
    max_d = html.escape(str(summary["max_tx_date"]))
    active_acc_code = str(summary.get("account_code") or "ALL")
    active_q_code = str(summary.get("quarter") or "")
    active_q_meta_html = ""
    if len(active_q_code) >= 6 and active_q_code[:4].isdigit() and "Q" in active_q_code:
        active_q_meta_html = (
            f" &nbsp;|&nbsp; 선택 분기: "
            f"<strong>{html.escape(active_q_code[:4])}년 {html.escape(active_q_code[5:])}분기</strong>"
        )

    card_options_html = []
    c_all_sel = "selected" if summary["card_last4"] == "ALL" else ""
    card_options_html.append(f"<option value='ALL' {c_all_sel}>전체 카드 (ALL)</option>")
    for cb in summary.get("card_breakdown", []):
        c_val = html.escape(str(cb["card_last4"]))
        c_lbl = html.escape(f"{cb['card_label']} ({cb['tx_count']}건)")
        sel = "selected" if summary["card_last4"] == cb["card_last4"] else ""
        card_options_html.append(f"<option value='{c_val}' {sel}>{c_lbl}</option>")
    card_select_html = "".join(card_options_html)

    account_options_html = []
    a_all_sel = "selected" if active_acc_code == "ALL" else ""
    account_options_html.append(f"<option value='ALL' {a_all_sel}>전체 계정 (ALL)</option>")
    for ab in summary.get("account_breakdown", []):
        a_val = html.escape(str(ab["account_code"]))
        a_opt_lbl = html.escape(
            f"{ab['account_code']} {ab['account_name']} ({ab['tx_count']}건)"
        )
        sel = "selected" if active_acc_code == str(ab["account_code"]) else ""
        account_options_html.append(f"<option value='{a_val}' {sel}>{a_opt_lbl}</option>")
    account_select_html = "".join(account_options_html)

    quarter_options_html = ["<option value=''>-- 분기 선택 --</option>"]
    for qp in summary.get("quarterly_periods", []):
        q_val = f"{qp['start_date']}|{qp['end_date']}"
        q_lbl = html.escape(str(qp["label"]))
        is_q_active = (
            summary["start_date"] == qp["start_date"]
            and summary["end_date"] == qp["end_date"]
        )
        q_sel = "selected" if is_q_active else ""
        quarter_options_html.append(f"<option value='{q_val}' {q_sel}>{q_lbl}</option>")
    quarter_select_html = "".join(quarter_options_html)

    month_options_html = ["<option value=''>-- 월 선택 --</option>"]
    for mp in summary.get("monthly_periods", []):
        m_val = f"{mp['start_date']}|{mp['end_date']}"
        m_lbl = html.escape(str(mp["label"]))
        is_active = (
            summary["start_date"] == mp["start_date"]
            and summary["end_date"] == mp["end_date"]
        )
        m_sel = "selected" if is_active else ""
        month_options_html.append(f"<option value='{m_val}' {m_sel}>{m_lbl}</option>")
    month_select_html = "".join(month_options_html)

    card_breakdown_rows = []
    for cb in summary.get("card_breakdown", []):
        c_val = html.escape(str(cb["card_last4"]))
        c_lbl = html.escape(str(cb["card_label"]))
        c_folder = html.escape(str(cb["card_folder"]))
        card_breakdown_rows.append(
            f"<tr>"
            f"<td><span class='badge card'>{c_lbl}</span></td>"
            f"<td class='num'><strong>{cb['tx_count']}건</strong></td>"
            f"<td class='num'>{cb['total_expenditure']:,}원</td>"
            f"<td class='num'>{cb['deductible_vat']:,}원</td>"
            f"<td class='num'>{cb['non_deductible_total']:,}원</td>"
            f"<td class='num'>{cb['receipt_count']}건</td>"
            f"<td><code>by_card/{c_folder}/</code></td>"
            f"<td><button class='secondary' onclick=\"filterByCard('{c_val}')\">이 카드만 보기</button></td>"
            f"</tr>"
        )
    card_breakdown_tbody = (
        "\n".join(card_breakdown_rows)
        if card_breakdown_rows
        else "<tr><td colspan='8' class='empty'>집계된 카드 내역이 없습니다.</td></tr>"
    )

    acc_breakdown_rows = []
    acc_tx_map = summary.get("account_transactions", {})
    for ab in summary.get("account_breakdown", []):
        a_code_raw = str(ab["account_code"])
        a_code_esc = html.escape(a_code_raw)
        a_lbl = html.escape(f"{ab['account_code']} {ab['account_name']}")
        is_acc_open = active_acc_code == a_code_raw
        row_cls = "acc-summary-row active" if is_acc_open else "acc-summary-row"
        arrow_txt = "▼" if is_acc_open else "▶"
        badge_txt = "목록 닫기" if is_acc_open else "분류 목록 보기"
        detail_disp = "table-row" if is_acc_open else "none"

        acc_tx_items = acc_tx_map.get(a_code_raw, [])
        acc_detail_rows_html = []
        for atx in acc_tx_items:
            atx_id = atx["tx_id"]
            ac_lbl = html.escape(
                str(atx.get("card_label") or format_card_label(atx["card_last4"]))
            )
            a_merch = html.escape(str(atx["raw_merchant_name"]))
            a_amt_int = int(atx["total_amount"])
            a_cancel_badge = (
                " <span class='badge cancel'>취소차감</span>" if a_amt_int < 0 else ""
            )
            a_amt = (
                f"<span class='amt-negative'>{a_amt_int:,}원</span>"
                if a_amt_int < 0
                else f"<strong>{a_amt_int:,}원</strong>"
            )
            a_sup = f"{int(atx['supply_value']):,}원"
            a_vat = f"{int(atx['vat_amount']):,}원"
            a_ded = html.escape(str(atx["vat_deduction_type"]))
            a_memo = html.escape(str(atx.get("counterparty_info") or ""))
            a_raw_arch = str(atx.get("archived_file_name") or "")
            a_has_stmt = a_raw_arch.startswith("거래명세서_")
            a_arch_str = html.escape(a_raw_arch or "-")
            a_dt = html.escape(str(atx["transacted_at"]))
            a_stmt_badge = (
                "<span style='background:#dcfce7; color:#166534; padding:2px 6px; "
                "border-radius:4px; font-weight:700; font-size:11px;'>📄명세서 완료</span>"
                if a_has_stmt
                else "[📄명세서]"
            )
            a_dt_link = (
                f"<a href='javascript:void(0)' class='tx-date-link' "
                f"onclick='openReceiptModal({atx_id})' "
                f"title='클릭하여 영수증/매출전표 팝업 보기'>{a_dt} 🧾</a>"
                f" <a href='javascript:void(0)' class='tx-date-link' "
                f"style='color:#0f766e; font-size:12px; text-decoration:none;' "
                f"onclick='openStatementModal({atx_id})' "
                f"title='클릭하여 거래명세서 보기/발급'>{a_stmt_badge}</a>"
            )
            a_opts = []
            cur_ac = str(atx["account_code"])
            for ck, cv in ACCOUNT_CODE_CATALOG.items():
                sel_attr = "selected" if ck == cur_ac else ""
                a_opts.append(f"<option value='{ck}' {sel_attr}>{ck} {html.escape(cv)}</option>")
            a_select = (
                f"<select id='acc-list-code-{atx_id}' style='font-size:12px; padding:3px 6px;'>"
                f"{''.join(a_opts)}</select>"
            )
            acc_detail_rows_html.append(
                f"<tr>"
                f"<td>#{atx_id}</td>"
                f"<td>{a_dt_link}</td>"
                f"<td><span class='badge card'>{ac_lbl}</span></td>"
                f"<td><strong>{a_merch}</strong>{a_cancel_badge}</td>"
                f"<td class='num'>{a_amt}</td>"
                f"<td class='num'>{a_sup}</td>"
                f"<td class='num'>{a_vat}</td>"
                f"<td>{a_ded}</td>"
                f"<td><input type='text' id='acc-list-memo-{atx_id}' value='{a_memo}' "
                f"placeholder='품목 또는 참석자 소명' style='width:100%; min-width:140px; "
                f"box-sizing:border-box; font-size:12px;' /></td>"
                f"<td style='white-space:nowrap;'>{a_select}"
                f"<button style='padding:4px 8px; font-size:12px;' "
                f"onclick='saveAccountListTx({atx_id})'>저장</button>"
                f"<button class='danger' style='padding:4px 7px; font-size:11px;' "
                f"title='테스트/오류 전표 삭제' onclick='deleteSingleTx({atx_id})'>🗑️</button></td>"
                f"<td style='font-size:11px; color:#475569;'>{a_arch_str}</td>"
                f"</tr>"
            )
        acc_detail_tbody_str = (
            "\n".join(acc_detail_rows_html)
            if acc_detail_rows_html
            else "<tr><td colspan='11' class='empty'>분류된 전표 내역이 없습니다.</td></tr>"
        )

        acc_breakdown_rows.append(
            f"<tr id='acc-row-{a_code_esc}' class='{row_cls}' "
            f"onclick=\"toggleAccountDetail('{a_code_esc}')\" "
            f"title='{a_lbl} 분류 전표 목록({ab['tx_count']}건) 보기/닫기'>"
            f"<td>"
            f"<a href='javascript:void(0)' class='acc-subject-link' "
            f"onclick=\"event.stopPropagation(); toggleAccountDetail('{a_code_esc}')\">"
            f"<span id='acc-arrow-{a_code_esc}' class='acc-arrow'>{arrow_txt}</span>"
            f"<strong>{a_lbl}</strong>"
            f"<span id='acc-badge-{a_code_esc}' class='acc-view-badge no-print'>"
            f"{badge_txt}</span>"
            f"</a>"
            f"</td>"
            f"<td class='num'><strong>{ab['tx_count']}건</strong></td>"
            f"<td class='num'><strong>{ab['total_expenditure']:,}원</strong></td>"
            f"<td class='num'>{ab['supply_value']:,}원</td>"
            f"<td class='num'>{ab['deductible_vat']:,}원</td>"
            f"<td class='num'>{ab['non_deductible_total']:,}원</td>"
            f"<td class='num'>{ab['ratio_pct']}%</td>"
            f"</tr>"
            f"<tr id='acc-detail-{a_code_esc}' class='acc-detail-row' "
            f"style='display:{detail_disp};'>"
            f"<td colspan='7' style='padding:0; background:#f8fafc; "
            f"border-bottom:2px solid #cbd5e1;'>"
            f"<div class='acc-detail-panel'>"
            f"<div class='acc-detail-header'>"
            f"<div>📂 <strong>[{a_lbl}] 분류 전표 목록</strong> "
            f"<span style='color:#475569; font-size:12px; margin-left:6px;'>"
            f"총 <strong>{ab['tx_count']}건</strong> · "
            f"지출합계 <strong>{ab['total_expenditure']:,}원</strong> · "
            f"공급가액 {ab['supply_value']:,}원 · "
            f"공제부가세 {ab['deductible_vat']:,}원</span></div>"
            f"<div class='no-print' style='display:flex; gap:6px; align-items:center;'>"
            f"<button class='secondary' style='padding:4px 10px; font-size:12px;' "
            f"onclick=\"filterByAccount('{a_code_esc}')\">🔎 이 계정만 단독 조회</button>"
            f"<button class='secondary' style='padding:4px 10px; font-size:12px;' "
            f"onclick=\"toggleAccountDetail('{a_code_esc}')\">✕ 목록 접기</button>"
            f"</div>"
            f"</div>"
            f"<div class='acc-detail-table-wrap'>"
            f"<table class='acc-detail-table'>"
            f"<thead><tr>"
            f"<th class='nowrap'>전표번호</th><th>거래일시 (영수증/명세서)</th>"
            f"<th class='nowrap'>카드구분</th><th>가맹점명</th>"
            f"<th class='num nowrap'>합계금액</th><th class='num nowrap'>공급가액</th>"
            f"<th class='num nowrap'>부가세</th><th class='nowrap'>공제구분</th>"
            f"<th>적요 / 품목 소명</th><th class='nowrap'>계정 재분류 · 저장</th>"
            f"<th>증빙파일명</th>"
            f"</tr></thead>"
            f"<tbody>{acc_detail_tbody_str}</tbody>"
            f"</table>"
            f"</div>"
            f"</div>"
            f"</td>"
            f"</tr>"
        )
    acc_breakdown_tbody = (
        "\n".join(acc_breakdown_rows)
        if acc_breakdown_rows
        else "<tr><td colspan='7' class='empty'>집계된 계정과목 내역이 없습니다.</td></tr>"
    )

    bulk_acc_opts = []
    for b_code, b_name in ACCOUNT_CODE_CATALOG.items():
        if b_code == "999":
            continue
        b_sel = "selected" if b_code == "900" else ""
        bulk_acc_opts.append(f"<option value='{b_code}' {b_sel}>{b_code} {html.escape(b_name)}</option>")
    bulk_acc_select_html = "".join(bulk_acc_opts)

    pending_rows_html = []
    for item in summary["pending_transactions"][:200]:
        tx_id = item["tx_id"]
        c_lbl = html.escape(str(item.get("card_label") or format_card_label(item["card_last4"])))
        merchant = html.escape(str(item["raw_merchant_name"]))
        amt_int = int(item["total_amount"])
        p_cancel_badge = (
            " <span class='badge cancel'>취소차감</span>" if amt_int < 0 else ""
        )
        amt_str = (
            f"<span class='amt-negative'>{amt_int:,}원</span>"
            if amt_int < 0
            else f"{amt_int:,}원"
        )
        cur_code = str(item["account_code"])
        memo_val = html.escape(str(item.get("counterparty_info") or ""))
        acc_opts = []
        for code_k, code_v in ACCOUNT_CODE_CATALOG.items():
            sel = "selected" if code_k == cur_code else ""
            acc_opts.append(f"<option value='{code_k}' {sel}>{code_k} {html.escape(code_v)}</option>")
        acc_select = f"<select id='acc-{tx_id}'>{''.join(acc_opts)}</select>"
        t_dt = html.escape(str(item["transacted_at"]))
        dt_link = (
            f"<a href='javascript:void(0)' class='tx-date-link' "
            f"onclick='openReceiptModal({tx_id})' title='클릭하여 영수증/매출전표 팝업 보기'>{t_dt} 🧾</a>"
        )
        pending_rows_html.append(
            f"<tr data-tx-id='{tx_id}' data-total-amount='{amt_int}'>"
            f"<td class='no-print' style='text-align:center; width:30px;'>"
            f"<input type='checkbox' class='pending-row-chk' value='{tx_id}' "
            f"data-amount='{amt_int}' onchange='updatePendingBulkBar()' /></td>"
            f"<td class='tx-pin-cell' title='클릭 시 이 전표 행을 상단 기준행으로 고정/해제'>#{tx_id}</td>"
            f"<td>{dt_link}</td>"
            f"<td><span class='badge card'>{c_lbl}</span></td>"
            f"<td><strong>{merchant}</strong>{p_cancel_badge}</td>"
            f"<td class='num'>{amt_str}</td>"
            f"<td>{acc_select}</td>"
            f"<td><input type='text' id='memo-{tx_id}' value='{memo_val}' "
            f"placeholder='품목 또는 참석자 입력' /></td>"
            f"<td style='white-space:nowrap;'>"
            f"<button onclick='saveTxMemo({tx_id})'>저장</button>"
            f"<button class='secondary' style='background:#475569;' "
            f"title='사적사용·가사경비로 경비 제외(900)' "
            f"onclick='excludeTxPersonal({tx_id})'>🚫 경비제외</button>"
            f"<button class='secondary' onclick='openStatementModal({tx_id})'>📄 거래명세서</button>"
            f"<button class='secondary' onclick='triggerRowStatementUpload({tx_id})'>📎 명세서 첨부</button>"
            f"</td>"
            f"</tr>"
        )
    pending_tbody = (
        "\n".join(pending_rows_html)
        if pending_rows_html
        else "<tr><td colspan='9' class='empty'>미분류 또는 소명 누락 전표가 없습니다.</td></tr>"
    )

    tx_rows_html = []
    stmt_tx_count = 0
    for tx in summary["transactions"]:
        tx_id = tx["tx_id"]
        c_lbl = html.escape(str(tx.get("card_label") or format_card_label(tx["card_last4"])))
        merchant = html.escape(str(tx["raw_merchant_name"]))
        tx_amt_int = int(tx["total_amount"])
        tx_cancel_badge = (
            " <span class='badge cancel'>취소차감</span>" if tx_amt_int < 0 else ""
        )
        amt_str = (
            f"<span class='amt-negative'>{tx_amt_int:,}원</span>"
            if tx_amt_int < 0
            else f"{tx_amt_int:,}원"
        )
        vat_str = f"{int(tx['vat_amount']):,}원"
        tx_acc_code = html.escape(str(tx["account_code"]))
        acc_str = html.escape(f"{tx['account_code']} {tx['account_name']}")
        ded_str = html.escape(str(tx["vat_deduction_type"]))
        memo_str = html.escape(str(tx.get("counterparty_info") or "-"))
        raw_arch = str(tx.get("archived_file_name") or "")
        has_stmt = raw_arch.startswith("거래명세서_")
        if has_stmt:
            stmt_tx_count += 1
        arch_str = html.escape(raw_arch or "-")
        t_dt = html.escape(str(tx["transacted_at"]))
        stmt_badge = (
            "<span style='background:#dcfce7; color:#166534; padding:2px 6px; "
            "border-radius:4px; font-weight:700; font-size:11px;'>📄명세서 완료</span>"
            if has_stmt
            else "[📄명세서]"
        )
        dt_link = (
            f"<a href='javascript:void(0)' class='tx-date-link' "
            f"onclick='openReceiptModal({tx_id})' title='클릭하여 영수증/매출전표 팝업 보기'>{t_dt} 🧾</a>"
            f" <a href='javascript:void(0)' class='tx-date-link' "
            f"style='color:#0f766e; font-size:12px; text-decoration:none;' "
            f"onclick='openStatementModal({tx_id})' title='클릭하여 거래명세서 보기/발급'>{stmt_badge}</a>"
        )
        acc_cell_link = (
            f"<a href='javascript:void(0)' class='tx-date-link' "
            f"style='color:#0f172a; text-decoration:none; border-bottom:1px dashed #64748b;' "
            f"onclick=\"focusAccountSummary('{tx_acc_code}')\" "
            f"title='클릭하여 {acc_str} 분류 목록 보기'>{acc_str}</a>"
        )
        has_stmt_flag = "1" if has_stmt else "0"
        tx_rows_html.append(
            f"<tr data-tx-id='{tx_id}' data-has-stmt='{has_stmt_flag}' data-account-code='{tx_acc_code}' "
            f"data-total-amount='{int(tx['total_amount'])}'>"
            f"<td class='tx-pin-cell' title='클릭 시 이 전표 행을 상단 기준행으로 고정/해제'>#{tx_id}</td>"
            f"<td>{dt_link}</td>"
            f"<td><span class='badge card'>{c_lbl}</span></td>"
            f"<td>{merchant}{tx_cancel_badge}</td>"
            f"<td class='num'>{amt_str}</td>"
            f"<td class='num'>{vat_str}</td>"
            f"<td>{acc_cell_link}</td>"
            f"<td>{ded_str}</td>"
            f"<td>{memo_str}</td>"
            f"<td>{arch_str}</td>"
            f"</tr>"
        )
    tx_tbody = (
        "\n".join(tx_rows_html)
        if tx_rows_html
        else "<tr><td colspan='10' class='empty'>해당 조건의 거래 내역이 없습니다.</td></tr>"
    )

    corp_policy = summary.get("corp_card_policy") or load_corp_card_policy()
    corp_only_active = bool(corp_policy.get("corp_only_mode", False))
    reg_cards = corp_policy.get("registered_corp_cards", [])
    app_env_lower = str(summary.get("app_env") or "").strip().lower()
    env_badge_html = (
        '<span class="badge env" style="background:#fef3c7; color:#92400e;">TEST MODE</span>'
        if app_env_lower == "test"
        else ""
    )
    comp_icon = "🏪" if is_personal else "🏢"
    comp_name_esc = html.escape(str(company_prof["company_name"]))
    comp_entity_esc = html.escape(str(company_prof["entity_label"]))
    comp_taxpayer_esc = html.escape(str(company_prof["taxpayer_label"]))
    card_term_esc = html.escape(str(company_prof["card_label"]))
    expense_kpi_esc = html.escape(str(company_prof["expense_kpi_label"]))
    excl_kpi_esc = html.escape(str(company_prof["excluded_kpi_title"]))
    excl_kpi_sub_esc = html.escape(str(company_prof["excluded_kpi_sub"]))
    company_badge_html = (
        f'<span id="active-company-badge" class="badge env" '
        f'style="background:{company_prof["badge_bg"]}; color:{company_prof["badge_fg"]};">'
        f"{comp_icon} {comp_entity_esc}: {comp_name_esc}</span>"
    )
    runtime_role_badge_html = (
        '<span id="runtime-role-badge" class="badge env no-print" '
        'style="background:#dcfce7; color:#166534;">'
        "☁️ 클라우드 본프로그램 (Main 운영)</span>"
        if settings.cloud_mode
        else '<span id="runtime-role-badge" class="badge env no-print" '
        'style="background:#fae8ff; color:#6b21a8;" '
        'title="본프로그램은 클라우드에서 운영되며, PC 버전은 디버깅 및 클라우드→PC 단방향 동기화 전용입니다">'
        "🛠️ PC 디버깅 전용 모드</span>"
    )
    corp_tab_cls = "company-tab-btn" if is_personal else "company-tab-btn active"
    pers_tab_cls = "company-tab-btn active" if is_personal else "company-tab-btn"
    card_reg_btn_text = (
        "💳 사업용카드 등록·설정 (이스케이프디)" if is_personal else "💳 법인카드 등록·설정"
    )
    if corp_only_active:
        reg_names = ", ".join(
            str(c.get("label") or c.get("card_last4")) for c in reg_cards
        )
        cnt_suffix = f" ({len(reg_cards)}장)" if reg_cards else " (미등록)"
        tip_attr = html.escape(
            f"등록 {company_prof['card_label']}: {reg_names}"
            if reg_names
            else f"클릭하여 {company_prof['card_label']} 번호 등록·설정"
        )
        corp_mode_badge_html = (
            f'<span class="badge env" style="background:#dbeafe; color:#1e40af; cursor:pointer;" '
            f'title="{tip_attr}" onclick="openCorpCardModal()">'
            f"{comp_icon} {card_term_esc} 전용 모드{html.escape(cnt_suffix)}</span>"
        )
    else:
        corp_mode_badge_html = ""

    db_path_obj = Path(summary["db_path"]).resolve()
    db_full_esc = html.escape(str(db_path_obj))
    db_short_esc = html.escape(f"{db_path_obj.parent.name}/{db_path_obj.name}")

    raw_ym = str(summary.get("year_month") or "").strip()
    default_audit_ym = (
        raw_ym
        if len(raw_ym) == 6 and raw_ym.isdigit()
        else str(summary.get("end_date") or "")[:7].replace("-", "")
    )
    if len(default_audit_ym) != 6 or not default_audit_ym.isdigit():
        default_audit_ym = datetime.now().strftime("%Y%m")

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>SoloLedger v{__version__} — [{comp_entity_esc}: {comp_name_esc}] 경비·세무증빙 대시보드</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
           margin: 0; padding: 24px; background: #f8fafc; color: #0f172a; }}
    .company-switcher-bar {{
      display: flex; justify-content: space-between; align-items: center;
      flex-wrap: wrap; gap: 10px; padding: 10px 14px; border-radius: 10px;
      background: {company_prof["banner_bg"]};
      border: 1.5px solid {company_prof["banner_border"]};
    }}
    .company-tabs {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    .company-tab-btn {{
      display: inline-flex; align-items: center; gap: 6px; padding: 7px 14px;
      border-radius: 8px; font-size: 13px; font-weight: 700; text-decoration: none;
      background: #ffffff; color: #334155; border: 1px solid #cbd5e1;
      transition: all 0.15s ease;
    }}
    .company-tab-btn:hover {{ background: #f1f5f9; color: #0f172a; }}
    .company-tab-btn.active {{
      background: {company_prof["accent_color"]}; color: #ffffff;
      border-color: {company_prof["accent_color"]};
      box-shadow: 0 2px 6px rgba(15, 23, 42, 0.14);
    }}
    .company-newtab-link {{
      font-size: 11px; color: #475569; text-decoration: none; padding: 3px 6px;
      border-radius: 5px; background: rgba(255,255,255,0.75); border: 1px solid #cbd5e1;
    }}
    .company-newtab-link:hover {{ background: #ffffff; color: #0f172a; }}
    header {{ display: flex; flex-direction: column; gap: 14px;
              margin-bottom: 24px; border-bottom: 2px solid #e2e8f0; padding-bottom: 16px; }}
    .header-top {{ display: flex; justify-content: space-between; align-items: flex-start;
                   flex-wrap: wrap; gap: 12px; }}
    .header-title-wrap h1 {{ margin: 0 0 6px 0; font-size: 22px; display: flex;
                             align-items: center; flex-wrap: wrap; gap: 6px; }}
    .header-meta {{ font-size: 13px; color: #475569; }}
    .action-toolbar {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
    .action-toolbar button {{
      margin-left: 0; padding: 6px 11px; font-size: 12.5px; font-weight: 600;
    }}
    .filter-panel {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px;
                     padding: 10px 14px; display: flex; flex-direction: column; gap: 8px; }}
    .filter-row {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }}
    .filter-group {{ display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }}
    .filter-group button {{ margin-left: 0; padding: 5px 10px; font-size: 12.5px; }}
    .filter-label {{ font-size: 13px; font-weight: 700; color: #334155; white-space: nowrap; }}
    .filter-divider {{ width: 1px; height: 20px; background: #cbd5e1; }}
    .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
              gap: 16px; margin-bottom: 24px; }}
    .card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; }}
    .card h3 {{ margin: 0 0 8px 0; font-size: 13px; color: #64748b; }}
    .card .val {{ font-size: 22px; font-weight: 700; color: #0f172a; }}
    .section {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px;
                padding: 18px; margin-bottom: 24px;
                --sticky-bar-h: 44px; --sticky-thead-h: 40px; }}
    .gauge-track {{ width: 100%; height: 16px; background: #e2e8f0; border-radius: 8px;
                    overflow: hidden; margin: 10px 0; }}
    .gauge-bar {{ height: 100%; background: #2563eb; width: {gauge_pct}%; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ border-bottom: 1px solid #e2e8f0; padding: 9px 8px; text-align: left; }}
    th {{ background: #f1f5f9; font-weight: 600; }}
    th.num, td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
    th.nowrap {{ white-space: nowrap; }}
    td.empty {{ text-align: center; color: #64748b; padding: 18px; }}
    .section-sticky-bar {{
      display: flex; justify-content: space-between; align-items: center;
      flex-wrap: wrap; gap: 8px; background: #ffffff;
      padding: 10px 0; margin: -8px 0 0 0;
    }}
    .section-sticky-bar h2 {{ margin: 0; font-size: 18px; }}
    body:not(.unfreeze-headers) .section-sticky-bar {{
      position: sticky; top: 0; z-index: 30;
      box-shadow: 0 -4px 0 #ffffff;
    }}
    body:not(.unfreeze-headers) .section.is-stuck > .section-sticky-bar {{
      box-shadow: 0 -4px 0 #ffffff, inset 0 -1px 0 #e2e8f0;
    }}
    body:not(.unfreeze-headers) .sticky-ledger-table > thead > tr > th {{
      position: sticky; top: var(--sticky-bar-h, 44px); z-index: 25;
      background: #f1f5f9; color: #0f172a; border-bottom: none;
      word-break: keep-all;
      box-shadow: 0 -1px 0 #e2e8f0, inset 0 -2px 0 #cbd5e1;
      transition: background-color 0.12s ease, color 0.12s ease, box-shadow 0.12s ease;
    }}
    body:not(.unfreeze-headers) .section.is-stuck > .sticky-ledger-table > thead > tr > th {{
      background: #e2e8f0;
      box-shadow: 0 -1px 0 #cbd5e1, inset 0 -2px 0 #2563eb, 0 4px 10px -2px rgba(15, 23, 42, 0.12);
    }}
    .sticky-ledger-table > thead > tr > th.col-hover-active,
    .acc-detail-table > thead > tr > th.col-hover-active {{
      background: #dbeafe !important; color: #1d4ed8 !important;
      box-shadow: 0 -1px 0 #bfdbfe, inset 0 -3px 0 #1d4ed8 !important;
    }}
    .sticky-ledger-table > tbody > tr {{
      scroll-margin-top: calc(var(--sticky-bar-h, 44px) + var(--sticky-thead-h, 40px) + 12px);
    }}
    .sticky-ledger-table > tbody > tr:not(.acc-detail-row):not(.acc-summary-row):hover > td,
    .acc-detail-table > tbody > tr:hover > td {{
      background: #f8fafc;
    }}
    td.tx-pin-cell {{
      cursor: pointer; white-space: nowrap; font-weight: 600; color: #334155;
      user-select: none;
    }}
    td.tx-pin-cell:hover {{ color: #1d4ed8; background: #eff6ff !important; }}
    td.tx-pin-cell::after {{
      content: ' 📌'; font-size: 10px; opacity: 0; transition: opacity 0.12s ease;
    }}
    td.tx-pin-cell:hover::after,
    tr.pinned-ledger-row > td.tx-pin-cell::after {{ opacity: 1; }}
    body:not(.unfreeze-headers) .sticky-ledger-table > tbody > tr.pinned-ledger-row > td {{
      position: sticky;
      top: var(--pinned-row-top, calc(var(--sticky-bar-h, 44px) + var(--sticky-thead-h, 40px)));
      z-index: 20;
      background: #fefce8 !important;
      border-bottom: none;
      box-shadow: 0 -1px 0 #fde047, inset 0 -2px 0 #eab308, 0 3px 8px -2px rgba(15, 23, 42, 0.10);
    }}
    body.unfreeze-headers .sticky-ledger-table > tbody > tr.pinned-ledger-row > td {{
      background: #fefce8 !important;
      box-shadow: inset 0 -2px 0 #eab308;
    }}
    .freeze-toggle-btn {{
      background: #eff6ff; color: #1d4ed8; border: 1px solid #93c5fd;
      font-weight: 700; font-size: 12px; padding: 5px 10px;
    }}
    .freeze-toggle-btn:hover {{ background: #dbeafe; }}
    .freeze-toggle-btn.off {{
      background: #f1f5f9; color: #475569; border-color: #cbd5e1;
    }}
    .scroll-top-btn {{
      background: #f8fafc; color: #334155; border: 1px solid #cbd5e1;
      font-weight: 700; font-size: 12px; padding: 5px 9px;
    }}
    .scroll-top-btn:hover {{ background: #e2e8f0; color: #0f172a; }}
    .badge.warn {{ background: #fef3c7; color: #92400e; padding: 2px 8px; border-radius: 4px; }}
    .badge.cancel {{ background: #fee2e2; color: #b91c1c; padding: 2px 7px; border-radius: 4px;
                     font-weight: 700; font-size: 11px; margin-left: 5px; white-space: nowrap; }}
    .amt-negative {{ color: #dc2626; font-weight: 700; }}
    .badge.card {{ background: #dbeafe; color: #1e40af; padding: 3px 8px; border-radius: 4px;
                   font-weight: 600; font-size: 12px; }}
    .badge.env {{ background: #dcfce7; color: #166534; padding: 3px 10px; border-radius: 6px;
                  font-size: 12px; font-weight: 700; margin-left: 8px; }}
    button {{ background: #2563eb; color: #fff; border: none; border-radius: 6px;
              padding: 6px 12px; cursor: pointer; margin-left: 4px; }}
    button.secondary {{ background: #475569; }}
    button.danger {{ background: #dc2626; }}
    input[type="text"], input[type="date"], select {{
      padding: 5px 8px; border: 1px solid #cbd5e1; border-radius: 4px;
    }}
    a.tx-date-link {{ color: #1d4ed8; font-weight: 600; text-decoration: underline;
                      text-underline-offset: 3px; cursor: pointer; }}
    a.tx-date-link:hover {{ color: #1e3a8a; background: #eff6ff; border-radius: 4px; }}
    tr.acc-summary-row {{ cursor: pointer; transition: background 0.15s ease; }}
    tr.acc-summary-row:hover {{ background: #eff6ff; }}
    tr.acc-summary-row.active {{ background: #dbeafe; }}
    a.acc-subject-link {{ display: inline-flex; align-items: center; gap: 6px;
                          color: #0f172a; text-decoration: none; font-weight: 700; }}
    a.acc-subject-link:hover strong {{ color: #1d4ed8; text-decoration: underline; }}
    .acc-arrow {{ display: inline-block; width: 14px; font-size: 11px; color: #2563eb; }}
    .acc-view-badge {{ background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe;
                       padding: 1px 7px; border-radius: 999px; font-size: 11px;
                       font-weight: 600; margin-left: 4px; }}
    tr.acc-summary-row.active .acc-view-badge {{ background: #1d4ed8; color: #ffffff;
                                                 border-color: #1d4ed8; }}
    .acc-detail-panel {{ padding: 12px 14px; background: #f8fafc;
                         border-left: 4px solid #2563eb; }}
    .acc-detail-header {{ display: flex; justify-content: space-between; align-items: center;
                          flex-wrap: wrap; gap: 8px; margin-bottom: 8px; font-size: 13px; }}
    .acc-detail-table-wrap {{ max-height: 440px; overflow-y: auto; background: #ffffff;
                              border: 1px solid #cbd5e1; border-radius: 8px; }}
    .acc-detail-table > thead > tr > th {{
      position: sticky; top: 0; background: #eff6ff;
      color: #1e3a8a; z-index: 3; font-size: 12px; border-bottom: none;
      word-break: keep-all;
      box-shadow: 0 -2px 0 #eff6ff, inset 0 -2px 0 #93c5fd;
    }}
    .acc-detail-table td {{ font-size: 12px; padding: 7px 8px; }}
    #email-matched-list thead th {{
      position: sticky; top: 0; z-index: 2; background: #f0fdf4;
      box-shadow: 0 -1px 0 #ffffff, inset 0 -2px 0 #86efac;
    }}
    #toss-scroll-results thead th {{
      position: sticky; top: 0; z-index: 2; background: #e0f2fe;
      box-shadow: 0 -1px 0 #ffffff, inset 0 -2px 0 #7dd3fc;
    }}
    .modal-backdrop {{ display: none; position: fixed; inset: 0; background: rgba(15, 23, 42, 0.58);
                       z-index: 9999; align-items: center; justify-content: center; padding: 16px; }}
    .modal-backdrop.open {{ display: flex; }}
    .receipt-modal, .modal-card {{
      background: #ffffff; width: 100%; max-width: 480px; max-height: 90vh;
      overflow-y: auto; border-radius: 12px; box-shadow: 0 20px 40px rgba(0,0,0,0.28);
      border: 1px solid #cbd5e1; padding: 22px; box-sizing: border-box;
    }}
    .modal-header {{ display: flex; justify-content: space-between; align-items: center;
                     gap: 10px; margin-bottom: 12px; font-size: 16px; }}
    .slip-box {{ background: #fffef7; border: 1px dashed #94a3b8; border-radius: 8px;
                 padding: 16px; font-size: 13px; line-height: 1.65; margin-bottom: 14px; }}
    .slip-title {{ text-align: center; font-size: 16px; font-weight: 800; margin-bottom: 10px;
                   border-bottom: 2px double #64748b; padding-bottom: 8px; }}
    .slip-row {{ display: flex; justify-content: space-between; align-items: flex-start;
                 gap: 12px; margin: 4px 0; }}
    .slip-row > span:first-child {{ white-space: nowrap; flex-shrink: 0; color: #334155; }}
    .slip-row code {{ word-break: break-all; text-align: right; }}
    .slip-divider {{ border-top: 1px dashed #94a3b8; margin: 8px 0; }}
    .slip-total {{ font-size: 17px; font-weight: 800; color: #1d4ed8; }}
    .receipt-img-wrap {{ text-align: center; margin-top: 10px; background: #f8fafc;
                         border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px; }}
    .receipt-img-wrap img {{ max-width: 100%; max-height: 360px; border-radius: 6px; }}
    @keyframes sl-spin {{
      from {{ transform: rotate(0deg); }}
      to {{ transform: rotate(360deg); }}
    }}
    body.upload-busy {{ overflow: hidden !important; cursor: wait !important; }}
    body.upload-modal-lock {{ overflow: hidden !important; }}
    body.upload-modal-lock > *:not(#upload-status-modal-backdrop) {{
      pointer-events: none !important;
      user-select: none !important;
    }}
    .upload-status-backdrop {{
      display: none; position: fixed; inset: 0; background: rgba(15, 23, 42, 0.68);
      backdrop-filter: blur(2px); z-index: 20000; align-items: center;
      justify-content: center; padding: 16px; pointer-events: auto;
    }}
    .upload-status-backdrop.open {{ display: flex; }}
    .upload-status-backdrop.busy {{ cursor: wait; user-select: none; }}
    .upload-spinner {{
      width: 38px; height: 38px; border-radius: 50%;
      border: 4px solid #dbeafe; border-top-color: #2563eb;
      animation: sl-spin 0.85s linear infinite; flex-shrink: 0;
    }}
    .upload-progress-track {{
      width: 100%; height: 10px; background: #e2e8f0;
      border-radius: 999px; overflow: hidden; margin: 10px 0 6px 0;
    }}
    .upload-progress-bar {{
      height: 100%; width: 0%; background: linear-gradient(90deg, #2563eb, #0ea5e9);
      border-radius: 999px; transition: width 0.2s ease;
    }}
    .upload-file-log {{
      max-height: 190px; overflow-y: auto; background: #f8fafc;
      border: 1px solid #cbd5e1; border-radius: 8px; padding: 10px 12px;
      font-size: 12px; line-height: 1.65; color: #1e293b; margin-top: 10px;
    }}
    .ctrlf-bar {{
      position: fixed; top: 14px; right: 20px; z-index: 10050; display: none;
      align-items: center; gap: 6px; flex-wrap: wrap; background: #ffffff;
      border: 2px solid #2563eb; border-radius: 10px; padding: 7px 10px;
      box-shadow: 0 12px 30px rgba(15, 23, 42, 0.24); max-width: calc(100vw - 32px);
    }}
    .ctrlf-bar.open {{ display: flex; }}
    .ctrlf-input {{
      width: 240px; padding: 6px 9px !important; font-size: 13px;
      border: 1px solid #94a3b8 !important; border-radius: 6px !important; outline: none;
    }}
    .ctrlf-input:focus {{
      border-color: #2563eb !important; box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.18);
    }}
    .ctrlf-count {{
      font-size: 12px; font-weight: 700; color: #334155; min-width: 52px;
      text-align: center; font-variant-numeric: tabular-nums;
      padding: 3px 7px; background: #f1f5f9; border-radius: 5px;
    }}
    .ctrlf-count.zero {{ background: #fee2e2; color: #b91c1c; }}
    .ctrlf-nav-btn {{
      background: #eff6ff; color: #1e40af; border: 1px solid #bfdbfe;
      padding: 4px 8px; font-size: 12px; font-weight: 700; margin-left: 0;
    }}
    .ctrlf-nav-btn:hover {{ background: #dbeafe; }}
    .ctrlf-filter-toggle {{
      display: inline-flex; align-items: center; gap: 4px; font-size: 12px;
      font-weight: 700; color: #0f172a; cursor: pointer; user-select: none;
      padding: 3px 7px; border-radius: 5px; background: #f8fafc; border: 1px solid #cbd5e1;
    }}
    .ctrlf-filter-pill {{
      font-size: 11px; font-weight: 700; color: #0f766e; background: #ccfbf1;
      padding: 3px 8px; border-radius: 999px; white-space: nowrap;
    }}
    .ctrlf-close-btn {{
      background: transparent; color: #475569; padding: 4px 7px;
      font-size: 13px; font-weight: 800; margin-left: 0;
    }}
    .ctrlf-close-btn:hover {{ background: #f1f5f9; color: #0f172a; }}
    mark.sl-find-hit {{
      background: #fef08a; color: #0f172a; padding: 0 1px;
      border-radius: 2px; box-shadow: 0 0 0 1px #facc15;
    }}
    mark.sl-find-hit.sl-find-active {{
      background: #fb923c; color: #ffffff; font-weight: 700;
      box-shadow: 0 0 0 2px #ea580c;
    }}
    input.sl-find-input-hit {{ background: #fef9c3 !important; border-color: #eab308 !important; }}
    input.sl-find-input-hit.sl-find-active {{
      background: #ffedd5 !important; border-color: #ea580c !important;
      box-shadow: 0 0 0 2px rgba(234, 88, 12, 0.35) !important;
    }}
    @media print {{
      body.modal-open {{ background: #ffffff !important; padding: 0 !important; margin: 0 !important; }}
      body.modal-open > header,
      body.modal-open > section {{ display: none !important; }}
      body.modal-open #receipt-modal-backdrop {{
        position: static !important;
        display: block !important;
        background: transparent !important;
        padding: 0 !important;
      }}
      body.modal-open .receipt-modal {{
        max-width: 560px !important;
        max-height: none !important;
        overflow: visible !important;
        box-shadow: none !important;
        border: none !important;
        margin: 0 auto !important;
        padding: 8px !important;
        break-inside: avoid;
      }}
      .no-print {{ display: none !important; }}
      .section-sticky-bar,
      .sticky-ledger-table > thead > tr > th,
      .sticky-ledger-table > tbody > tr.pinned-ledger-row > td {{
        position: static !important;
        box-shadow: none !important;
      }}
      mark.sl-find-hit {{
        background: transparent !important; color: inherit !important; box-shadow: none !important;
      }}
    }}
  </style>
</head>
<body>
  <div id="ctrlf-search-bar" class="ctrlf-bar no-print" role="search" aria-label="화면 및 전표 검색">
    <span style="font-size:14px;">🔎</span>
    <input type="text" id="ctrlf-search-input" class="ctrlf-input"
           placeholder="가맹점·품목·금액·전표번호 검색 (Ctrl+F)"
           autocomplete="off" spellcheck="false"
           oninput="onCtrlFInput()" onkeydown="onCtrlFInputKeydown(event)" />
    <span id="ctrlf-match-count" class="ctrlf-count">0 / 0</span>
    <button type="button" class="ctrlf-nav-btn" onclick="stepCtrlFMatch(-1)"
            title="이전 일치 항목 (Shift+Enter / Shift+F3)">▲</button>
    <button type="button" class="ctrlf-nav-btn" onclick="stepCtrlFMatch(1)"
            title="다음 일치 항목 (Enter / F3)">▼</button>
    <span id="ctrlf-filter-summary" class="ctrlf-filter-pill" style="display:none;"></span>
    <label class="ctrlf-filter-toggle"
           title="체크 시 원장 테이블에서 검색어와 일치하는 전표 행만 필터링합니다">
      <input type="checkbox" id="ctrlf-filter-rows-chk" onchange="onCtrlFRowFilterToggle()" />
      전표만 필터
    </label>
    <button type="button" class="ctrlf-close-btn" onclick="closeCtrlFSearch()"
            title="검색창 닫기 (Esc)">✕</button>
  </div>
  <header>
    <div id="company-switcher-bar" class="company-switcher-bar no-print">
      <div class="company-tabs">
        <span style="font-size:12.5px; font-weight:800; color:#1e293b; margin-right:2px;">
          🗂️ 사업자 워크스페이스 전환:
        </span>
        <a href="/dashboard/corporate" id="tab-company-corporate" class="{corp_tab_cls}"
           onclick="return switchCompanyPage(event, '/dashboard/corporate', '법인회사 디자인도하다')">
          🏢 법인회사: <strong>디자인도하다</strong>
        </a>
        <a href="/dashboard/corporate" target="_blank" rel="noopener"
           class="company-newtab-link" title="디자인도하다(법인) 페이지를 새 탭으로 따로 열기">↗ 새탭</a>
        <a href="/dashboard/personal" id="tab-company-personal" class="{pers_tab_cls}"
           onclick="return switchCompanyPage(event, '/dashboard/personal', '개인회사 이스케이프디')">
          🏪 개인회사: <strong>이스케이프디</strong>
        </a>
        <a href="/dashboard/personal" target="_blank" rel="noopener"
           class="company-newtab-link" title="이스케이프디(개인) 페이지를 새 탭으로 따로 열기">↗ 새탭</a>
      </div>
      <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; font-size:12px; color:#334155;">
        <span>현재 관리 페이지: <strong>{comp_name_esc} ({comp_taxpayer_esc})</strong></span>
        {runtime_role_badge_html}
      </div>
    </div>
    <div class="header-top">
      <div class="header-title-wrap">
        <h1>SoloLedger 경비·세무증빙 대시보드 (v{__version__})
          {company_badge_html}
          {env_badge_html}
          {corp_mode_badge_html}
          <span id="cloud-sync-badge" class="badge env no-print"
                style="background:#e0f2fe; color:#0369a1; cursor:pointer;"
                title="클릭하여 클라우드 본프로그램 운영 상태 및 단방향 동기화(Cloud→PC)를 확인합니다"
                onclick="openCloudSyncModal()">☁️ 클라우드 상태 확인 중...</span>
        </h1>
        <div class="header-meta">
          관리 사업자: <strong>{comp_name_esc} ({comp_entity_esc})</strong>
          &nbsp;|&nbsp;
          귀속 연도: <strong>{summary['year']}년</strong>
          &nbsp;|&nbsp;
          조회 구간: <strong>{s_date} ~ {e_date}</strong>{active_q_meta_html}
          &nbsp;|&nbsp;
          원장 DB: <code title="{db_full_esc}">{db_short_esc}</code>
        </div>
      </div>
      <div class="action-toolbar no-print">
        <input type="file" id="receipt-camera-input" accept="image/*" capture="environment"
               style="display:none" onchange="uploadReceiptFile(this)" />
        <input type="file" id="receipt-file-input" accept="image/*,.pdf,.heic,.heif" multiple
               style="display:none" onchange="uploadReceiptFile(this)" />
        <input type="file" id="csv-file-input" accept=".csv,.txt,.xls,.xlsx,.html,.json" multiple
               style="display:none" onchange="uploadCsvFile(this)" />
        <input type="file" id="eml-file-input" accept=".eml,.html,.htm,.txt" multiple
               style="display:none" onchange="uploadEmlFile(this)" />
        <button style="background:#0f766e;"
                onclick="openCorpCardModal()">{card_reg_btn_text}</button>
        <button title="Ctrl·Shift 클릭으로 여러 개의 명세서·홈택스 파일을 한꺼번에 일괄 업로드합니다."
                onclick="document.getElementById('csv-file-input').click()">
          카드사/홈택스 전표 업로드
        </button>
        <button title="모바일 후면 카메라를 즉시 열어 영수증을 바로 촬영해 업로드합니다."
                onclick="document.getElementById('receipt-camera-input').click()">
          📷 영수증 촬영(카메라)
        </button>
        <button title="Ctrl·Shift 클릭으로 여러 개의 영수증 이미지·PDF를 한꺼번에 업로드할 수 있습니다."
                onclick="document.getElementById('receipt-file-input').click()">
          영수증 업로드(OCR)
        </button>
        <button style="background:#0284c7;"
                onclick="openEmailOrderModal()">📧 이메일 주문 · 법인카드 내역 통합 연동</button>
        <button onclick="openCoupangModal()">🛒 쿠팡 주문·영수증 자동매칭</button>
        <button onclick="importPhoneSms()">USB 휴대폰 문자 가져오기</button>
        <button onclick="reapplyRules()">스마트 자동분류 실행</button>
        <button id="btn-open-merchant-agent-modal" style="background:#4f46e5;"
                title="미분류(999) 가맹점을 클러스터링하여 웹 검색·업종 기반으로 추론하고 승인 큐에서 일괄 확정합니다"
                onclick="openMerchantAgentModal()">
          🤖 상호명 AI 분류 · 승인큐
        </button>
        <button id="btn-auto-process-cancellations" style="background:#dc2626;"
                title="음수('- 금액') 취소·부분취소 카드 내역을 원거래와 자동 매칭하여 계정·부가세 상계 처리합니다"
                onclick="autoProcessCanceledTransactions('auto_offset')">
          🔄 취소내역(-금액) 자동처리
        </button>
        <button onclick="generateElectronicSlips()">전자 매출전표 일괄 생성</button>
        <button style="background:#7c3aed;"
                onclick="openGraphAuditModal()">🕸️ 세무감사·지식그래프</button>
        <button id="btn-open-tax-export-modal" style="background:#15803d;"
                onclick="openTaxExportModal('{summary['year_month']}')">
          📦 세무사 제출용 ZIP+CSV 생성 · 다운로드
        </button>
        <button style="background:#0369a1;" onclick="openCloudSyncModal()">
          ☁️ 클라우드 · PC 디버깅 동기화
        </button>
        <button class="secondary" onclick="backupToNas()">NAS(Z:\\) 백업 동기화</button>
        <button class="secondary"
                onclick="window.open(
                  ACTIVE_COMPANY_ID === 'personal' ? '/mobile/personal' : '/mobile/corporate',
                  '_blank'
                )">
          📱 모바일 전용 앱 (iOS·Android)
        </button>
        <button class="secondary" onclick="window.open('/manual', '_blank')">
          사용 매뉴얼(HTML)
        </button>
      </div>
    </div>

    <div class="filter-panel no-print">
      <div class="filter-row">
        <div class="filter-group">
          <span class="filter-label">📆 기간:</span>
          <input type="date" id="start-date" value="{s_date}" />
          <span>~</span>
          <input type="date" id="end-date" value="{e_date}" />
          <button onclick="applyFilters()">조회</button>
        </div>
        <div class="filter-divider"></div>
        <div class="filter-group">
          <span class="filter-label">📊 분기:</span>
          <button class="secondary" style="padding:5px 8px;"
                  onclick="shiftQuarter(-1)" title="이전 분기">◀</button>
          <select id="quarter-filter" onchange="selectQuarterRange(this.value)">
            {quarter_select_html}
          </select>
          <button class="secondary" style="padding:5px 8px;"
                  onclick="shiftQuarter(1)" title="다음 분기">▶</button>
        </div>
        <div class="filter-divider"></div>
        <div class="filter-group">
          <span class="filter-label">📅 월별:</span>
          <button class="secondary" style="padding:5px 8px;"
                  onclick="shiftMonth(-1)" title="이전 달">◀</button>
          <select id="month-filter" onchange="selectMonthRange(this.value)">
            {month_select_html}
          </select>
          <button class="secondary" style="padding:5px 8px;"
                  onclick="shiftMonth(1)" title="다음 달">▶</button>
        </div>
        <div class="filter-divider"></div>
        <div class="filter-group">
          <button class="secondary" onclick="setQuickRange('THIS_MONTH')">이번 달</button>
          <button class="secondary" onclick="setQuickRange('THIS_QUARTER')">이번 분기</button>
          <button class="secondary" onclick="setQuickRange('LAST_QUARTER')">지난 분기</button>
          <button class="secondary" onclick="setQuickRange('THIS_YEAR')">올해</button>
          <button class="secondary" onclick="setQuickRange('ALL')">전체</button>
        </div>
      </div>

      <div class="filter-row"
           style="border-top:1px dashed #e2e8f0; padding-top:8px; justify-content:space-between;">
        <div class="filter-row" style="gap: 8px 12px;">
          <div class="filter-group">
            <span class="filter-label">💳 카드 선택:</span>
            <select id="card-filter" onchange="applyFilters()">
              {card_select_html}
            </select>
          </div>
          <div class="filter-divider"></div>
          <div class="filter-group">
            <span class="filter-label">📂 계정과목:</span>
            <select id="account-filter" onchange="applyFilters()">
              {account_select_html}
            </select>
          </div>
        </div>
        <div class="filter-group">
          <button type="button" style="background:#1e40af; font-weight:700;"
                  onclick="openCtrlFSearch()" title="화면 내 찾기 및 원장 전표 실시간 필터 (단축키: Ctrl+F)">
            🔎 빠른 검색 (Ctrl+F)
          </button>
          <button type="button" id="btn-toggle-freeze-header" class="freeze-toggle-btn"
                  onclick="toggleFreezeHeaders()"
                  title="스크롤 시 항목 헤더 행을 엑셀처럼 화면 상단에 고정/해제합니다">
            📌 상단 행 고정 ON
          </button>
        </div>
      </div>
    </div>
  </header>

  <section class="cards">
    <div class="card">
      <h3>{expense_kpi_esc} ({summary['total_tx_count'] - summary['excluded_personal_count']}건)</h3>
      <div class="val">{summary['recognized_expense_total']:,}원</div>
      <div style="font-size:12px; color:#64748b; margin-top:4px;">
        총 결제액: {summary['total_expenditure']:,}원 ({summary['total_tx_count']}건)
      </div>
    </div>
    <div class="card">
      <h3>공제 가능 부가세 합계</h3>
      <div class="val">{summary['deductible_vat']:,}원</div>
    </div>
    <div class="card">
      <h3>불공제 지출 합계 (부가세 {summary['non_deductible_vat']:,}원)</h3>
      <div class="val">{summary['non_deductible_total']:,}원</div>
    </div>
    <div class="card" style="border-color:#cbd5e1; background:#f8fafc;">
      <h3>{excl_kpi_esc} ({summary['excluded_personal_count']}건)</h3>
      <div class="val" style="color:#475569;">{summary['excluded_personal_total']:,}원</div>
      <div style="font-size:12px; color:#64748b; margin-top:4px;">{excl_kpi_sub_esc}</div>
    </div>
    <div class="card">
      <h3>미분류·소명 필요 건수</h3>
      <div class="val">{summary['pending_action_count']}건</div>
    </div>
  </section>

  <section class="section" id="account-summary-section">
    <div class="section-sticky-bar">
      <h2>
        계정과목별 지출 및 부가세 요약표 ({len(summary.get('account_breakdown', []))}개 계정)
        <span style="font-size:12px; font-weight:500; color:#475569; margin-left:8px;">
          💡 계정과목을 클릭하면 해당 계정의 분류된 전표 목록을 바로 볼 수 있습니다.
        </span>
      </h2>
      <div class="no-print" style="display:flex; gap:6px; align-items:center;">
        <button class="secondary" style="padding:4px 10px; font-size:12px;"
                onclick="toggleAllAccountDetails(true)">▼ 전체 계정 목록 펼치기</button>
        <button class="secondary" style="padding:4px 10px; font-size:12px;"
                onclick="toggleAllAccountDetails(false)">▲ 전체 접기</button>
      </div>
    </div>
    <table class="sticky-ledger-table">
      <thead>
        <tr>
          <th>계정과목 (코드·명칭 · 클릭 시 분류 목록 표시)</th>
          <th class="num nowrap">거래 건수</th>
          <th class="num nowrap">지출 합계</th>
          <th class="num nowrap">공급가액</th>
          <th class="num nowrap">공제 가능 부가세</th>
          <th class="num nowrap">불공제 합계</th>
          <th class="num nowrap">지출 비중</th>
        </tr>
      </thead>
      <tbody>
        {acc_breakdown_tbody}
      </tbody>
    </table>
  </section>

  <section class="section" id="card-summary-section">
    <div class="section-sticky-bar">
      <h2>카드별 지출 및 영수증 분류 현황 ({len(summary.get('card_breakdown', []))}개 카드)</h2>
    </div>
    <table class="sticky-ledger-table">
      <thead>
        <tr>
          <th>카드명 (식별번호)</th>
          <th class="num nowrap">결제 건수</th>
          <th class="num nowrap">지출 합계</th>
          <th class="num nowrap">공제 부가세</th>
          <th class="num nowrap">불공제 합계</th>
          <th class="num nowrap">첨부 영수증</th>
          <th>영수증 보관 폴더</th>
          <th class="nowrap">필터</th>
        </tr>
      </thead>
      <tbody>
        {card_breakdown_tbody}
      </tbody>
    </table>
  </section>

  <section class="section">
    <h2>업무용승용차 연간 1,500만 원 특례 한도 트래커 ({veh['year']}년)</h2>
    <p>누적 사용액: <strong>{veh['total_used']:,}원</strong> / {veh['annual_limit']:,}원
       ({veh['usage_ratio_pct']}%) | 잔여 한도: <strong>{veh['remaining_limit']:,}원</strong>
       | 상태: <strong>{veh['warning_level']}</strong></p>
    <div class="gauge-track"><div class="gauge-bar"></div></div>
    <p><small>{html.escape(veh['advice'])}</small></p>
  </section>

  <section class="section" id="pending-ledger-section">
    <div class="section-sticky-bar">
      <h2>미분류(999) 및 품목·참석자 소명 필요 전표 ({summary['pending_action_count']}건)</h2>
      <div class="no-print" style="display:flex; gap:6px; align-items:center;">
        <button type="button" class="scroll-top-btn" onclick="scrollToDashboardTop()"
                title="상단 조회 기간 및 필터 영역으로 즉시 이동">⬆ 맨 위로</button>
      </div>
    </div>
    <div id="pending-bulk-bar" class="bulk-action-bar no-print"
         style="display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between;
                gap:8px; padding:10px 12px; margin-bottom:10px; background:#eff6ff;
                border:1px solid #bfdbfe; border-radius:8px;">
      <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
        <strong id="pending-bulk-count" style="font-size:13px; color:#1e40af;">선택 0건 · 합계 0원</strong>
        <span style="font-size:12px; color:#475569;">
          (PG·마트·백화점 단건 저장 시 다른 전표는 덮어쓰지 않고 안전 보호됩니다)
        </span>
      </div>
      <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
        <select id="cancel-fallback-policy-select" style="font-size:12px; padding:5px 8px;"
                title="'- 금액' 취소 전표 중 원거래가 미분류(999)이거나 이전 기간인 경우의 처리 기준">
          <option value="auto_offset" selected>취소 상계: 원거래·830 자동상계 (권장)</option>
          <option value="exclude_900">취소 상계: 미매칭건 경비제외(900)</option>
          <option value="matched_only">취소 상계: 원거래 확정건만 매칭</option>
        </select>
        <button type="button" id="btn-pending-auto-cancel"
                style="background:#dc2626; font-size:12px; font-weight:700;"
                title="음수('- 금액') 취소·부분취소 내역을 원거래와 자동 매칭하여 미분류 목록에서 정리합니다"
                onclick="autoProcessCanceledFromPendingBar()">
          🔄 '- 금액' 취소내역 자동처리
        </button>
        <span class="filter-divider"></span>
        <select id="bulk-acc-select" style="font-size:12px; padding:5px 8px;">
          {bulk_acc_select_html}
        </select>
        <input type="text" id="bulk-memo-input" placeholder="일괄 적요 입력 (생략 시 자동 적요)"
               style="width:210px; font-size:12px; padding:5px 8px;" />
        <button type="button" onclick="bulkApplySelectedPending()" style="font-size:12px; font-weight:700;">
          ✅ 선택 일괄 저장
        </button>
        <button type="button" class="secondary" style="background:#334155; font-size:12px; font-weight:700;"
                onclick="bulkExcludeSelectedPending()">
          🚫 선택 일괄 경비제외(900)
        </button>
        <button type="button" class="danger" style="font-size:12px;"
                onclick="bulkDeleteSelectedPending()">
          🗑️ 선택 삭제
        </button>
      </div>
    </div>
    <table class="sticky-ledger-table" id="pending-ledger-table">
      <thead>
        <tr>
          <th class="no-print" style="width:30px; text-align:center;" title="표시된 미분류 전표 전체 선택/해제">
            <input type="checkbox" id="pending-chk-all" onchange="toggleSelectAllPending(this.checked)" />
          </th>
          <th class="nowrap" title="전표번호 클릭 시 해당 행을 상단 기준행으로 고정/해제">전표번호</th>
          <th class="nowrap">거래일시</th>
          <th class="nowrap">카드구분</th>
          <th>가맹점명</th>
          <th class="num nowrap">금액</th>
          <th class="nowrap">현재 계정</th>
          <th>품목 / 참석자 소명</th>
          <th class="nowrap">작업</th>
        </tr>
      </thead>
      <tbody id="pending-ledger-tbody">
        {pending_tbody}
      </tbody>
    </table>
  </section>

  <section class="section" id="main-ledger-section">
    <div class="section-sticky-bar">
      <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
        <h2 style="margin:0;">조회 기간 법인카드 원장 ({s_date} ~ {e_date}, 총 {summary['total_tx_count']}건)</h2>
        <span id="ledger-account-filter-badge" class="badge card no-print"
              style="display:none; background:#dbeafe; color:#1e3a8a; padding:4px 10px;"></span>
        <span id="ledger-search-filter-badge" class="badge card no-print"
              style="display:none; background:#ccfbf1; color:#0f766e; padding:4px 10px;"></span>
      </div>
      <div class="no-print" style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
        <button type="button" id="btn-clear-pinned-rows" class="secondary"
                style="display:none; background:#ca8a04; font-weight:700;"
                onclick="clearAllPinnedLedgerRows()"
                title="고정된 기준 전표 행을 모두 해제합니다">
          📌 기준행 고정 해제
        </button>
        <button id="btn-clear-search-filter" class="secondary" style="display:none;"
                onclick="closeCtrlFSearch()">
          ✕ 검색 필터 해제
        </button>
        <button id="btn-clear-acc-filter" class="secondary" style="display:none;"
                onclick="clearLedgerAccountFilter()">
          📋 전체 계정 전표 다시 보기
        </button>
        <button id="btn-filter-stmt-only" class="secondary"
                onclick="toggleStatementRowsFilter({stmt_tx_count})">
          📄 거래명세서 발급 전표만 보기 ({stmt_tx_count}건)
        </button>
        <button type="button" id="btn-ledger-freeze-header" class="freeze-toggle-btn"
                onclick="toggleFreezeHeaders()"
                title="스크롤 시 상단 항목 행 고정 켜기/끄기 (전표번호 클릭 시 해당 행도 기준행으로 추가 고정 가능)">
          📌 행 고정 ON
        </button>
        <button type="button" class="scroll-top-btn" onclick="scrollToDashboardTop()"
                title="상단 조회 기간 및 필터 영역으로 즉시 이동">
          ⬆ 맨 위로
        </button>
      </div>
    </div>
    <table class="sticky-ledger-table" id="main-ledger-table">
      <thead>
        <tr>
          <th class="nowrap" title="전표번호 클릭 시 해당 행을 상단 기준행으로 추가 고정할 수 있습니다">전표번호</th>
          <th>거래일시 (클릭: 영수증 팝업)</th>
          <th class="nowrap">카드구분</th>
          <th>가맹점명</th>
          <th class="num nowrap">합계금액</th>
          <th class="num nowrap">부가세</th>
          <th class="nowrap">계정과목</th>
          <th class="nowrap">공제구분</th>
          <th>적요/참석자</th>
          <th>증빙파일명</th>
        </tr>
      </thead>
      <tbody id="main-ledger-tbody">
        {tx_tbody}
      </tbody>
    </table>
  </section>

  <div id="receipt-modal-backdrop" class="modal-backdrop" onclick="onBackdropClick(event)">
    <div class="receipt-modal" style="max-width:640px;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
        <h3 id="modal-header-title" style="margin:0;">🧾 신용카드 매출전표 / 거래명세서</h3>
        <button class="secondary no-print" onclick="closeReceiptModal()">✕ 닫기</button>
      </div>
      <div class="no-print" style="display:flex; gap:6px; margin-bottom:12px;">
        <button id="tab-btn-slip" onclick="switchModalDocTab('SLIP')">🧾 신용카드 매출전표</button>
        <button id="tab-btn-stmt" class="secondary" onclick="switchModalDocTab('STATEMENT')">
          📄 거래명세서
        </button>
      </div>
      <div id="modal-slip-content" class="slip-box">불러오는 중...</div>
      <div id="modal-image-content" class="receipt-img-wrap"></div>
      <input type="file" id="modal-receipt-input" accept="image/*,.pdf"
             style="display:none" onchange="uploadReceiptForActiveTx(this)" />
      <input type="file" id="row-stmt-file-input"
             accept="image/*,.pdf,.html,.htm,.xls,.csv,.txt,.json"
             style="display:none" onchange="uploadRowStatementFile(this)" />
      <div class="no-print" style="display:flex; justify-content:flex-end; gap:6px; margin-top:14px;">
        <button onclick="document.getElementById('modal-receipt-input').click()">
          📷 영수증 첨부
        </button>
        <button onclick="triggerRowStatementUpload(activeModalTxId)">
          📎 거래명세서 첨부
        </button>
        <button class="secondary" onclick="printReceiptSlip()">🖨️ 인쇄 / PDF 저장</button>
        <button class="secondary" onclick="closeReceiptModal()">닫기</button>
      </div>
    </div>
  </div>

  <div id="coupang-modal-backdrop" class="modal-backdrop no-print" onclick="onCoupangBackdropClick(event)">
    <div class="receipt-modal" style="max-width:600px;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
        <h3 style="margin:0;">🛒 쿠팡 주문내역 · 영수증 자동 크롤링 및 매칭</h3>
        <button class="secondary" onclick="closeCoupangModal()">✕ 닫기</button>
      </div>
      <div class="slip-box" style="margin-bottom:12px; font-size:13px; line-height:1.55; border:2px solid #2563eb;">
        <div style="font-weight:700; color:#1d4ed8; margin-bottom:6px; font-size:14px;">
          🔄 [자동 수집 (방법 B)] 전용 브라우저 세션으로 2025~2026년 주문내역 자동 크롤링
        </div>
        <div style="color:#334155; margin-bottom:10px;">
          아래 버튼만 누르면 서버가 전용 브라우저(<code>archive/browser_profile/coupang</code>)를 열어
          2025~2026년 쿠팡 주문내역을 자동으로 긁어와 매칭한 뒤 창을 닫습니다.<br/>
          <span style="color:#64748b; font-size:12px;">
            * 최초 1회 실행 시에만 로그인 창이 뜨며, <b>[자동 로그인]</b>을 체크해 두면
            다음부터는 무인으로 즉시 수집됩니다.
          </span>
        </div>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <button id="btn-coupang-auto-crawl" onclick="runCoupangAutoCrawl()"
            style="background:#15803d; font-weight:700; padding:8px 16px;">
            🚀 쿠팡 주문내역 자동 크롤링 시작
          </button>
          <button id="btn-coupang-modal-email-scroll" onclick="runCoupangEmailScrollFromModal(this)"
            style="background:#ea580c; font-weight:700; padding:8px 12px;">
            📧 연결된 메일함 쿠팡 주문 스크롤링
          </button>
          <button id="btn-coupang-rematch-backup" class="secondary" onclick="runCoupangBackupRematch(this)">
            ♻️ 기수집 백업파일 재매칭
          </button>
        </div>
        <div id="coupang-crawl-status"
          style="margin-top:8px; font-size:12px; font-weight:600; color:#1e40af;"></div>
      </div>
      <div class="slip-box" style="margin-bottom:12px; font-size:13px; line-height:1.55;">
        <div style="font-weight:700; color:#1e40af; margin-bottom:6px;">
          [수동 보조 1] 현재 열려있는 브라우저 탭에서 스크립트로 수집
        </div>
        <div style="display:flex; gap:8px; flex-wrap:wrap;">
          <button class="secondary"
            onclick="window.open('https://mc.coupang.com/ssr/desktop/order/list', '_blank')">
            🔗 1. 쿠팡 주문목록 열기
          </button>
          <button class="secondary" onclick="copyCoupangExtractorScript()">
            📋 2. 원클릭 수집 스크립트 복사
          </button>
          <button class="secondary" onclick="document.getElementById('csv-file-input').click()">
            📂 다운로드된 coupang_orders.json 업로드
          </button>
        </div>
        <div id="coupang-copy-status" style="margin-top:6px; font-size:12px; color:#15803d;"></div>
      </div>
      <div class="slip-box" style="font-size:13px; line-height:1.55;">
        <div style="font-weight:700; color:#0f172a; margin-bottom:6px;">
          [수동 보조 2] 쿠팡 주문목록 화면 복사(<code>Ctrl+A</code> → <code>Ctrl+C</code>) 바로 붙여넣기
        </div>
        <textarea id="coupang-paste-input" rows="4"
          style="width:100%; box-sizing:border-box; padding:8px;
                 border:1px solid #cbd5e1; border-radius:6px; font-size:12px;"
          placeholder="쿠팡 주문목록에서 Ctrl+A, Ctrl+C로 복사한 텍스트나 JSON을 붙여넣으세요..."
        ></textarea>
        <div style="display:flex; justify-content:flex-end; gap:8px; margin-top:8px;">
          <button onclick="submitCoupangPaste()">⚡ 붙여넣은 주문내역 즉시 매칭 실행</button>
          <button class="secondary" onclick="closeCoupangModal()">닫기</button>
        </div>
      </div>
    </div>
  </div>

  <!-- 이메일 주문·법인카드 사용내역 통합 연동 및 스크롤링 모달 (다중 계정 지원) -->
  <div id="email-modal-backdrop" class="modal-backdrop no-print"
       onclick="onEmailBackdropClick(event)">
    <div class="modal-card" style="max-width:840px;">
      <div class="modal-header">
        <strong>📧 이메일 주문 · 법인카드 사용내역 실시간 연동 및 통합 스크롤링</strong>
        <button class="secondary" onclick="closeEmailOrderModal()">닫기 (ESC)</button>
      </div>

      <div class="slip-box"
           style="margin-bottom:10px; font-size:13px; line-height:1.55;
                  border:2px solid #2563eb; background:#eff6ff;">
        <div style="display:flex; justify-content:space-between; align-items:center;
                    flex-wrap:wrap; gap:8px; margin-bottom:6px;">
          <div style="font-weight:800; color:#1e3a8a; font-size:14px;">
            📬 연결된 이메일 계정 목록 (네이버페이 · 토스 · 쿠팡 · PG · 카드사 승인메일 통합 연동)
          </div>
          <div style="display:flex; gap:6px; flex-wrap:wrap;">
            <button id="btn-email-sync-all" onclick="triggerEmailSyncNow(false, '', this)">
              🚀 연결된 전체 메일함 즉시 통합 스캔
            </button>
            <button id="btn-email-force-sync" class="secondary" onclick="triggerEmailSyncNow(true, '', this)">
              🔄 전체 강제 재매칭
            </button>
          </div>
        </div>
        <div style="font-size:12px; color:#334155; margin-bottom:8px;">
          메일 제목이 <b>카드 결제·승인·주문·영수증·매출전표</b> 관련이면 본문 내용을 확인하여
          <b>법인카드 사용내역(네이버페이·토스페이먼츠·쿠팡·이니시스·KCP·카드사 승인메일 등)</b>만 자동 선별·반영하고
          개인카드 결제건은 제외합니다.
        </div>

        <div id="email-accounts-list"
             style="background:#ffffff; border:1px solid #cbd5e1; border-radius:6px;
                    padding:8px; margin-bottom:10px; max-height:160px; overflow-y:auto;">
          <div style="color:#64748b; font-size:12px;">등록된 이메일 계정을 불러오는 중...</div>
        </div>

        <div style="display:flex; align-items:center; justify-content:space-between;
                    flex-wrap:wrap; gap:8px; background:#dbeafe; padding:8px 10px;
                    border-radius:6px; font-size:12px;">
          <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
            <span>스캔 기간(일):</span>
            <input type="text" id="email-lookback-days" value="365" style="width:54px;" />
            <button type="button" class="secondary" style="padding:2px 6px; font-size:11px;"
                    onclick="setEmailLookbackPreset(60)">60일</button>
            <button type="button" class="secondary" style="padding:2px 6px; font-size:11px;"
                    onclick="setEmailLookbackPreset(180)">180일</button>
            <button type="button" class="secondary" style="padding:2px 6px; font-size:11px; font-weight:700;"
                    onclick="setEmailLookbackPreset(365)">1년(365일)</button>
            <span style="margin-left:4px;">감지 주기(초):</span>
            <input type="text" id="email-poll-interval" value="120" style="width:60px;" />
            <label style="font-weight:700; color:#1e40af; cursor:pointer;">
              <input type="checkbox" id="email-auto-poll" /> 실시간 자동 감지 ON
            </label>
          </div>
          <button class="secondary" onclick="saveGlobalEmailPollSettings()">
            💾 실시간 주기 설정 저장
          </button>
        </div>

        <div id="email-sync-status"
             style="margin-top:8px; font-size:12px; font-weight:700; color:#1e40af;"></div>
      </div>

      <details id="toss-scroll-panel" open class="slip-box"
               style="margin-bottom:10px; font-size:13px; line-height:1.55;
                      border:1.5px solid #0284c7; background:#f0f9ff;">
        <summary style="cursor:pointer; font-weight:800; color:#0369a1; font-size:13px;">
          🟦 법인카드 결제·주문메일 기간지정 정밀 스크롤링 (네이버페이 · 토스페이먼츠 · 쿠팡 · PG · 카드사 통합)
        </summary>
        <div style="margin-top:8px;">
          <div style="display:flex; justify-content:space-between; align-items:center;
                      flex-wrap:wrap; gap:8px; margin-bottom:6px;">
            <div style="font-size:12px; color:#334155;">
              선택 기간(또는 전체 기간)의 카드결제 관련 메일 본문을 확인해 법인카드 내역을 연속 스크롤합니다.
            </div>
            <button id="btn-toss-email-scroll" style="background:#0284c7; font-weight:700;"
                    onclick="triggerTossEmailScroll(this)">
              🔍 법인카드 사용내역 메일 스크롤링 실행
            </button>
          </div>
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; font-size:12px;">
            <span>수집 대상:</span>
            <select id="email-scroll-portal-filter" style="font-size:12px; padding:4px 6px;">
              <option value="ALL">전체 카드결제·간편결제 통합 (네이버페이·토스·쿠팡·PG·카드사)</option>
              <option value="NAVERPAY">네이버페이 (NaverPay) 법인카드 결제</option>
              <option value="TOSS">토스페이먼츠 (Toss Payments) 매출전표</option>
              <option value="COUPANG">쿠팡 (Coupang) 주문·결제</option>
              <option value="CARD_PG">일반 카드사·PG(이니시스·KCP·스마트로 등) 승인메일</option>
            </select>
            <span>시작일:</span>
            <input type="date" id="toss-scroll-start" style="width:132px;" />
            <span>종료일:</span>
            <input type="date" id="toss-scroll-end" style="width:132px;" />
            <span style="color:#64748b; font-size:11px;">(비우면 전체 기간 스크롤)</span>
          </div>
          <div id="toss-scroll-status"
               style="margin-top:8px; font-size:12px; font-weight:700; color:#0369a1;"></div>
          <div id="toss-scroll-results"
               style="display:none; margin-top:8px; background:#ffffff; border:1px solid #bae6fd;
                      border-radius:6px; padding:6px; max-height:220px; overflow-y:auto;"></div>
        </div>
      </details>

      <details id="coupang-scroll-panel" class="slip-box"
               style="margin-bottom:10px; font-size:13px; line-height:1.55;
                      border:1px solid #ea580c; background:#fff7ed;">
        <summary style="cursor:pointer; font-weight:800; color:#c2410c; font-size:13px;">
          🟧 [보조] 쿠팡(Coupang) 주문·결제 메일 단독 정밀 스크롤링 (전체보관함·프로모션함 포함)
        </summary>
        <div style="margin-top:8px;">
          <div style="display:flex; justify-content:space-between; align-items:center;
                      flex-wrap:wrap; gap:8px; margin-bottom:6px;">
            <div style="font-size:12px; color:#334155;">
              받은편지함·전체보관함·프로모션함의 쿠팡 주문확인 및 PG 결제 메일만 페이지 단위로 재탐색하여 매칭합니다.
            </div>
            <button id="btn-coupang-email-scroll" style="background:#ea580c; font-weight:700;"
                    onclick="triggerCoupangEmailScroll(this)">
              🛒 쿠팡 주문메일 스크롤링 실행
            </button>
          </div>
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; font-size:12px;">
            <span>탐색 시작일(선택):</span>
            <input type="date" id="coupang-scroll-start" style="width:136px;" />
            <span>종료일(선택):</span>
            <input type="date" id="coupang-scroll-end" style="width:136px;" />
            <span style="color:#64748b; font-size:11px;">(비워두면 메일함 전체 기간 연속 스크롤)</span>
          </div>
          <div id="coupang-email-scroll-status"
               style="margin-top:8px; font-size:12px; font-weight:700; color:#c2410c;"></div>
        </div>
      </details>

      <div class="slip-box"
           style="margin-bottom:10px; font-size:13px; line-height:1.55;
                  border:1px solid #16a34a; background:#f0fdf4;">
        <div style="display:flex; justify-content:space-between; align-items:center;
                    flex-wrap:wrap; gap:6px; margin-bottom:6px;">
          <div style="font-weight:800; color:#166534; font-size:13.5px;">
            📋 이메일·온라인 주문 연동 결과 확인 (거래명세서 자동 작성:
            <span id="email-matched-count">0</span>건)
          </div>
          <span style="font-size:11px; color:#15803d;">
            각 전표의 <b>[📄 명세서 보기]</b>를 클릭하면 품목·VAT 내역을 바로 확인할 수 있습니다.
          </span>
        </div>
        <div id="email-matched-list"
             style="background:#ffffff; border:1px solid #bbf7d0; border-radius:6px;
                    padding:6px; max-height:220px; overflow-y:auto;">
          <div style="color:#64748b; font-size:12px; padding:6px;">
            연동된 거래명세서 내역을 불러오는 중...
          </div>
        </div>
      </div>

      <div class="slip-box" style="margin-bottom:10px; font-size:13px; line-height:1.55;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
          <div id="email-form-title" style="font-weight:800; color:#0f172a;">
            ➕ 새 이메일 계정 추가 (개수 제한 없음)
          </div>
          <button class="secondary" style="padding:3px 8px; font-size:11px;"
                  onclick="resetEmailAccountForm()">입력 초기화</button>
        </div>
        <input type="hidden" id="email-editing-id" value="" />
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:8px;">
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              계정 별칭 (구분용 이름)
            </label>
            <input type="text" id="email-label"
                   placeholder="예: 대표 네이버메일 / 법인 Gmail" style="width:100%;" />
          </div>
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              메일 서비스 선택
            </label>
            <select id="email-provider" style="width:100%;" onchange="onEmailProviderChange()">
              <option value="NAVER">네이버 메일 (imap.naver.com)</option>
              <option value="GMAIL">Google Gmail (imap.gmail.com)</option>
              <option value="DAUM_KAKAO">다음 / 카카오 메일 (imap.daum.net)</option>
              <option value="WORKSMOBILE">네이버웍스 (imap.worksmobile.com)</option>
              <option value="OUTLOOK">Outlook / M365 (outlook.office365.com)</option>
              <option value="CUSTOM">직접 입력 (사내 웹메일 / 기타 IMAP)</option>
            </select>
          </div>
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              이메일 주소 (로그인 ID)
            </label>
            <input type="text" id="email-address"
                   placeholder="예: mycorp@naver.com" style="width:100%;" />
          </div>
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              IMAP 비밀번호 (2단계 인증 시 앱 비밀번호)
            </label>
            <input type="password" id="email-app-password"
                   placeholder="비밀번호 또는 앱 비밀번호 입력" style="width:100%;" />
          </div>
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              IMAP 호스트
            </label>
            <input type="text" id="email-imap-host" value="imap.naver.com" style="width:100%;" />
          </div>
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              포트(SSL)
            </label>
            <input type="text" id="email-imap-port" value="993" style="width:100%;" />
          </div>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <span style="font-size:11px; color:#475569;">
            💡 네이버(환경설정 → POP3/IMAP → IMAP 사용함) · Gmail(Google 계정 → 보안 → 앱 비밀번호)
          </span>
          <div style="display:flex; gap:6px;">
            <button id="btn-email-save-sync" onclick="saveAndSyncEmailWatcher(true)">
              ➕ 계정 저장 후 즉시 스캔
            </button>
            <button class="secondary" onclick="saveAndSyncEmailWatcher(false)">
              계정만 추가·저장
            </button>
          </div>
        </div>
      </div>

      <div class="slip-box" style="font-size:13px; line-height:1.55;">
        <div style="font-weight:700; color:#0f172a; margin-bottom:6px;">
          [수동 즉시 매칭] 수신된 주문/결제 메일 본문 붙여넣기 또는 <code>.eml</code> 메일 파일 업로드
        </div>
        <textarea id="email-paste-input" rows="3"
          style="width:100%; box-sizing:border-box; padding:8px;
                 border:1px solid #cbd5e1; border-radius:6px; font-size:12px;"
          placeholder="이니시스·쿠팡·네이버페이·KCP·토스 결제완료 메일 본문을 복사해 붙여넣으세요..."
        ></textarea>
        <div style="display:flex; justify-content:space-between; gap:8px; margin-top:8px; flex-wrap:wrap;">
          <button class="secondary"
            onclick="document.getElementById('eml-file-input').click()">
            📎 .eml / .html 메일 파일 직접 업로드
          </button>
          <div style="display:flex; gap:8px;">
            <button onclick="submitEmailPaste()">⚡ 붙여넣은 메일 즉시 매칭 · 명세서 생성</button>
            <button class="secondary" onclick="closeEmailOrderModal()">닫기</button>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div id="corp-card-modal-backdrop" class="modal-backdrop" onclick="onCorpCardBackdropClick(event)">
    <div class="modal-card" style="max-width:740px;">
      <div class="modal-header">
        <strong>💳 법인카드 번호 등록 · 법인카드 전용 모드 설정</strong>
        <button class="secondary" onclick="closeCorpCardModal()">✕ 닫기</button>
      </div>
      <div class="slip-box" style="background:#f0fdfa; border-color:#5eead4; margin-bottom:12px;">
        <div style="font-weight:800; color:#115e59; margin-bottom:6px;">
          🛡️ 법인카드 전용 필터링 정책 (개인카드·미매칭 개인메일 혼입 방지)
        </div>
        <div style="display:flex; flex-direction:column; gap:6px; font-size:13px;">
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer; font-weight:700;">
            <input type="checkbox" id="corp-only-mode-chk" checked />
            법인카드 전용 모드 활성화 (개인카드 KB 8691/롯데 6*4*/네이버현대/개인우리 6534/삼성 8508 등 차단)
          </label>
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer;">
            <input type="checkbox" id="corp-strict-registered-chk" checked />
            등록된 법인카드 번호만 USB 문자(SMS)·앱 푸시에서 수집 (미등록 카드번호 자동 무시)
          </label>
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer;">
            <input type="checkbox" id="corp-block-unmatched-email-chk" checked />
            법인카드 전표와 매칭되지 않는 쇼핑몰 이메일의 단독 전표(EMAIL_ORDER) 자동 생성 차단
          </label>
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer;">
            <input type="checkbox" id="corp-auto-reg-upload-chk" checked />
            법인카드 이용내역 명세서(.xls/.xlsx/.csv) 업로드 시 포함된 법인카드 번호 자동 등록
          </label>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center; margin-top:10px;">
          <span id="corp-policy-status" style="font-size:12px; font-weight:700; color:#0f766e;"></span>
          <button style="background:#0f766e;" onclick="saveCorpCardPolicySettings()">
            💾 전용 모드 정책 저장
          </button>
        </div>
      </div>

      <div class="slip-box" style="margin-bottom:12px;">
        <div style="font-weight:800; color:#0f172a; margin-bottom:8px;">
          ➕ 새 법인카드 등록 (카드 끝 4자리 또는 마스킹 번호)
        </div>
        <div style="display:grid; grid-template-columns:1fr 1fr 1.3fr auto; gap:8px; align-items:end;">
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">카드사 선택</label>
            <select id="corp-card-issuer" style="width:100%;" onchange="onCorpIssuerChange()">
              <option value="WOORI">우리법인카드</option>
              <option value="KB">KB국민법인카드</option>
              <option value="SHINHAN">신한법인카드</option>
              <option value="HANA">하나법인카드</option>
              <option value="SAMSUNG">삼성법인카드</option>
              <option value="HYUNDAI">현대법인카드</option>
              <option value="LOTTE">롯데법인카드</option>
              <option value="NH">NH농협법인카드</option>
              <option value="IBK">IBK기업법인카드</option>
              <option value="BC">BC법인카드</option>
              <option value="CORP">기타 법인카드</option>
            </select>
          </div>
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              카드 끝 4자리 (예: 1234, 9*8*)
            </label>
            <input type="text" id="corp-card-last4" placeholder="예: 4321" style="width:100%;" />
          </div>
          <div>
            <label style="font-size:11px; font-weight:700; display:block; margin-bottom:3px;">
              표시 별칭 (자동완성/수정 가능)
            </label>
            <input type="text" id="corp-card-label" placeholder="예: 우리법인(4321)" style="width:100%;" />
          </div>
          <div>
            <button style="background:#0f766e; padding:7px 14px; font-weight:700;" onclick="registerNewCorpCard()">
              ➕ 법인카드 추가
            </button>
          </div>
        </div>
      </div>

      <div class="slip-box" style="margin-bottom:12px;">
        <div style="font-weight:800; color:#0f172a; margin-bottom:6px;">
          📋 현재 등록된 법인카드 목록 (<span id="corp-reg-count">0</span>장)
        </div>
        <div id="corp-registered-list" style="font-size:13px;">
          등록된 법인카드 목록을 불러오는 중...
        </div>
      </div>

      <div class="slip-box" style="background:#eff6ff; border-color:#93c5fd;">
        <div style="font-weight:800; color:#1e3a8a; margin-bottom:6px;">
          📂 법인카드사 이용대금명세서 / 승인내역 엑셀·CSV 바로 업로드
        </div>
        <div style="font-size:12px; color:#334155; margin-bottom:8px;">
          우리·국민·신한·하나·삼성·현대·비씨 법인카드 홈페이지나 홈택스에서 내려받은
          <code>.xls</code>, <code>.xlsx</code>, <code>.csv</code> 명세서를 업로드하면 법인카드 내역이 등록됩니다
          (<code>Ctrl</code>·<code>Shift</code> 클릭으로 여러 파일 동시 선택 일괄 업로드 지원).
        </div>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <select id="corp-upload-portal">
            <option value="HOMETAX">자동 감지 (홈택스 / 전체 카드사 통합)</option>
            <option value="WOORI_CARD">우리법인카드 명세서</option>
            <option value="KB_CARD">KB국민법인카드 명세서</option>
            <option value="SHINHAN_CARD">신한법인카드 명세서</option>
            <option value="SAMSUNG_CARD">삼성법인카드 명세서</option>
            <option value="HYUNDAI_CARD">현대법인카드 명세서</option>
            <option value="LOTTE_CARD">롯데법인카드 명세서</option>
            <option value="CREFIA">여신금융협회 통합매입내역</option>
          </select>
          <input type="file" id="corp-stmt-upload-input" accept=".csv,.txt,.xls,.xlsx,.html,.json" multiple
                 style="display:none" onchange="uploadCorpStatementFile(this)" />
          <button title="여러 개의 법인카드 명세서 파일을 한꺼번에 선택하여 일괄 업로드할 수 있습니다."
                  onclick="document.getElementById('corp-stmt-upload-input').click()">
            📂 법인카드 명세서 파일 선택 · 업로드
          </button>
          <button class="secondary" onclick="importPhoneSms()">
            📱 USB 휴대폰에서 등록 법인카드 문자만 가져오기
          </button>
        </div>
      </div>
    </div>
  </div>

  <div id="graph-audit-modal-backdrop" class="modal-backdrop" onclick="onGraphAuditBackdropClick(event)">
    <div class="modal-card" style="max-width:780px;">
      <div class="modal-header">
        <strong>🕸️ v1.5 세무감사 · 상태그래프 소명 · BigQuery 지식그래프</strong>
        <button class="secondary" onclick="closeGraphAuditModal()">✕ 닫기</button>
      </div>

      <div class="slip-box" style="background:#faf5ff; border-color:#d8b4fe; margin-bottom:12px;">
        <div style="font-weight:800; color:#5b21b6; margin-bottom:8px;">
          🛡️ 세무 마감 사전 감사 그래프 (Phase 8)
        </div>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <label style="font-size:12px; font-weight:700;">귀속연월:</label>
          <input type="text" id="audit-year-month" value="{html.escape(default_audit_ym)}"
                 style="width:95px;" placeholder="YYYYMM" />
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="audit-include-exported-chk" /> 기출고 포함
          </label>
          <button id="btn-run-pre-audit" style="background:#7c3aed; font-weight:700;"
                  onclick="runPreExportTaxAudit()">🔍 사전 세무감사 실행</button>
        </div>
        <div id="audit-graph-results" style="margin-top:8px; font-size:12px; color:#334155;">
          실행 버튼을 누르면 부가세 공제·차량한도·증빙누락 병렬 감사를 수행합니다.
        </div>
      </div>

      <div class="slip-box" style="margin-bottom:12px;">
        <div style="font-weight:800; color:#0f172a; margin-bottom:8px;">
          🔄 전표 상태그래프 소명 &amp; 체크포인트 재개 (Phase 8)
        </div>
        <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap; margin-bottom:8px;">
          <label style="font-size:12px; font-weight:700;">전표 #:</label>
          <input type="text" id="wf-tx-id" style="width:85px;" placeholder="예: 12" />
          <input type="text" id="wf-item-hint" style="width:200px;"
                 placeholder="품목 또는 미팅 참석자 힌트(선택)" />
          <button id="btn-run-wf-graph" onclick="runTxWorkflowFromModal()">▶ 상태그래프 실행</button>
        </div>
        <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
          <label style="font-size:12px; font-weight:700;">체크포인트 재개:</label>
          <select id="wf-resume-acc">
            <option value="501">501 원재료비</option>
            <option value="511">511 외주용역비</option>
            <option value="811">811 복리후생비</option>
            <option value="812">812 여비교통비</option>
            <option value="813">813 기업업무추진비</option>
            <option value="821">821 보험료</option>
            <option value="822">822 차량유지비</option>
            <option value="826">826 도서인쇄비</option>
            <option value="830">830 소모품비</option>
            <option value="831">831 지급수수료</option>
            <option value="212">212 비품</option>
            <option value="900">900 경비제외(가지급금/사적사용)</option>
          </select>
          <input type="text" id="wf-resume-memo" style="width:180px;" placeholder="소명 적요 입력" />
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="wf-resume-learn-chk" checked /> 동일상호 자동학습
          </label>
          <button id="btn-resume-wf-graph" class="secondary"
                  onclick="resumeTxWorkflowFromModal()">⏯️ 중단 체크포인트 재개</button>
        </div>
        <div id="wf-graph-results" style="margin-top:8px; font-size:12px; color:#334155;">
          전표 번호(#tx_id)를 입력하여 상태그래프 소명을 실행하거나 중단된 체크포인트를 재개할 수 있습니다.
        </div>
      </div>

      <div class="slip-box" style="background:#eff6ff; border-color:#93c5fd;">
        <div style="font-weight:800; color:#1e3a8a; margin-bottom:8px;">
          ☁️ 스냅샷 백업 &amp; 🕸️ BigQuery 지식그래프 분석 (Phase 9~10)
        </div>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <button id="btn-run-snapshot-backup" style="background:#0f766e;"
                  onclick="runSnapshotBackupNow()">☁️ SQLite 스냅샷 백업</button>
          <button id="btn-run-bq-export" style="background:#1d4ed8;"
                  onclick="runBigQueryGraphExport()">🕸️ BigQuery 지식그래프 분석</button>
          <button id="btn-run-bq-cloud-sync" style="background:#0369a1;"
                  onclick="runBigQueryCloudSync()">🚀 BigQuery 실서버 적재(ADC)</button>
          <button id="btn-run-eng-graph" style="background:#475569;"
                  onclick="runEngineeringGraphCheck()">🏗️ 파이프라인·코드 그래프 검증</button>
        </div>
          <div id="bq-graph-results" style="margin-top:8px; font-size:12px; color:#334155;">
            스냅샷 백업 결과 및 다년도 BigQuery 지식그래프 분석 요약이 표시됩니다.
          </div>
        </div>
      </div>
    </div>

  <div id="merchant-agent-modal-backdrop" class="modal-backdrop no-print"
       onclick="onMerchantAgentBackdropClick(event)">
    <div class="modal-card" style="max-width:980px;">
      <div class="modal-header">
        <strong>🤖 상호명 기반 세무회계 분류 에이전트 &amp; 승인 큐 ({comp_name_esc})</strong>
        <button class="secondary" onclick="closeMerchantAgentModal()">✕ 닫기</button>
      </div>
      <div class="slip-box" style="background:#eef2ff; border-color:#a5b4fc; margin-bottom:10px; font-size:12.5px;">
        <strong>💡 3단계 지능형 상호 분류 &amp; 세무 안전 가드:</strong><br/>
        • 미분류(<code>999</code>) 전표를 <strong>정규화 코어 상호 단위</strong>로 묶어 중복 없이 업태·종목 및
          <strong>Google 웹 검색(Search Grounding)</strong> 업종 추론을 수행합니다.<br/>
        • 가사경비 의심(<code>900 경비제외</code>)·접대비(<code>813</code>)·복합품목 PG/마트는<br/>
          무인 자동확정에서 제외되어 아래 승인 큐에서 대표자 확인 후 안전하게 일괄 반영·학습됩니다.
      </div>
      <div class="slip-box" style="margin-bottom:10px;">
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <label style="font-size:12px; font-weight:700;">실행 정책:</label>
          <select id="ma-apply-policy" style="min-width:250px;">
            <option value="auto_high_confidence">
              고신뢰 일반경비 자동확정 + 모호/900/PG 승인큐 적재 (권장)
            </option>
            <option value="queue_only">원장 변경 없이 전건 승인큐 추천안만 생성</option>
            <option value="deterministic_only">규칙·홈택스 업종·오프라인 휴리스틱만 실행 (무비용)</option>
          </select>
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="ma-grounding-chk" checked /> 웹 검색(Search Grounding)
          </label>
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="ma-force-reanalyze-chk" /> 보류건 재분석
          </label>
          <button id="btn-run-merchant-batch" style="background:#4f46e5; font-weight:700;"
                  onclick="runMerchantBatchClassify()">▶ 미분류 가맹점 일괄 분석 실행</button>
        </div>
      </div>
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;
                  flex-wrap:wrap; margin-bottom:8px;">
        <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
          <label style="font-size:12px; font-weight:700;">큐 상태 필터:</label>
          <select id="ma-status-filter" onchange="loadMerchantAgentQueue()">
            <option value="ALL">전체 보기</option>
            <option value="PENDING_REVIEW">검토 대기 (PENDING_REVIEW)</option>
            <option value="UNANALYZED">미분석 (UNANALYZED)</option>
            <option value="AUTO_APPLIED">자동 확정됨 (AUTO_APPLIED)</option>
            <option value="APPROVED">사용자 승인됨 (APPROVED)</option>
            <option value="DISMISSED">보류됨 (DISMISSED)</option>
          </select>
          <button type="button" class="secondary" style="padding:5px 10px; font-size:12px;"
                  onclick="loadMerchantAgentQueue()">🔄 목록 새로고침</button>
        </div>
        <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
          <button type="button" style="background:#15803d; padding:5px 10px; font-size:12px; font-weight:700;"
                  onclick="reviewSelectedMerchantClusters('approve')">✅ 선택 가맹점 일괄 승인·학습</button>
          <button type="button" style="background:#b91c1c; padding:5px 10px; font-size:12px; font-weight:700;"
                  onclick="reviewSelectedMerchantClusters('exclude_900')">🚫 선택 900 경비제외</button>
          <button type="button" class="secondary" style="padding:5px 10px; font-size:12px;"
                  onclick="reviewSelectedMerchantClusters('dismiss')">⏸️ 선택 보류</button>
        </div>
      </div>
      <div id="ma-queue-summary" style="font-size:12px; color:#334155; margin-bottom:8px;">
        가맹점 분류 큐를 불러오는 중...
      </div>
      <div id="ma-queue-table-wrap"
           style="max-height:420px; overflow-y:auto; border:1px solid #cbd5e1; border-radius:8px; background:#fff;">
      </div>
    </div>
  </div>

  <div id="cloud-sync-modal-backdrop" class="modal-backdrop no-print" onclick="onCloudSyncBackdropClick(event)">
    <div class="modal-card" style="max-width:760px;">
      <div class="modal-header">
        <strong>☁️ 클라우드 본프로그램 운영 &amp; PC 디버깅 단방향 동기화</strong>
        <button class="secondary" onclick="closeCloudSyncModal()">✕ 닫기</button>
      </div>
      <div class="slip-box" style="background:#fff7ed; border-color:#fdba74; margin-bottom:10px; font-size:12.5px;">
        <strong>🔒 운영·동기화 보안 정책 (One-Way Cloud → PC):</strong><br/>
        • <strong>본프로그램</strong>은 <strong>클라우드(Cloud Run + GCS)</strong>에서 동작하며,
          클라우드에서는 PC 데이터를 동기화(덮어쓰기) 받지 않도록 차단되어 있습니다.<br/>
        • <strong>PC 버전</strong>은 <strong>디버깅·로컬 점검용</strong>이며,
          클라우드 본프로그램 데이터를 PC로 가져오는(<code>Cloud → PC</code>) 기능만 제공됩니다.
      </div>
      <div id="cloud-sync-summary-banner" class="slip-box"
           style="background:#f8fafc; border-color:#cbd5e1; margin-bottom:12px; font-size:13px;">
        클라우드 서버 상태를 조회하는 중입니다...
      </div>
      <div class="slip-box" style="margin-bottom:12px;">
        <table style="width:100%; font-size:13px;">
          <thead>
            <tr>
              <th>비교 항목 ({comp_name_esc})</th>
              <th>🛠️ PC 디버깅 원장</th>
              <th>☁️ 클라우드 본프로그램</th>
              <th>일치 상태</th>
            </tr>
          </thead>
          <tbody id="cloud-sync-compare-tbody">
            <tr><td colspan="4" class="empty">비교 데이터를 불러오는 중...</td></tr>
          </tbody>
        </table>
      </div>
      <div id="cloud-sync-actions-box" class="slip-box" style="background:#eff6ff; border-color:#93c5fd;">
        <div style="font-weight:800; color:#1e3a8a; margin-bottom:8px;">
          ⬇️ 클라우드 본프로그램 데이터 → PC 디버깅 원장 단방향 동기화
        </div>
        <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:8px;">
          <label style="font-size:12px; font-weight:700;">동기화 범위 선택:</label>
          <select id="cloud-pull-scope" style="font-size:12px; padding:5px 8px;">
            <option value="all">전체 사업자 동시 동기화 (법인 디자인도하다 + 개인 이스케이프디)</option>
            <option value="corporate">법인회사 디자인도하다만 동기화</option>
            <option value="personal">개인회사 이스케이프디만 동기화</option>
          </select>
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="cloud-pull-configs-chk" checked />
            카드·이메일 설정 함께 동기화
          </label>
        </div>
        <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
          <button id="btn-cloud-pull" style="background:#0284c7; font-weight:700;"
                  onclick="pullLedgerFromCloud()">⬇️ 클라우드 데이터 → PC로 동기화 (자동백업 후)</button>
          <span id="badge-cloud-push-blocked" class="badge warn"
                style="padding:5px 9px; font-weight:700; font-size:11.5px;">
            🔒 PC → 클라우드 반영 차단됨 (본프로그램 보호)
          </span>
          <button class="secondary" onclick="loadCloudSyncStatus()">🔄 상태 새로고침</button>
          <a id="cloud-dashboard-open-link" href="#" target="_blank" rel="noopener"
             style="display:none; margin-left:auto; font-size:12.5px; font-weight:700; color:#1d4ed8;">
            🌐 클라우드 본프로그램 열기 ↗
          </a>
        </div>
        <div id="cloud-sync-action-result" style="margin-top:8px; font-size:12.5px; color:#334155;">
          PC 디버깅 모드에서 클라우드 본프로그램 데이터를 가져와 점검할 수 있습니다 (기존 PC 데이터는 자동 백업).
        </div>
      </div>
    </div>
  </div>

  <div id="tax-export-modal-backdrop" class="modal-backdrop no-print" onclick="onTaxExportBackdropClick(event)">
    <div class="modal-card" style="max-width:860px;">
      <div class="modal-header">
        <strong>📦 [{comp_entity_esc}: {comp_name_esc}] 세무사 제출용 ZIP+CSV 생성 · 개별 다운로드 · 생성 이력</strong>
        <button class="secondary" onclick="closeTaxExportModal()">✕ 닫기</button>
      </div>

      <div class="slip-box" style="background:#f0fdf4; border:2px solid #16a34a; margin-bottom:12px;">
        <div style="font-weight:800; color:#166534; margin-bottom:8px; font-size:14px;">
          🚀 1. 새 세무사 제출용 패키지 생성 및 개별 다운로드 ({comp_name_esc})
        </div>
        <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:8px;">
          <label style="font-size:12.5px; font-weight:700;">귀속연월(YYYYMM):</label>
          <input type="text" id="tax-export-ym" value="{html.escape(default_audit_ym)}"
                 style="width:96px; font-weight:700;" placeholder="예: 202611" />
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="tax-export-force-chk" checked />
            기출고 전표 포함 재생성
          </label>
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="tax-export-audit-chk" checked />
            사전 세무감사 실행
          </label>
          <label style="display:inline-flex; align-items:center; gap:4px; font-size:12px; cursor:pointer;">
            <input type="checkbox" id="tax-export-strict-chk" />
            미분류 오류 시 생성 차단
          </label>
          <button id="btn-run-tax-export" style="background:#15803d; font-weight:800; padding:7px 14px;"
                  onclick="executeTaxPackGeneration()">
            📦 세무사 제출용 ZIP + CSV 생성 실행
          </button>
        </div>
        <div id="tax-export-live-status" style="font-size:12.5px; color:#334155; margin-top:6px;">
          귀속연월을 확인한 뒤 생성 버튼을 누르면 <strong>세무증빙 ZIP</strong>과 <strong>기장원장 CSV</strong>를
          생성하고 각각 따로 다운로드할 수 있습니다.
        </div>
        <div id="tax-export-latest-downloads"
             style="display:none; gap:8px; flex-wrap:wrap; align-items:center;
                    margin-top:10px; padding-top:10px; border-top:1px dashed #86efac;">
        </div>
      </div>

      <div class="slip-box" style="margin-bottom:0;">
        <div style="display:flex; justify-content:space-between; align-items:center;
                    flex-wrap:wrap; gap:8px; margin-bottom:8px;">
          <div style="font-weight:800; color:#0f172a; font-size:14px;">
            🗂️ 2. 그동안 생성한 세무사 제출 패키지 이력 (언제든 ZIP · CSV 각각 다시 다운로드)
          </div>
          <div style="display:flex; gap:6px; align-items:center;">
            <input type="text" id="tax-export-history-filter-ym" placeholder="전체 연월 (또는 YYYYMM)"
                   style="width:145px; font-size:12px;" />
            <button class="secondary" style="padding:4px 10px; font-size:12px;"
                    onclick="loadTaxExportHistory()">🔄 이력 조회·새로고침</button>
          </div>
        </div>
        <div id="tax-export-history-status" style="font-size:12px; color:#475569; margin-bottom:6px;"></div>
        <div style="max-height:300px; overflow-y:auto; border:1px solid #cbd5e1; border-radius:8px; background:#fff;">
          <table style="width:100%; font-size:12px;">
            <thead>
              <tr style="background:#f1f5f9;">
                <th class="nowrap">회차</th>
                <th class="nowrap">생성일시</th>
                <th class="nowrap">사업자</th>
                <th class="nowrap">귀속연월</th>
                <th class="num nowrap">출고/제외 건수</th>
                <th class="num nowrap">인정경비 합계</th>
                <th class="num nowrap">공제 부가세</th>
                <th class="nowrap">개별 다시 다운로드 (ZIP / CSV 분리)</th>
              </tr>
            </thead>
            <tbody id="tax-export-history-tbody">
              <tr><td colspan="8" class="empty">생성 이력을 불러오는 중...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>

  <div id="upload-status-modal-backdrop" class="upload-status-backdrop no-print"
       role="alertdialog" aria-modal="true" aria-live="assertive"
       aria-labelledby="upload-status-title">
    <div class="modal-card" style="max-width:540px;">
      <div style="display:flex; align-items:center; gap:14px; margin-bottom:10px;">
        <div id="upload-status-spinner" class="upload-spinner" aria-hidden="true"></div>
        <div id="upload-status-done-icon"
             style="display:none; font-size:32px; line-height:1; flex-shrink:0;">✅</div>
        <div>
          <div id="upload-status-title" style="font-size:17px; font-weight:800; color:#0f172a;">
            업로드 실행 중 (로딩 중...)
          </div>
          <div id="upload-status-subtitle" style="font-size:12.5px; color:#475569; margin-top:3px;">
            완료될 때까지 다른 기능을 클릭할 수 없습니다. 잠시만 기다려 주세요.
          </div>
        </div>
      </div>

      <div id="upload-progress-section">
        <div class="upload-progress-track">
          <div id="upload-progress-bar" class="upload-progress-bar"></div>
        </div>
        <div style="display:flex; justify-content:space-between; font-size:12px; font-weight:700; color:#1e40af;">
          <span id="upload-progress-label">파일 준비 중...</span>
          <span id="upload-progress-percent">0%</span>
        </div>
      </div>

      <div id="upload-summary-box" class="slip-box"
           style="display:none; margin-top:12px; margin-bottom:0; background:#f0fdf4; border-color:#86efac;">
      </div>

      <div id="upload-extra-actions"
           style="display:none; flex-wrap:wrap; gap:8px; margin-top:10px;"></div>

      <div id="upload-file-log" class="upload-file-log" style="display:none;"></div>

      <div id="upload-status-footer"
           style="display:none; justify-content:flex-end; gap:8px; margin-top:16px;">
        <button type="button" id="upload-status-confirm-btn"
                style="min-width:120px; font-weight:800; padding:9px 18px;"
                onclick="confirmUploadStatusModal()">
          확인
        </button>
      </div>
    </div>
  </div>

  <iframe id="sl-download-iframe" name="sl-download-iframe" class="no-print"
          title="파일 다운로드 프레임"
          style="display:none; width:0; height:0; border:0;"></iframe>

  <script>
    const ACTIVE_COMPANY_ID = '{html.escape(active_cid)}';
    const ACTIVE_COMPANY_NAME = '{comp_name_esc}';
    const ACTIVE_ENTITY_LABEL = '{comp_entity_esc}';
    const DASHBOARD_BASE_PATH = '{html.escape(resolved_base_path)}';
    const IS_CLOUD_MAIN_MODE = {'true' if settings.cloud_mode else 'false'};
    const DOWNLOAD_AUTH_TOKEN = '{html.escape(download_token)}';
    const API_HEADERS = {{
      'Content-Type': 'application/json',
      'X-API-Key': '{html.escape(settings.api_key)}',
      'X-SoloLedger-Company': ACTIVE_COMPANY_ID
    }};
    const MIN_TX_DATE = '{min_d}';
    const MAX_TX_DATE = '{max_d}';
    const DEFAULT_DOC_TITLE = document.title;
    let activeModalTxId = null;
    let activeModalPrintTitle = '';
    let activeModalData = null;
    let activeModalMode = 'SLIP';
    let targetStmtUploadTxId = null;

    function sanitizeFileToken(s) {{
      return String(s || '')
        .replace(/\\(주\\)|주식회사|\\(유\\)/g, '')
        .replace(/[\\\\/:*?"<>|\\r\\n\\t]+/g, '')
        .replace(/\\s+/g, '')
        .replace(/^[_.-]+|[_.-]+$/g, '') || '미상';
    }}

    function buildReceiptPrintTitle(d) {{
      if (d.print_title) return d.print_title;
      const digits = String(d.transacted_at || '').replace(/\\D/g, '');
      const ymd = digits.length >= 8 ? digits.slice(0, 8) : '00000000';
      const hm = digits.length >= 12 ? digits.slice(8, 12) : '0000';
      const cardTok = sanitizeFileToken(d.card_folder || d.card_label || d.card_last4);
      const merchTok = sanitizeFileToken(d.raw_merchant_name);
      const accTok = sanitizeFileToken(d.account_name);
      const amtTok = Math.abs(Number(d.total_amount || 0)) + '원';
      return '매출전표_' + ymd + '_' + hm + '_' + cardTok + '_'
        + merchTok + '_' + accTok + '_' + amtTok + '_TX' + d.tx_id;
    }}

    function escHtml(s) {{
      return String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }}

    function formatBizRegNo(rawBiz, mpSeller, fallback) {{
      const raw = String(rawBiz || '').trim();
      const digits = raw.replace(/\\D/g, '');
      if (digits.length === 10) {{
        return digits.slice(0, 3) + '-' + digits.slice(3, 5) + '-' + digits.slice(5);
      }}
      if (raw) return escHtml(raw);
      if (mpSeller) {{
        return '미등록 (입점판매자: ' + escHtml(mpSeller) + ' · 홈택스 대사 대기)';
      }}
      return fallback || '미등록 (SMS/RCS·PG 전표)';
    }}

    function renderModalDocView() {{
      if (!activeModalData) return;
      const d = activeModalData;
      const slipEl = document.getElementById('modal-slip-content');
      const tabSlip = document.getElementById('tab-btn-slip');
      const tabStmt = document.getElementById('tab-btn-stmt');
      const fmt = (n) => Number(n || 0).toLocaleString('ko-KR') + '원';
      const bizNo = formatBizRegNo(d.biz_reg_no, d.marketplace_seller, '미등록 (SMS/RCS·PG 전표)');
      const appNo = escHtml(d.approval_no || ('TX-' + d.tx_id));
      const rowMemoEl = document.getElementById('memo-' + d.tx_id);
      const typedMemo = rowMemoEl && rowMemoEl.value ? rowMemoEl.value.trim() : '';
      const memo = escHtml(d.counterparty_info || typedMemo || '-');
      const arch = escHtml(d.archived_file_name
        ? ('by_card/' + d.card_folder + '/' + d.archived_file_name)
        : '실물 증빙 미첨부 (전자 전표)');
      const safeMerch = escHtml(d.raw_merchant_name);
      const safeCard = escHtml(d.card_label);
      const safeAcc = escHtml(d.account_code + ' ' + d.account_name);
      const safeTxAt = escHtml(d.transacted_at);

      if (activeModalMode === 'STATEMENT') {{
        tabSlip.className = 'secondary';
        tabStmt.className = '';
        const baseTitle = d.statement_print_title
          || buildReceiptPrintTitle(d).replace(/^매출전표_/, '거래명세서_');
        activeModalPrintTitle = baseTitle;
        document.title = activeModalPrintTitle;
        document.getElementById('modal-header-title').textContent =
          '📄 거래명세서 (#' + d.tx_id + ')';
        const mdStr = escHtml(String(d.transacted_at || '').slice(5, 10).replace('-', '/'));
        const rawItemStr = String(d.counterparty_info || typedMemo || '').trim();
        const itemVal = rawItemStr
          ? escHtml(rawItemStr)
          : (String(d.account_code) === '999'
              ? '<span style="color:#b45309;">품목 미확인 (미분류 — 아래 입력란에 거래품목 입력)</span>'
              : escHtml(d.raw_merchant_name + ' 구매 품목'));
        const stmtInputVal = escHtml(rawItemStr);
        const totAmt = Number(d.total_amount || 0);
        const supAmt = (d.vat_deduction_type === 'EXEMPT')
          ? totAmt
          : (Number(d.vat_amount || 0) !== 0
              ? Number(d.supply_value || 0)
              : Math.round(totAmt / 1.1));
        const vatAmt = totAmt - supAmt;
        let tbodyHtml = '';
        let totQty = 0;
        if (Array.isArray(d.line_items) && d.line_items.length > 0) {{
          d.line_items.forEach((li) => {{
            const liName = escHtml(li.item || li.name || rawItemStr || '품목 미확인');
            const liSeller = (d.marketplace_seller && li.seller)
              ? (' <span style="color:#64748b; font-size:11px; font-weight:400;">(판매자: ' +
                 escHtml(li.seller) + ')</span>')
              : '';
            const liQty = Math.max(1, parseInt(li.qty || 1, 10) || 1);
            const liTot = parseInt(li.price || li.amount || totAmt, 10);
            const liSup = d.vat_deduction_type === 'EXEMPT'
              ? liTot
              : Math.round(liTot / 1.1);
            const liVat = liTot - liSup;
            totQty += liQty;
            tbodyHtml += '<tr>' +
              '<td style="border:1px solid #cbd5e1; padding:6px; white-space:nowrap;">' + mdStr + '</td>' +
              '<td style="border:1px solid #cbd5e1; padding:6px;"><strong>' + liName + '</strong>' +
              liSeller + '</td>' +
              '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
              liQty + '</td>' +
              '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
              fmt(liSup) + '</td>' +
              '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
              fmt(liVat) + '</td>' +
              '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
              '<strong>' + fmt(liTot) + '</strong></td>' +
              '</tr>';
          }});
        }} else {{
          totQty = 1;
          tbodyHtml = '<tr>' +
            '<td style="border:1px solid #cbd5e1; padding:6px; white-space:nowrap;">' + mdStr + '</td>' +
            '<td style="border:1px solid #cbd5e1; padding:6px;"><strong>' + itemVal + '</strong></td>' +
            '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">1</td>' +
            '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
            fmt(supAmt) + '</td>' +
            '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
            fmt(vatAmt) + '</td>' +
            '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
            '<strong>' + fmt(totAmt) + '</strong></td>' +
            '</tr>';
        }}
        slipEl.innerHTML =
          '<div class="slip-title" style="color:#1e3a8a;">[ 거 래 명 세 서 ]</div>' +
          '<div class="slip-row"><span>거래일시</span><strong>' + safeTxAt + '</strong></div>' +
          '<div class="slip-row"><span>전표/승인번호</span><span>#' + d.tx_id + ' / ' + appNo + '</span></div>' +
          '<div class="slip-divider"></div>' +
          '<div class="slip-row"><span>공급자 상호</span><strong>' + safeMerch + '</strong></div>' +
          '<div class="slip-row"><span>사업자번호</span><span>' + bizNo + '</span></div>' +
          '<div class="slip-row"><span>결제수단</span><strong>' + safeCard + '</strong></div>' +
          '<div class="slip-row"><span>회계계정</span><strong>' + safeAcc + '</strong></div>' +
          '<div class="slip-divider"></div>' +
          '<table style="width:100%; border-collapse:collapse; font-size:12px; margin:8px 0;">' +
          '<thead><tr style="background:#eff6ff;">' +
          '<th style="border:1px solid #cbd5e1; padding:5px 6px; white-space:nowrap;">월/일</th>' +
          '<th style="border:1px solid #cbd5e1; padding:5px 6px;">품목 및 규격</th>' +
          '<th style="border:1px solid #cbd5e1; padding:5px 6px; text-align:right; white-space:nowrap;">수량</th>' +
          '<th style="border:1px solid #cbd5e1; padding:5px 6px; text-align:right; white-space:nowrap;">' +
          'VAT 제외 가격</th>' +
          '<th style="border:1px solid #cbd5e1; padding:5px 6px; text-align:right; white-space:nowrap;">' +
          'VAT 가격</th>' +
          '<th style="border:1px solid #cbd5e1; padding:5px 6px; text-align:right; white-space:nowrap;">' +
          '합계 가격</th>' +
          '</tr></thead><tbody>' + tbodyHtml + '</tbody>' +
          '<tfoot><tr style="background:#f8fafc; font-weight:700;">' +
          '<td colspan="2" style="border:1px solid #cbd5e1; padding:6px; text-align:center;">합 계</td>' +
          '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
          totQty + '</td>' +
          '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
          fmt(supAmt) + '</td>' +
          '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; white-space:nowrap;">' +
          fmt(vatAmt) + '</td>' +
          '<td style="border:1px solid #cbd5e1; padding:6px; text-align:right; ' +
          'color:#1e3a8a; white-space:nowrap;">' +
          fmt(totAmt) + '</td>' +
          '</tr></tfoot></table>' +
          '<div class="slip-row"><span>VAT 제외 가격 (공급가액)</span><strong>' +
          fmt(supAmt) + '</strong></div>' +
          '<div class="slip-row"><span>VAT 가격 (부가세액)</span><strong>' +
          fmt(vatAmt) + ' (' + escHtml(d.vat_deduction_type) + ')</strong></div>' +
          '<div class="slip-row slip-total"><span>합계 가격 (총 결제금액)</span><span>' +
          fmt(totAmt) + '</span></div>' +
          '<div class="slip-divider"></div>' +
          '<div class="no-print" style="background:#f8fafc; border:1px solid #cbd5e1; ' +
          'border-radius:6px; padding:10px; margin:8px 0;">' +
          '<div style="font-weight:700; font-size:12px; margin-bottom:6px; color:#1e3a8a;">' +
          '✏️ 거래명세서 품목·규격 입력 및 전자 거래명세서 발급</div>' +
          '<div style="display:flex; gap:6px; flex-wrap:wrap;">' +
          '<input type="text" id="modal-stmt-item" value="' + stmtInputVal + '" ' +
          'style="flex:1; min-width:180px;" placeholder="품목명 또는 거래 내역 입력" />' +
          '<button onclick="saveStatementForActiveTx()">💾 품목 반영 · 명세서 저장</button>' +
          '</div></div>' +
          '<div class="slip-row"><span>보관경로</span><code style="font-size:11px;">' +
          arch + '</code></div>' +
          '<div class="slip-row no-print"><span>PDF 저장명</span>' +
          '<code style="font-size:11px; color:#1d4ed8;">' + escHtml(activeModalPrintTitle) + '.pdf</code></div>';
      }} else {{
        tabSlip.className = '';
        tabStmt.className = 'secondary';
        activeModalPrintTitle = buildReceiptPrintTitle(d);
        document.title = activeModalPrintTitle;
        document.getElementById('modal-header-title').textContent =
          '🧾 신용카드 매출전표 (#' + d.tx_id + ')';
        slipEl.innerHTML =
          '<div class="slip-title">[신용카드 매출전표]</div>' +
          '<div class="slip-row"><span>카드종류</span><strong>' + safeCard + '</strong></div>' +
          '<div class="slip-row"><span>거래일시</span><strong>' + safeTxAt + '</strong></div>' +
          '<div class="slip-row"><span>승인번호</span><span>' + appNo + '</span></div>' +
          '<div class="slip-divider"></div>' +
          '<div class="slip-row"><span>가맹점명</span><strong>' + safeMerch + '</strong></div>' +
          '<div class="slip-row"><span>사업자번호</span><span>' + bizNo + '</span></div>' +
          '<div class="slip-divider"></div>' +
          '<div class="slip-row"><span>공급가액</span><span>' + fmt(d.supply_value) + '</span></div>' +
          '<div class="slip-row"><span>부가세액(VAT)</span><span>' + fmt(d.vat_amount) +
          ' (' + escHtml(d.vat_deduction_type) + ')</span></div>' +
          '<div class="slip-row slip-total"><span>합계금액</span><span>' +
          fmt(d.total_amount) + '</span></div>' +
          '<div class="slip-divider"></div>' +
          '<div class="slip-row"><span>회계계정</span><strong>' + safeAcc + '</strong></div>' +
          '<div class="slip-row"><span>적요/품목</span><span>' + memo + '</span></div>' +
          '<div class="slip-row"><span>대사상태</span><span>' + escHtml(d.reconcile_status) + '</span></div>' +
          '<div class="slip-row"><span>보관경로</span><code style="font-size:11px;">' +
          arch + '</code></div>' +
          '<div class="slip-row no-print"><span>PDF 저장명</span>' +
          '<code style="font-size:11px; color:#1d4ed8;">' + escHtml(activeModalPrintTitle) + '.pdf</code></div>';
      }}
      refreshCtrlFIfOpen();
    }}

    function switchModalDocTab(mode) {{
      activeModalMode = mode || 'SLIP';
      renderModalDocView();
    }}

    async function openStatementModal(txId) {{
      await openReceiptModal(txId, 'STATEMENT');
    }}

    async function openReceiptModal(txId, initialMode) {{
      activeModalTxId = txId;
      activeModalMode = initialMode || 'SLIP';
      const backdrop = document.getElementById('receipt-modal-backdrop');
      const slipEl = document.getElementById('modal-slip-content');
      const imgEl = document.getElementById('modal-image-content');
      document.body.classList.add('modal-open');
      backdrop.classList.add('open');
      slipEl.innerHTML = '전표/명세서 정보를 불러오는 중...';
      imgEl.innerHTML = '';

      const res = await fetch('/api/v1/transactions/' + txId + '/receipt', {{ headers: API_HEADERS }});
      if (!res.ok) {{
        slipEl.innerHTML = '전표 정보를 찾을 수 없습니다.';
        return;
      }}
      const d = await res.json();
      activeModalData = d;
      if (!initialMode && String(d.archived_file_name || '').startsWith('거래명세서_')) {{
        activeModalMode = 'STATEMENT';
      }}
      renderModalDocView();

      if (d.has_receipt_file && d.is_renderable_image) {{
        imgEl.innerHTML =
          '<div style="margin-bottom:6px; font-weight:600; font-size:12px;">첨부된 실물 영수증/명세서 이미지</div>' +
          '<img src="' + d.receipt_file_url + '" alt="영수증 이미지" />' +
          '<div style="margin-top:6px;"><a href="' + d.receipt_file_url +
          '" target="_blank">원본 파일 새 창으로 열기</a></div>';
      }} else if (d.has_receipt_file) {{
        imgEl.innerHTML =
          '<div style="font-size:12px; color:#334155;">' +
          '첨부 증빙 파일이 보관되어 있습니다: <code>' + d.archived_file_name + '</code><br/>' +
          '<a href="' + d.receipt_file_url + '" target="_blank">첨부 증빙 파일 열기 / 다운로드</a>' +
          '</div>';
      }} else {{
        imgEl.innerHTML =
          '<div style="font-size:12px; color:#64748b;">' +
          '실물 영수증·거래명세서 파일이 아직 첨부되지 않았습니다.<br/>' +
          '하단 <b>[📷 영수증 첨부]</b> 또는 <b>[📎 거래명세서 첨부]</b> 버튼으로 파일을 등록할 수 있습니다.' +
          '</div>';
      }}
    }}

    async function saveStatementForActiveTx() {{
      if (!activeModalTxId) return;
      const txId = activeModalTxId;
      const inp = document.getElementById('modal-stmt-item');
      const itemVal = inp ? inp.value.trim() : '';
      const accSelect = document.getElementById('acc-' + txId);
      const bodyObj = {{ item_name: itemVal }};
      if (accSelect && accSelect.value) {{
        bodyObj.account_code = accSelect.value;
      }}
      await runTrackedAction({{
        title: '⏳ 거래명세서 품목 반영 및 발급 진행 중...',
        stepLabel: '전표 #' + txId + ' 거래명세서 저장',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/' + txId + '/statement', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify(bodyObj)
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 거래명세서 저장 완료',
        doneSubtitle: '전표 #' + txId + ' 품목 반영 및 전자 거래명세서 발급이 완료되었습니다.',
        buildSummary: function(data) {{
          return '저장 파일: <code>' + escapeUploadHtml(data.archived_file_name || '-') + '</code>';
        }},
        onConfirm: async function() {{
          await openReceiptModal(txId, 'STATEMENT');
          window.location.reload();
        }}
      }});
    }}

    function triggerRowStatementUpload(txId) {{
      if (!txId) return;
      targetStmtUploadTxId = txId;
      const el = document.getElementById('row-stmt-file-input');
      el.value = '';
      el.click();
    }}

    async function uploadRowStatementFile(inputEl) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length || !targetStmtUploadTxId || uploadModalState === 'loading') return;
      const txId = targetStmtUploadTxId;
      const file = files[0];
      const memoEl = document.getElementById('memo-' + txId);
      const modalItemEl = document.getElementById('modal-stmt-item');
      const accEl = document.getElementById('acc-' + txId);
      const itemHint = (memoEl && memoEl.value.trim())
        || (modalItemEl && activeModalTxId === txId && modalItemEl.value.trim())
        || '';
      openUploadLoadingModal('거래명세서 업로드 실행 중 (로딩 중...)', 1);
      updateUploadLoadingProgress(1, 1, file.name, false);
      try {{
        const b64 = await readFileAsBase64(file);
        const bodyObj = {{
          file_name: file.name,
          file_content_b64: b64,
          item_name: itemHint
        }};
        if (accEl && accEl.value) {{
          bodyObj.account_code = accEl.value;
        }}
        const res = await fetch('/api/v1/transactions/' + txId + '/statement', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify(bodyObj)
        }});
        if (!res.ok) {{
          const errData = await res.json().catch(() => ({{}}));
          throw new Error(extractUploadErrorMessage(errData, res.status));
        }}
        updateUploadLoadingProgress(1, 1, file.name, true);
        appendUploadFileLog('✔ <strong>' + escapeUploadHtml(file.name) + '</strong> — 전표 #' + txId + ' 첨부 완료');
        showUploadCompletionModal({{
          icon: '✅',
          title: '업로드 실행 완료',
          subtitle: '전표 #' + txId + ' 거래명세서 업로드가 완료되었습니다.',
          summaryHtml: '첨부 파일: <strong>' + escapeUploadHtml(file.name) + '</strong>',
          boxBg: '#f0fdf4',
          boxBorder: '#86efac',
          onConfirm: function() {{ window.location.reload(); }}
        }});
      }} catch (err) {{
        appendUploadFileLog(
          '<span style="color:#b91c1c;">✖ <strong>' + escapeUploadHtml(file.name)
          + '</strong> — 실패 (' + escapeUploadHtml(err.message || String(err)) + ')</span>'
        );
        showUploadCompletionModal({{
          icon: '❌',
          title: '업로드 실패',
          subtitle: '거래명세서 업로드 중 오류가 발생했습니다.',
          summaryHtml: '오류 내용: ' + escapeUploadHtml(err.message || String(err)),
          boxBg: '#fef2f2',
          boxBorder: '#fca5a5',
          onConfirm: null
        }});
      }}
    }}

    function closeReceiptModal() {{
      document.body.classList.remove('modal-open');
      document.getElementById('receipt-modal-backdrop').classList.remove('open');
      activeModalPrintTitle = '';
      document.title = DEFAULT_DOC_TITLE;
      refreshCtrlFIfOpen();
    }}

    function printReceiptSlip() {{
      document.body.classList.add('modal-open');
      if (activeModalPrintTitle) {{
        document.title = activeModalPrintTitle;
      }}
      window.print();
    }}

    function onBackdropClick(ev) {{
      if (ev.target && ev.target.id === 'receipt-modal-backdrop') {{
        closeReceiptModal();
      }}
    }}

    async function uploadReceiptForActiveTx(inputEl) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length || !activeModalTxId || uploadModalState === 'loading') return;
      const txId = activeModalTxId;
      const file = files[0];
      openUploadLoadingModal('영수증 첨부 업로드 실행 중 (로딩 중...)', 1);
      updateUploadLoadingProgress(1, 1, file.name, false);
      try {{
        const b64 = await readFileAsBase64(file);
        const res = await fetch('/api/v1/receipts/upload', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{
            file_name: file.name,
            file_content_b64: b64,
            source_channel: 'WEB_UPLOAD',
            tx_id: txId
          }})
        }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) {{
          throw new Error(extractUploadErrorMessage(data, res.status));
        }}
        updateUploadLoadingProgress(1, 1, file.name, true);
        appendUploadFileLog(
          '✔ <strong>' + escapeUploadHtml(file.name) + '</strong> — 전표 #' + txId + ' 영수증 연결 완료'
        );
        showUploadCompletionModal({{
          icon: '✅',
          title: '업로드 실행 완료',
          subtitle: '전표 #' + txId + ' 영수증 첨부 및 OCR 반영이 완료되었습니다.',
          summaryHtml: '첨부 파일: <strong>' + escapeUploadHtml(file.name) + '</strong>',
          boxBg: '#f0fdf4',
          boxBorder: '#86efac',
          onConfirm: async function() {{
            await openReceiptModal(txId);
            window.location.reload();
          }}
        }});
      }} catch (err) {{
        appendUploadFileLog(
          '<span style="color:#b91c1c;">✖ <strong>' + escapeUploadHtml(file.name)
          + '</strong> — 실패 (' + escapeUploadHtml(err.message || String(err)) + ')</span>'
        );
        showUploadCompletionModal({{
          icon: '❌',
          title: '업로드 실패',
          subtitle: '영수증 첨부 중 오류가 발생했습니다.',
          summaryHtml: '오류 내용: ' + escapeUploadHtml(err.message || String(err)),
          boxBg: '#fef2f2',
          boxBorder: '#fca5a5',
          onConfirm: null
        }});
      }}
    }}
    function switchCompanyPage(ev, targetPath, label) {{
      if (ev && (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.button === 1)) {{
        return true;
      }}
      if (ev && typeof ev.preventDefault === 'function') {{
        ev.preventDefault();
      }}
      openUploadLoadingModal('🗂️ [' + (label || targetPath) + '] 페이지 전환 진행 중...', 1);
      updateUploadLoadingProgress(1, 1, label || targetPath, false);
      window.location.href = targetPath;
      return false;
    }}
    function applyFilters() {{
      const s = document.getElementById('start-date').value;
      const e = document.getElementById('end-date').value;
      const card = document.getElementById('card-filter').value;
      const accEl = document.getElementById('account-filter');
      const acc = accEl ? accEl.value : 'ALL';
      const q = '?start_date=' + encodeURIComponent(s)
              + '&end_date=' + encodeURIComponent(e)
              + '&card_last4=' + encodeURIComponent(card)
              + '&account_code=' + encodeURIComponent(acc);
      openUploadLoadingModal('⏳ 조건별 원장 조회 진행 중...', 1);
      updateUploadLoadingProgress(1, 1, ACTIVE_COMPANY_NAME + ' 기간·필터 조회', false);
      window.location.href = DASHBOARD_BASE_PATH + q;
    }}
    function filterByCard(cardCode) {{
      const s = document.getElementById('start-date').value;
      const e = document.getElementById('end-date').value;
      const accEl = document.getElementById('account-filter');
      const acc = accEl ? accEl.value : 'ALL';
      const q = '?start_date=' + encodeURIComponent(s)
              + '&end_date=' + encodeURIComponent(e)
              + '&card_last4=' + encodeURIComponent(cardCode)
              + '&account_code=' + encodeURIComponent(acc);
      openUploadLoadingModal('⏳ 카드별 전표 필터 조회 진행 중...', 1);
      updateUploadLoadingProgress(1, 1, '카드 필터: ' + cardCode, false);
      window.location.href = DASHBOARD_BASE_PATH + q;
    }}
    function filterByAccount(accCode) {{
      const s = document.getElementById('start-date').value;
      const e = document.getElementById('end-date').value;
      const card = document.getElementById('card-filter').value;
      const q = '?start_date=' + encodeURIComponent(s)
              + '&end_date=' + encodeURIComponent(e)
              + '&card_last4=' + encodeURIComponent(card)
              + '&account_code=' + encodeURIComponent(accCode || 'ALL');
      openUploadLoadingModal('⏳ 계정과목별 필터 조회 진행 중...', 1);
      updateUploadLoadingProgress(1, 1, '계정 필터: ' + (accCode || 'ALL'), false);
      window.location.href = DASHBOARD_BASE_PATH + q;
    }}
    let activeLedgerAccountFilter = '';
    function toggleAccountDetail(accCode) {{
      const detailRow = document.getElementById('acc-detail-' + accCode);
      const summaryRow = document.getElementById('acc-row-' + accCode);
      const arrowEl = document.getElementById('acc-arrow-' + accCode);
      const badgeEl = document.getElementById('acc-badge-' + accCode);
      if (!detailRow) return;
      const isHidden = detailRow.style.display === 'none' || !detailRow.style.display;
      if (isHidden) {{
        detailRow.style.display = 'table-row';
        if (summaryRow) summaryRow.classList.add('active');
        if (arrowEl) arrowEl.textContent = '▼';
        if (badgeEl) badgeEl.textContent = '목록 닫기';
        activeLedgerAccountFilter = String(accCode);
      }} else {{
        detailRow.style.display = 'none';
        if (summaryRow) summaryRow.classList.remove('active');
        if (arrowEl) arrowEl.textContent = '▶';
        if (badgeEl) badgeEl.textContent = '분류 목록 보기';
        if (activeLedgerAccountFilter === String(accCode)) {{
          activeLedgerAccountFilter = '';
        }}
      }}
      applyMainLedgerRowVisibility();
      refreshCtrlFIfOpen();
    }}
    function toggleAllAccountDetails(openAll) {{
      const detailRows = document.querySelectorAll('tr.acc-detail-row');
      detailRows.forEach((dr) => {{
        const code = String(dr.id || '').replace('acc-detail-', '');
        const summaryRow = document.getElementById('acc-row-' + code);
        const arrowEl = document.getElementById('acc-arrow-' + code);
        const badgeEl = document.getElementById('acc-badge-' + code);
        dr.style.display = openAll ? 'table-row' : 'none';
        if (summaryRow) {{
          if (openAll) summaryRow.classList.add('active');
          else summaryRow.classList.remove('active');
        }}
        if (arrowEl) arrowEl.textContent = openAll ? '▼' : '▶';
        if (badgeEl) badgeEl.textContent = openAll ? '목록 닫기' : '분류 목록 보기';
      }});
      if (!openAll) {{
        activeLedgerAccountFilter = '';
        applyMainLedgerRowVisibility();
      }}
      refreshCtrlFIfOpen();
    }}
    function focusAccountSummary(accCode) {{
      const detailRow = document.getElementById('acc-detail-' + accCode);
      const summaryRow = document.getElementById('acc-row-' + accCode);
      if (detailRow && (detailRow.style.display === 'none' || !detailRow.style.display)) {{
        toggleAccountDetail(accCode);
      }} else {{
        activeLedgerAccountFilter = String(accCode);
        applyMainLedgerRowVisibility();
      }}
      if (summaryRow && summaryRow.scrollIntoView) {{
        summaryRow.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }}
    }}
    function clearLedgerAccountFilter() {{
      activeLedgerAccountFilter = '';
      applyMainLedgerRowVisibility();
      const accEl = document.getElementById('account-filter');
      if (accEl && accEl.value !== 'ALL') {{
        accEl.value = 'ALL';
        applyFilters();
      }}
    }}
    async function saveAccountListTx(txId) {{
      const memoInput = document.getElementById('acc-list-memo-' + txId);
      const accSelect = document.getElementById('acc-list-code-' + txId);
      const accVal = accSelect && accSelect.value ? accSelect.value : '';
      const memoVal = memoInput && memoInput.value ? memoInput.value.trim() : '';
      if (accVal === '813' && !memoVal) {{
        window.alert(
          '기업업무추진비(813 접대비)는 거래처·참석자 소명 입력이 필수입니다.\\n'
          + '적요란에 참석자명을 입력한 뒤 저장해 주세요.'
        );
        if (memoInput) memoInput.focus();
        return;
      }}
      const bodyObj = {{}};
      if (memoInput) {{
        bodyObj.counterparty_info = memoInput.value;
      }}
      if (accVal) {{
        bodyObj.account_code = accVal;
      }}
      await runTrackedAction({{
        title: '⏳ 전표 계정·적요 저장 진행 중...',
        stepLabel: '전표 #' + txId + ' 변경사항 반영',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/' + txId, {{
            method: 'PATCH',
            headers: API_HEADERS,
            body: JSON.stringify(bodyObj)
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 전표 저장 완료',
        doneSubtitle: '전표 #' + txId + ' 계정과목 및 적요가 원장에 반영되었습니다.',
        buildSummary: function() {{
          return '반영 전표: <strong>#' + txId + '</strong>'
            + (accVal ? ' · 계정코드: <strong>' + escapeUploadHtml(accVal) + '</strong>' : '');
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    function selectQuarterRange(val) {{
      if (!val || !val.includes('|')) return;
      const parts = val.split('|');
      document.getElementById('start-date').value = parts[0];
      document.getElementById('end-date').value = parts[1];
      applyFilters();
    }}
    function shiftQuarter(delta) {{
      const curStart = document.getElementById('start-date').value || '';
      const pad = (n) => String(n).padStart(2, '0');
      let y = new Date().getFullYear();
      let m = new Date().getMonth() + 1;
      if (curStart.length >= 7) {{
        const py = parseInt(curStart.slice(0, 4), 10);
        const pm = parseInt(curStart.slice(5, 7), 10);
        if (!isNaN(py) && !isNaN(pm)) {{
          y = py;
          m = pm;
        }}
      }}
      const curQIndex = Math.floor((m - 1) / 3);
      const targetStart = new Date(y, (curQIndex + delta) * 3, 1);
      const ty = targetStart.getFullYear();
      const tsMonth = targetStart.getMonth() + 1;
      const teMonth = tsMonth + 2;
      const lastDay = new Date(ty, teMonth, 0).getDate();
      document.getElementById('start-date').value = ty + '-' + pad(tsMonth) + '-01';
      document.getElementById('end-date').value = ty + '-' + pad(teMonth) + '-' + pad(lastDay);
      applyFilters();
    }}
    function selectMonthRange(val) {{
      if (!val || !val.includes('|')) return;
      const parts = val.split('|');
      document.getElementById('start-date').value = parts[0];
      document.getElementById('end-date').value = parts[1];
      applyFilters();
    }}
    function shiftMonth(delta) {{
      const curStart = document.getElementById('start-date').value || '';
      const pad = (n) => String(n).padStart(2, '0');
      let y = new Date().getFullYear();
      let m = new Date().getMonth() + 1;
      if (curStart.length >= 7) {{
        const py = parseInt(curStart.slice(0, 4), 10);
        const pm = parseInt(curStart.slice(5, 7), 10);
        if (!isNaN(py) && !isNaN(pm)) {{
          y = py;
          m = pm;
        }}
      }}
      const target = new Date(y, m - 1 + delta, 1);
      const ty = target.getFullYear();
      const tm = target.getMonth() + 1;
      const lastDay = new Date(ty, tm, 0).getDate();
      document.getElementById('start-date').value = ty + '-' + pad(tm) + '-01';
      document.getElementById('end-date').value = ty + '-' + pad(tm) + '-' + pad(lastDay);
      applyFilters();
    }}
    function setQuickRange(mode) {{
      const now = new Date();
      const pad = (n) => String(n).padStart(2, '0');
      const y = now.getFullYear();
      const m = now.getMonth() + 1;
      const lastDay = new Date(y, m, 0).getDate();
      let s = MIN_TX_DATE;
      let e = MAX_TX_DATE;
      if (mode === 'THIS_MONTH') {{
        s = y + '-' + pad(m) + '-01';
        e = y + '-' + pad(m) + '-' + pad(lastDay);
      }} else if (mode === 'LAST_MONTH') {{
        const prev = new Date(y, m - 2, 1);
        const py = prev.getFullYear();
        const pm = prev.getMonth() + 1;
        const pLast = new Date(py, pm, 0).getDate();
        s = py + '-' + pad(pm) + '-01';
        e = py + '-' + pad(pm) + '-' + pad(pLast);
      }} else if (mode === 'THIS_QUARTER') {{
        const q = Math.floor((m - 1) / 3) + 1;
        const qsMonth = (q - 1) * 3 + 1;
        const qeMonth = q * 3;
        const qLast = new Date(y, qeMonth, 0).getDate();
        s = y + '-' + pad(qsMonth) + '-01';
        e = y + '-' + pad(qeMonth) + '-' + pad(qLast);
      }} else if (mode === 'LAST_QUARTER') {{
        const curQ = Math.floor((m - 1) / 3);
        const prevQStart = new Date(y, (curQ - 1) * 3, 1);
        const pqy = prevQStart.getFullYear();
        const pqStartM = prevQStart.getMonth() + 1;
        const pqEndM = pqStartM + 2;
        const pqLast = new Date(pqy, pqEndM, 0).getDate();
        s = pqy + '-' + pad(pqStartM) + '-01';
        e = pqy + '-' + pad(pqEndM) + '-' + pad(pqLast);
      }} else if (mode === '3M') {{
        const d3 = new Date(y, m - 3, 1);
        s = d3.getFullYear() + '-' + pad(d3.getMonth() + 1) + '-01';
        e = y + '-' + pad(m) + '-' + pad(lastDay);
      }} else if (mode === 'THIS_YEAR') {{
        s = y + '-01-01';
        e = y + '-12-31';
      }}
      document.getElementById('start-date').value = s;
      document.getElementById('end-date').value = e;
      applyFilters();
    }}
    async function saveTxMemo(txId) {{
      const memoInput = document.getElementById('memo-' + txId);
      const accSelect = document.getElementById('acc-' + txId);
      if (!memoInput) return;
      const accVal = accSelect && accSelect.value ? accSelect.value : '';
      const memoVal = memoInput.value ? memoInput.value.trim() : '';
      if (accVal === '999' && !memoVal) {{
        window.alert('먼저 저장할 계정과목(예: 501 원재료비, 811 복리후생비 등)을 선택해 주세요.');
        if (accSelect) accSelect.focus();
        return;
      }}
      if (accVal === '813' && !memoVal) {{
        window.alert(
          '기업업무추진비(813 접대비)는 거래처·참석자 소명 입력이 필수입니다.\\n'
          + '[품목 / 참석자 소명] 칸에 참석자명을 입력한 뒤 저장해 주세요.'
        );
        memoInput.focus();
        return;
      }}
      const bodyObj = {{ counterparty_info: memoInput.value }};
      if (accVal) {{
        bodyObj.account_code = accVal;
      }}
      await runTrackedAction({{
        title: '⏳ 전표 계정·품목 소명 저장 진행 중...',
        stepLabel: '전표 #' + txId + ' 소명 및 계정 반영',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/' + txId, {{
            method: 'PATCH',
            headers: API_HEADERS,
            body: JSON.stringify(bodyObj)
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 전표 저장 완료',
        doneSubtitle: '전표 #' + txId + ' 계정과목·적요가 원장에 반영되었습니다.',
        buildSummary: function() {{
          return '반영 전표: <strong>#' + txId + '</strong>'
            + (accVal ? ' · 계정코드: <strong>' + escapeUploadHtml(accVal) + '</strong>' : '');
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    async function excludeTxPersonal(txId) {{
      const memoInput = document.getElementById('memo-' + txId);
      const customMemo = memoInput ? String(memoInput.value || '').trim() : '';
      await runTrackedAction({{
        title: '⏳ 경비제외(900) 전환 처리 진행 중...',
        stepLabel: '전표 #' + txId + ' 경비 제외 반영',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/' + txId, {{
            method: 'PATCH',
            headers: API_HEADERS,
            body: JSON.stringify({{
              account_code: '900',
              counterparty_info: customMemo || null,
              apply_to_same_merchant: false
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 경비제외(900) 처리 완료',
        doneSubtitle: '전표 #' + txId + ' 건이 인정 경비에서 제외되었습니다.',
        buildSummary: function() {{
          return '전표 <strong>#' + txId + '</strong> → 계정코드 <strong>900 (경비제외)</strong>';
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    function getSelectedPendingCheckboxes() {{
      return Array.from(document.querySelectorAll('.pending-row-chk')).filter((el) => {{
        const tr = el.closest('tr');
        return el.checked && (!tr || tr.style.display !== 'none');
      }});
    }}
    function updatePendingBulkBar() {{
      const selected = getSelectedPendingCheckboxes();
      let sum = 0;
      selected.forEach((el) => {{
        sum += parseInt(el.getAttribute('data-amount') || '0', 10) || 0;
      }});
      const lbl = document.getElementById('pending-bulk-count');
      if (lbl) {{
        lbl.textContent = '선택 ' + selected.length + '건 · 합계 ' + sum.toLocaleString('ko-KR') + '원';
      }}
    }}
    function toggleSelectAllPending(checked) {{
      document.querySelectorAll('.pending-row-chk').forEach((el) => {{
        const tr = el.closest('tr');
        if (!tr || tr.style.display !== 'none') {{
          el.checked = Boolean(checked);
        }}
      }});
      updatePendingBulkBar();
    }}
    async function bulkApplySelectedPending() {{
      const selected = getSelectedPendingCheckboxes();
      if (selected.length === 0) {{
        window.alert('먼저 일괄 변경할 전표 체크박스를 선택해 주세요.');
        return;
      }}
      const accEl = document.getElementById('bulk-acc-select');
      const memoEl = document.getElementById('bulk-memo-input');
      const accCode = accEl ? accEl.value : '900';
      const memoTxt = memoEl ? String(memoEl.value || '').trim() : '';
      if (accCode === '813' && !memoTxt) {{
        window.alert(
          '기업업무추진비(813 접대비) 일괄 저장 시에는 [일괄 적요 입력] 칸에 거래처·참석자를 입력해 주세요.'
        );
        if (memoEl) memoEl.focus();
        return;
      }}
      const txIds = selected.map((el) => parseInt(el.value, 10)).filter((n) => n > 0);
      await runTrackedAction({{
        title: '⏳ 선택 전표 일괄 분류·저장 진행 중...',
        stepLabel: '선택 전표 ' + txIds.length + '건 계정(' + accCode + ') 반영',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/bulk-update', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              tx_ids: txIds,
              account_code: accCode,
              counterparty_info: memoTxt || null,
              apply_to_same_merchant: false
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 선택 전표 일괄 저장 완료',
        doneSubtitle: '총 ' + txIds.length + '건의 전표 분류가 일괄 반영되었습니다.',
        buildSummary: function(data) {{
          return '반영 건수: <strong>' + Number(data.updated_count || txIds.length)
            + '건</strong> · 계정코드: <strong>' + escapeUploadHtml(accCode) + '</strong>';
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    async function bulkExcludeSelectedPending() {{
      const selected = getSelectedPendingCheckboxes();
      if (selected.length === 0) {{
        window.alert('먼저 경비 제외(900)로 처리할 전표를 선택해 주세요.');
        return;
      }}
      const memoEl = document.getElementById('bulk-memo-input');
      const memoTxt = memoEl ? String(memoEl.value || '').trim() : '';
      const txIds = selected.map((el) => parseInt(el.value, 10)).filter((n) => n > 0);
      await runTrackedAction({{
        title: '⏳ 선택 전표 일괄 경비제외(900) 처리 진행 중...',
        stepLabel: '선택 전표 ' + txIds.length + '건 경비제외 전환',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/bulk-update', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              tx_ids: txIds,
              account_code: '900',
              counterparty_info: memoTxt || null,
              apply_to_same_merchant: false
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 선택 전표 일괄 경비제외 완료',
        doneSubtitle: '총 ' + txIds.length + '건이 경비제외(900)로 처리되었습니다.',
        buildSummary: function(data) {{
          return '경비제외 반영: <strong>' + Number(data.updated_count || txIds.length) + '건</strong>';
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    async function bulkDeleteSelectedPending() {{
      const selected = getSelectedPendingCheckboxes();
      if (selected.length === 0) {{
        window.alert('삭제할 전표를 먼저 선택해 주세요.');
        return;
      }}
      const txIds = selected.map((el) => parseInt(el.value, 10)).filter((n) => n > 0);
      const msg = '선택한 ' + txIds.length + '건의 전표를 원장에서 영구 삭제하시겠습니까?\\n'
        + '(실제 카드 개인지출은 삭제 대신 [경비제외(900)] 처리를 권장합니다.)';
      if (!window.confirm(msg)) {{
        return;
      }}
      await runTrackedAction({{
        title: '⏳ 선택 전표 일괄 삭제 진행 중...',
        stepLabel: '전표 ' + txIds.length + '건 원장 삭제',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/bulk-delete', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{ tx_ids: txIds }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 선택 전표 삭제 완료',
        doneSubtitle: '선택한 ' + txIds.length + '건의 전표가 삭제되었습니다.',
        buildSummary: function(data) {{
          return '삭제 건수: <strong>' + Number(data.deleted_count || txIds.length) + '건</strong>';
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    async function deleteSingleTx(txId) {{
      const msg = '전표 #' + txId + ' 건을 원장에서 삭제하시겠습니까?\\n'
        + '(테스트/중복 데이터만 삭제하고, 실제 카드 사적사용은 900 경비제외를 선택하세요.)';
      if (!window.confirm(msg)) {{
        return;
      }}
      await runTrackedAction({{
        title: '⏳ 전표 삭제 진행 중...',
        stepLabel: '전표 #' + txId + ' 삭제 처리',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/' + txId, {{
            method: 'DELETE',
            headers: API_HEADERS
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 전표 삭제 완료',
        doneSubtitle: '전표 #' + txId + ' 건이 원장에서 삭제되었습니다.',
        buildSummary: function() {{
          return '삭제 완료 전표: <strong>#' + txId + '</strong>';
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    async function importPhoneSms() {{
      await runTrackedAction({{
        title: '⏳ USB 휴대폰 문자 수집 및 원장 반영 진행 중...',
        stepLabel: 'ADB 연결 확인 및 등록 카드 결제 문자 파싱 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/system/import-phone-sms', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{ limit: 1500 }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ USB 휴대폰 문자 가져오기 완료',
        doneSubtitle: ACTIVE_COMPANY_NAME + ' 원장에 휴대폰 결제 문자 수집 결과가 반영되었습니다.',
        buildSummary: function(data) {{
          return '스캔 문자: <strong>' + Number(data.scanned_messages || data.total_scanned || 0)
            + '건</strong> · 신규 반영 전표: <strong>'
            + Number(data.imported_count || data.created_count || 0) + '건</strong>';
        }},
        onConfirm: function() {{ window.location.href = DASHBOARD_BASE_PATH + '?year_month=ALL'; }}
      }});
    }}
    async function reapplyRules() {{
      await runTrackedAction({{
        title: '⏳ 스마트 자동분류 규칙 일괄 적용 진행 중...',
        stepLabel: ACTIVE_COMPANY_NAME + ' 전표 자동분류 · 취소(-금액) 상계 및 세무 규칙 매칭 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/system/reapply-rules', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{}})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 스마트 자동분류 실행 완료',
        doneSubtitle: ACTIVE_COMPANY_NAME + ' 원장의 미분류·가맹점 규칙 및 취소(-금액) 상계 정리가 완료되었습니다.',
        buildSummary: function(data) {{
          const cancelNote = Number(data.cancel_processed_count || 0) > 0
            ? (' · 취소(-금액) 자동처리: <strong>' + Number(data.cancel_processed_count) + '건</strong>')
            : '';
          return '검사 전표: <strong>' + Number(data.scanned_count || data.total_scanned || 0) + '건</strong>'
            + ' · 자동 분류 갱신: <strong>' + Number(data.updated_count || 0) + '건</strong>'
            + cancelNote;
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    function autoProcessCanceledFromPendingBar() {{
      const sel = document.getElementById('cancel-fallback-policy-select');
      const policy = sel ? String(sel.value || 'auto_offset') : 'auto_offset';
      autoProcessCanceledTransactions(policy);
    }}
    async function autoProcessCanceledTransactions(policyOverride) {{
      const resolvedPolicy = String(policyOverride || 'auto_offset').trim() || 'auto_offset';
      await runTrackedAction({{
        title: '⏳ 취소·환불 카드 내역(- 금액) 자동 매칭 진행 중...',
        stepLabel: ACTIVE_COMPANY_NAME + ' 음수(- 금액) 취소 전표 원거래 추적 및 계정·부가세 상계 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/transactions/auto-process-cancellations', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              unmatched_fallback_policy: resolvedPolicy,
              force_resync: false
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 취소·환불 카드 내역(- 금액) 자동 처리 완료',
        doneSubtitle: ACTIVE_COMPANY_NAME + ' 원장의 음수(- 금액) 취소 카드 내역이 원거래와 자동 상계 처리되었습니다.',
        buildSummary: function(data) {{
          const tiers = data.tier_breakdown || {{}};
          const exactCnt = Number(tiers.EXACT_APPROVAL_NO || 0) + Number(tiers.EXACT_SINGLE_OFFSET || 0);
          const splitCnt = Number(tiers.SPLIT_GROUP_OFFSET || 0);
          const partCnt = Number(tiers.PARTIAL_REFUND_OFFSET || 0);
          const soloCnt = Number(tiers.STANDALONE_CANCEL_FALLBACK || 0);
          const pairedPos = Number(data.paired_positive_count || 0);
          const syncedCnt = Number(data.synced_existing_links_count || 0);
          return '전체 취소(-금액) 내역: <strong>' + Number(data.scanned_negative_count || 0) + '건</strong>'
            + ' · 자동 분류·상계 완료: <strong>' + Number(data.processed_negative_count || 0) + '건</strong>'
            + (pairedPos > 0 ? (' (미분류 원거래 동반정리 <strong>' + pairedPos + '건</strong>)') : '')
            + (syncedCnt > 0 ? (' · 기존 연결 동기화 <strong>' + syncedCnt + '건</strong>') : '')
            + '<br/>세부 유형: 1:1 전액취소 <strong>' + exactCnt + '건</strong> · '
            + '다건 분할합산 <strong>' + splitCnt + '건</strong> · '
            + '부분취소 차감 <strong>' + partCnt + '건</strong> · '
            + '단독취소 처리 <strong>' + soloCnt + '건</strong>';
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    async function generateElectronicSlips() {{
      await runTrackedAction({{
        title: '⏳ 전자 매출전표 일괄 생성 진행 중...',
        stepLabel: ACTIVE_COMPANY_NAME + ' 카드 승인 전표 이미지·증빙 생성 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/scraper/generate-slips', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{ force_regenerate: false }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 전자 매출전표 일괄 생성 완료',
        doneSubtitle: ACTIVE_COMPANY_NAME + ' 원장의 전자 매출전표 발급 및 보관이 완료되었습니다.',
        buildSummary: function(data) {{
          return '생성된 전자 매출전표: <strong>' + Number(data.generated_slips_count || 0) + '건</strong>';
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    let uploadModalState = 'idle';
    let uploadModalAfterConfirm = null;

    function escapeUploadHtml(raw) {{
      return String(raw || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }}

    function extractUploadErrorMessage(data, statusCode) {{
      if (data && data.detail) {{
        if (typeof data.detail === 'string') return data.detail;
        if (data.detail.message) return String(data.detail.message);
        return JSON.stringify(data.detail);
      }}
      return 'HTTP ' + statusCode;
    }}

    function readFileAsBase64(file) {{
      return new Promise(function(resolve, reject) {{
        const reader = new FileReader();
        reader.onload = function(ev) {{
          const dataUrl = String((ev && ev.target && ev.target.result) || '');
          const b64 = dataUrl.includes(',') ? dataUrl.split(',')[1] : dataUrl;
          resolve(b64);
        }};
        reader.onerror = function() {{
          reject(new Error('파일 읽기 오류: ' + (file && file.name ? file.name : 'unknown')));
        }};
        reader.readAsDataURL(file);
      }});
    }}

    function openUploadLoadingModal(titleText, totalCount) {{
      uploadModalState = 'loading';
      uploadModalAfterConfirm = null;
      if (document.activeElement && typeof document.activeElement.blur === 'function') {{
        document.activeElement.blur();
      }}
      document.body.classList.add('upload-busy', 'upload-modal-lock');
      const bd = document.getElementById('upload-status-modal-backdrop');
      const sp = document.getElementById('upload-status-spinner');
      const ic = document.getElementById('upload-status-done-icon');
      const ttl = document.getElementById('upload-status-title');
      const sub = document.getElementById('upload-status-subtitle');
      const bar = document.getElementById('upload-progress-bar');
      const lbl = document.getElementById('upload-progress-label');
      const pct = document.getElementById('upload-progress-percent');
      const sumBox = document.getElementById('upload-summary-box');
      const extraBox = document.getElementById('upload-extra-actions');
      const logBox = document.getElementById('upload-file-log');
      const ftr = document.getElementById('upload-status-footer');
      if (sp) sp.style.display = 'block';
      if (ic) ic.style.display = 'none';
      if (ttl) ttl.textContent = titleText || '업로드 실행 중 (로딩 중...)';
      if (sub) {{
        sub.textContent = '완료될 때까지 다른 기능을 클릭할 수 없습니다. 잠시만 기다려 주세요.';
      }}
      if (bar) bar.style.width = '0%';
      if (lbl) lbl.textContent = '총 ' + totalCount + '개 작업 준비 중...';
      if (pct) pct.textContent = '0%';
      if (sumBox) {{
        sumBox.style.display = 'none';
        sumBox.innerHTML = '';
      }}
      if (extraBox) {{
        extraBox.style.display = 'none';
        extraBox.innerHTML = '';
      }}
      if (logBox) {{
        logBox.style.display = 'none';
        logBox.innerHTML = '';
      }}
      if (ftr) ftr.style.display = 'none';
      if (bd) bd.classList.add('open', 'busy');
    }}

    function updateUploadLoadingProgress(currentIndex, totalCount, fileName, completedCurrent) {{
      const bar = document.getElementById('upload-progress-bar');
      const lbl = document.getElementById('upload-progress-label');
      const pct = document.getElementById('upload-progress-percent');
      const safeTotal = Math.max(1, Number(totalCount || 1));
      const doneUnits = completedCurrent ? currentIndex : Math.max(0, currentIndex - 0.35);
      const percent = Math.min(100, Math.max(0, Math.round((doneUnits / safeTotal) * 100)));
      if (bar) bar.style.width = percent + '%';
      if (pct) pct.textContent = percent + '%';
      if (lbl) {{
        const prefix = '(' + currentIndex + ' / ' + safeTotal + ') ';
        lbl.textContent = prefix + (completedCurrent ? '처리 완료: ' : '진행 중: ') + (fileName || '');
      }}
    }}

    function appendUploadFileLog(lineHtml) {{
      const logBox = document.getElementById('upload-file-log');
      if (!logBox) return;
      logBox.style.display = 'block';
      const row = document.createElement('div');
      row.innerHTML = lineHtml;
      logBox.appendChild(row);
      logBox.scrollTop = logBox.scrollHeight;
    }}

    function showUploadCompletionModal(opts) {{
      uploadModalState = 'done';
      uploadModalAfterConfirm = (opts && typeof opts.onConfirm === 'function') ? opts.onConfirm : null;
      document.body.classList.remove('upload-busy');
      document.body.classList.add('upload-modal-lock');
      const bd = document.getElementById('upload-status-modal-backdrop');
      const sp = document.getElementById('upload-status-spinner');
      const ic = document.getElementById('upload-status-done-icon');
      const ttl = document.getElementById('upload-status-title');
      const sub = document.getElementById('upload-status-subtitle');
      const bar = document.getElementById('upload-progress-bar');
      const lbl = document.getElementById('upload-progress-label');
      const pct = document.getElementById('upload-progress-percent');
      const sumBox = document.getElementById('upload-summary-box');
      const extraBox = document.getElementById('upload-extra-actions');
      const ftr = document.getElementById('upload-status-footer');
      const btn = document.getElementById('upload-status-confirm-btn');
      if (bd) {{
        bd.classList.remove('busy');
        bd.classList.add('open');
      }}
      if (sp) sp.style.display = 'none';
      if (ic) {{
        ic.textContent = (opts && opts.icon) || '✅';
        ic.style.display = 'block';
      }}
      if (ttl) ttl.textContent = (opts && opts.title) || '업로드 실행 완료';
      if (sub) sub.textContent = (opts && opts.subtitle) || '처리가 완료되었습니다.';
      if (bar) bar.style.width = '100%';
      if (pct) pct.textContent = '100%';
      if (lbl) lbl.textContent = (opts && opts.progressDoneText) || '모든 처리 완료';
      if (sumBox && opts && opts.summaryHtml) {{
        sumBox.style.background = opts.boxBg || '#f0fdf4';
        sumBox.style.borderColor = opts.boxBorder || '#86efac';
        sumBox.innerHTML = opts.summaryHtml;
        sumBox.style.display = 'block';
      }}
      if (extraBox) {{
        if (opts && opts.extraActionsHtml) {{
          extraBox.innerHTML = opts.extraActionsHtml;
          extraBox.style.display = 'flex';
        }} else {{
          extraBox.innerHTML = '';
          extraBox.style.display = 'none';
        }}
      }}
      if (ftr) ftr.style.display = 'flex';
      if (btn) {{
        setTimeout(function() {{ btn.focus(); }}, 30);
      }}
    }}

    function confirmUploadStatusModal() {{
      if (uploadModalState === 'loading') return;
      const cb = uploadModalAfterConfirm;
      uploadModalState = 'idle';
      uploadModalAfterConfirm = null;
      document.body.classList.remove('upload-busy', 'upload-modal-lock');
      const bd = document.getElementById('upload-status-modal-backdrop');
      if (bd) bd.classList.remove('open', 'busy');
      if (typeof cb === 'function') {{
        cb();
      }}
    }}

    async function runTrackedAction(opts) {{
      if (uploadModalState === 'loading') return null;
      const titleText = (opts && opts.title) || '⏳ 기능 실행 중 (로딩 중...)';
      const stepLabel = (opts && opts.stepLabel) || '요청 처리 중...';
      openUploadLoadingModal(titleText, 1);
      updateUploadLoadingProgress(1, 1, stepLabel, false);
      try {{
        const result = await opts.runFn();
        updateUploadLoadingProgress(1, 1, stepLabel, true);
        const summaryHtml = (opts && typeof opts.buildSummary === 'function')
          ? opts.buildSummary(result)
          : ((opts && opts.summaryHtml) || '요청한 작업이 정상적으로 완료되었습니다.');
        const extraHtml = (opts && typeof opts.buildExtraActions === 'function')
          ? opts.buildExtraActions(result)
          : ((opts && opts.extraActionsHtml) || '');
        showUploadCompletionModal({{
          icon: (opts && opts.doneIcon) || '✅',
          title: (opts && opts.doneTitle) || '✅ 작업 실행 완료',
          subtitle: (opts && opts.doneSubtitle) || '요청한 작업이 정상적으로 완료되었습니다.',
          summaryHtml: summaryHtml,
          extraActionsHtml: extraHtml,
          boxBg: '#f0fdf4',
          boxBorder: '#86efac',
          onConfirm: (opts && typeof opts.onConfirm === 'function') ? opts.onConfirm : null
        }});
        return result;
      }} catch (err) {{
        const errMsg = (err && err.message) ? err.message : String(err);
        showUploadCompletionModal({{
          icon: '❌',
          title: (opts && opts.errorTitle) || '❌ 작업 실행 실패',
          subtitle: '처리 중 오류가 발생했습니다. 아래 상세 내용을 확인해 주세요.',
          summaryHtml: '오류 상세: <strong>' + escapeUploadHtml(errMsg) + '</strong>',
          boxBg: '#fef2f2',
          boxBorder: '#fca5a5',
          onConfirm: null
        }});
        return null;
      }}
    }}

    function detectPortalFromFileName(fileName, explicitPortal) {{
      const normExplicit = String(explicitPortal || '').trim().toUpperCase();
      const aliasMap = {{
        'WOORI_CARD': 'WOORI',
        'KB_CARD': 'KB',
        'SHINHAN_CARD': 'SHINHAN',
        'SAMSUNG_CARD': 'SAMSUNG',
        'HYUNDAI_CARD': 'HYUNDAI',
        'LOTTE_CARD': 'LOTTE',
        'HANA_CARD': 'HANA',
        'CREFIA': 'CARDSALES'
      }};
      if (normExplicit && normExplicit !== 'HOMETAX') {{
        return aliasMap[normExplicit] || normExplicit;
      }}
      const fName = String(fileName || '').toLowerCase();
      if (fName.includes('coupang') || fName.includes('쿠팡')) return 'COUPANG';
      if (fName.includes('naver') || fName.includes('네이버')) return 'NAVERPAY';
      if (fName.includes('woori') || fName.includes('우리')) return 'WOORI';
      if (fName.includes('kb') || fName.includes('국민')) return 'KB';
      if (fName.includes('shinhan') || fName.includes('신한')) return 'SHINHAN';
      if (fName.includes('samsung') || fName.includes('삼성')) return 'SAMSUNG';
      if (fName.includes('hyundai') || fName.includes('현대')) return 'HYUNDAI';
      if (fName.includes('lotte') || fName.includes('롯데')) return 'LOTTE';
      if (fName.includes('hana') || fName.includes('하나')) return 'HANA';
      return 'HOMETAX';
    }}

    async function runBatchStatementIngest(files, explicitPortal) {{
      if (!files || !files.length || uploadModalState === 'loading') return;
      const total = files.length;
      openUploadLoadingModal('카드 전표·명세서 업로드 실행 중 (로딩 중...)', total);
      let successFiles = 0;
      let failedFiles = 0;
      let totalScrapedRows = 0;
      let totalSkippedPersonal = 0;
      let totalMatchedOrders = 0;
      let totalCreatedOrders = 0;
      let totalGeneratedSlips = 0;
      let lastFileFailed = false;

      for (let i = 0; i < total; i++) {{
        const file = files[i];
        const isLast = (i === total - 1);
        updateUploadLoadingProgress(i + 1, total, file.name, false);
        try {{
          const b64 = await readFileAsBase64(file);
          const portal = detectPortalFromFileName(file.name, explicitPortal);
          const res = await fetch('/api/v1/scraper/ingest', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              portal: portal,
              content_b64: b64,
              auto_generate_slips: isLast
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          successFiles += 1;
          lastFileFailed = false;
          totalGeneratedSlips += Number(data.generated_slips_count || 0);
          if (data.mode === 'ECOMMERCE_ORDER') {{
            const mCnt = Number(data.matched_orders || 0);
            const cCnt = Number(data.created_orders || 0);
            totalMatchedOrders += mCnt;
            totalCreatedOrders += cCnt;
            appendUploadFileLog(
              '✔ <strong>' + escapeUploadHtml(file.name) + '</strong> — 주문 매칭 '
              + mCnt + '건' + (cCnt > 0 ? ' (신규 ' + cCnt + '건)' : '')
            );
          }} else {{
            const rCnt = Number(data.scraped_rows_count || 0);
            const sCnt = Number(data.skipped_personal_count || 0);
            totalScrapedRows += rCnt;
            totalSkippedPersonal += sCnt;
            appendUploadFileLog(
              '✔ <strong>' + escapeUploadHtml(file.name) + '</strong> — 전표 '
              + rCnt + '건 반영' + (sCnt > 0 ? ' (개인카드 제외 ' + sCnt + '건)' : '')
            );
          }}
        }} catch (err) {{
          failedFiles += 1;
          lastFileFailed = true;
          appendUploadFileLog(
            '<span style="color:#b91c1c;">✖ <strong>' + escapeUploadHtml(file.name)
            + '</strong> — 실패 (' + escapeUploadHtml(err.message || String(err)) + ')</span>'
          );
        }}
        updateUploadLoadingProgress(i + 1, total, file.name, true);
      }}

      if (total > 1 && successFiles > 0 && lastFileFailed) {{
        try {{
          const slipRes = await fetch('/api/v1/scraper/generate-slips', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{ force_regenerate: false }})
          }});
          const slipData = await slipRes.json().catch(() => ({{}}));
          totalGeneratedSlips += Number(slipData.generated_slips_count || 0);
        }} catch (e) {{}}
      }}

      const summaryLines = [
        '처리 파일: 총 <strong>' + total + '개</strong> (성공 ' + successFiles + '개 / 실패 ' + failedFiles + '개)'
      ];
      if (totalScrapedRows > 0 || totalMatchedOrders === 0) {{
        summaryLines.push('반영된 카드 전표: 총 <strong>' + totalScrapedRows + '건</strong>');
      }}
      if (totalMatchedOrders > 0 || totalCreatedOrders > 0) {{
        summaryLines.push(
          '주문 내역 매칭: <strong>' + totalMatchedOrders + '건</strong>'
          + (totalCreatedOrders > 0 ? ' (신규 ' + totalCreatedOrders + '건)' : '')
        );
      }}
      if (totalSkippedPersonal > 0) {{
        summaryLines.push('개인카드 자동 제외: ' + totalSkippedPersonal + '건');
      }}
      if (totalGeneratedSlips > 0) {{
        summaryLines.push('전자 매출전표 생성: ' + totalGeneratedSlips + '건');
      }}

      const allOk = (failedFiles === 0 && successFiles > 0);
      const partialOk = (failedFiles > 0 && successFiles > 0);
      showUploadCompletionModal({{
        icon: allOk ? '✅' : (partialOk ? '⚠️' : '❌'),
        title: allOk ? '업로드 실행 완료' : (partialOk ? '업로드 완료 (일부 파일 확인 필요)' : '업로드 실패'),
        subtitle: allOk
          ? ('선택한 ' + total + '개 파일의 일괄 업로드 및 원장 반영이 완료되었습니다.')
          : (partialOk
              ? ('총 ' + total + '개 파일 중 ' + successFiles + '개 성공, ' + failedFiles + '개 실패했습니다.')
              : '선택한 파일을 처리하지 못했습니다. 파일 형식을 확인해 주세요.'),
        summaryHtml: summaryLines.join('<br/>'),
        boxBg: allOk ? '#f0fdf4' : (partialOk ? '#fffbeb' : '#fef2f2'),
        boxBorder: allOk ? '#86efac' : (partialOk ? '#fcd34d' : '#fca5a5'),
        onConfirm: successFiles > 0
          ? function() {{ window.location.href = DASHBOARD_BASE_PATH + '?year_month=ALL'; }}
          : null
      }});
    }}

    async function uploadReceiptFile(inputEl) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length || uploadModalState === 'loading') return;
      const total = files.length;
      openUploadLoadingModal('영수증(OCR) 업로드 실행 중 (로딩 중...)', total);
      let successFiles = 0;
      let duplicateFiles = 0;
      let failedFiles = 0;

      for (let i = 0; i < total; i++) {{
        const file = files[i];
        updateUploadLoadingProgress(i + 1, total, file.name, false);
        try {{
          const b64 = await readFileAsBase64(file);
          const res = await fetch('/api/v1/receipts/upload', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              file_name: file.name,
              file_content_b64: b64,
              source_channel: 'WEB_UPLOAD'
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (res.status === 409) {{
            duplicateFiles += 1;
            appendUploadFileLog(
              'ℹ️ <strong>' + escapeUploadHtml(file.name) + '</strong> — 이미 등록된 중복 영수증 건너뜀'
            );
          }} else if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }} else if (data.requires_manual_link) {{
            successFiles += 1;
            appendUploadFileLog(
              '⏳ <strong>' + escapeUploadHtml(file.name)
              + '</strong> — 사진 안전 보관 완료 (0원 더미 생성 차단 · 모바일 앱에서 수동 금액/전표 확정 가능)'
            );
          }} else {{
            successFiles += 1;
            appendUploadFileLog(
              '✔ <strong>' + escapeUploadHtml(file.name) + '</strong> — OCR 분석 및 원장 연결 완료'
            );
          }}
        }} catch (err) {{
          failedFiles += 1;
          appendUploadFileLog(
            '<span style="color:#b91c1c;">✖ <strong>' + escapeUploadHtml(file.name)
            + '</strong> — 실패 (' + escapeUploadHtml(err.message || String(err)) + ')</span>'
          );
        }}
        updateUploadLoadingProgress(i + 1, total, file.name, true);
      }}

      const hasError = failedFiles > 0;
      const summaryLines = [
        '처리 파일: 총 <strong>' + total + '개</strong> (등록 ' + successFiles + '개'
        + (duplicateFiles > 0 ? ' / 중복 제외 ' + duplicateFiles + '개' : '')
        + (failedFiles > 0 ? ' / 실패 ' + failedFiles + '개' : '') + ')'
      ];
      showUploadCompletionModal({{
        icon: !hasError ? '✅' : (successFiles > 0 ? '⚠️' : '❌'),
        title: !hasError ? '업로드 실행 완료' : (successFiles > 0 ? '업로드 완료 (일부 파일 오류)' : '업로드 실패'),
        subtitle: !hasError
          ? ('영수증 ' + total + '개 파일 처리가 완료되었습니다.')
          : ('총 ' + total + '개 중 ' + failedFiles + '개 파일 처리 중 오류가 발생했습니다.'),
        summaryHtml: summaryLines.join('<br/>'),
        boxBg: !hasError ? '#f0fdf4' : (successFiles > 0 ? '#fffbeb' : '#fef2f2'),
        boxBorder: !hasError ? '#86efac' : (successFiles > 0 ? '#fcd34d' : '#fca5a5'),
        onConfirm: successFiles > 0 ? function() {{ window.location.reload(); }} : null
      }});
    }}

    function uploadCsvFile(inputEl) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length) return;
      runBatchStatementIngest(files, 'HOMETAX');
    }}

    function openTaxExportModal(defaultYm) {{
      const bd = document.getElementById('tax-export-modal-backdrop');
      const ymEl = document.getElementById('tax-export-ym');
      if (ymEl && defaultYm) {{
        const cleanYm = String(defaultYm).replace(/\\D/g, '');
        if (cleanYm.length === 6) ymEl.value = cleanYm;
      }}
      if (bd) bd.classList.add('open');
      loadTaxExportHistory();
    }}

    function closeTaxExportModal() {{
      const bd = document.getElementById('tax-export-modal-backdrop');
      if (bd) bd.classList.remove('open');
    }}

    function onTaxExportBackdropClick(ev) {{
      if (ev.target && ev.target.id === 'tax-export-modal-backdrop') {{
        closeTaxExportModal();
      }}
    }}

    function buildAuthenticatedDownloadUrl(rawUrl, dlId) {{
      let u = String(rawUrl || '').trim();
      if (!u) return '';
      if (!/[?&]company=/i.test(u)) {{
        u += (u.includes('?') ? '&' : '?') + 'company=' + encodeURIComponent(ACTIVE_COMPANY_ID);
      }}
      if (DOWNLOAD_AUTH_TOKEN && !/[?&]dl_token=/i.test(u)) {{
        u += (u.includes('?') ? '&' : '?') + 'dl_token=' + encodeURIComponent(DOWNLOAD_AUTH_TOKEN);
      }}
      if (dlId) {{
        u += (u.includes('?') ? '&' : '?') + 'dl_id=' + encodeURIComponent(dlId);
      }}
      return u;
    }}

    function readAndClearDownloadCookie(dlId) {{
      const key = 'sl_dl_' + dlId + '=';
      const parts = String(document.cookie || '').split(';');
      for (let i = 0; i < parts.length; i += 1) {{
        const seg = parts[i].trim();
        if (seg.startsWith(key)) {{
          const rawVal = seg.slice(key.length);
          document.cookie = 'sl_dl_' + dlId + '=; Path=/; Max-Age=0; SameSite=Lax';
          return rawVal;
        }}
      }}
      return null;
    }}

    async function downloadTaxExportFile(url, fallbackFilename) {{
      if (!url || uploadModalState === 'loading') return;
      const extraBox = document.getElementById('upload-extra-actions');
      let preservedBtnsHtml = '';
      if (uploadModalState === 'done' && extraBox && extraBox.innerHTML) {{
        const tmpDiv = document.createElement('div');
        tmpDiv.innerHTML = extraBox.innerHTML;
        tmpDiv.querySelectorAll('.sl-direct-redownload-link').forEach(function(el) {{
          el.remove();
        }});
        preservedBtnsHtml = tmpDiv.innerHTML.trim();
      }}

      const dlId = String(Date.now()) + '_' + Math.random().toString(36).slice(2, 8);
      const directUrl = buildAuthenticatedDownloadUrl(url, '');
      const trackedUrl = buildAuthenticatedDownloadUrl(url, dlId);

      let iframeErrorMsg = '';
      const dlFrame = document.getElementById('sl-download-iframe');
      const onFrameLoad = function() {{
        try {{
          const doc = dlFrame && (dlFrame.contentDocument || (dlFrame.contentWindow && dlFrame.contentWindow.document));
          const bodyTxt = doc && doc.body ? String(doc.body.innerText || doc.body.textContent || '').trim() : '';
          if (bodyTxt) {{
            try {{
              const parsed = JSON.parse(bodyTxt);
              iframeErrorMsg = extractUploadErrorMessage(parsed, 400);
            }} catch (e) {{
              iframeErrorMsg = bodyTxt.slice(0, 200);
            }}
          }}
        }} catch (e) {{}}
      }};
      if (dlFrame) {{
        dlFrame.addEventListener('load', onFrameLoad, {{ once: true }});
      }}

      // Trigger native browser download synchronously inside the active user click gesture
      const a = document.createElement('a');
      a.href = trackedUrl;
      a.target = 'sl-download-iframe';
      a.setAttribute('data-programmatic-download', '1');
      a.style.display = 'none';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);

      await runTrackedAction({{
        title: '⏳ 세무 제출 파일 다운로드 진행 중...',
        stepLabel: (fallbackFilename || '세무 제출 파일') + ' 브라우저 저장 준비 및 수신 중',
        runFn: function() {{
          return new Promise(function(resolve, reject) {{
            const startedAt = Date.now();
            const timer = setInterval(function() {{
              const cookieVal = readAndClearDownloadCookie(dlId);
              if (cookieVal) {{
                clearInterval(timer);
                if (dlFrame) dlFrame.removeEventListener('load', onFrameLoad);
                let decodedCookie = cookieVal;
                if (
                  decodedCookie.length >= 2
                  && decodedCookie.startsWith('"')
                  && decodedCookie.endsWith('"')
                ) {{
                  decodedCookie = decodedCookie.slice(1, -1);
                }}
                const segs = decodedCookie.split('|');
                const sizeBytes = Number(segs[1] || 0);
                let resolvedName = fallbackFilename || 'SoloLedger_export';
                if (segs[2]) {{
                  try {{ resolvedName = decodeURIComponent(segs[2]); }} catch (e) {{}}
                }}
                resolve({{ fileName: resolvedName, sizeBytes: sizeBytes, directUrl: directUrl }});
                return;
              }}
              if (iframeErrorMsg) {{
                clearInterval(timer);
                reject(new Error(iframeErrorMsg));
                return;
              }}
              if (Date.now() - startedAt > 45000) {{
                clearInterval(timer);
                if (dlFrame) dlFrame.removeEventListener('load', onFrameLoad);
                resolve({{
                  fileName: fallbackFilename || 'SoloLedger_export',
                  sizeBytes: 0,
                  directUrl: directUrl
                }});
              }}
            }}, 100);
          }});
        }},
        doneTitle: '✅ 파일 다운로드 완료',
        doneSubtitle: '브라우저 다운로드(Downloads) 폴더로 파일 저장이 시작·완료되었습니다.',
        buildSummary: function(info) {{
          const kb = Number(info.sizeBytes || 0) > 0
            ? (' (' + Math.max(1, Math.round(Number(info.sizeBytes) / 1024)).toLocaleString('ko-KR') + ' KB)')
            : '';
          return '저장 파일명: <strong>' + escapeUploadHtml(info.fileName) + '</strong>' + kb;
        }},
        buildExtraActions: function(info) {{
          const retryLink = '<a class="sl-direct-redownload-link" '
            + 'href="' + escHtml(info.directUrl) + '" target="sl-download-iframe" '
            + 'data-programmatic-download="1" '
            + 'style="display:inline-flex; align-items:center; padding:6px 12px; border-radius:6px; '
            + 'background:#e2e8f0; color:#0f172a; font-size:12px; font-weight:700; text-decoration:none;">'
            + '📥 파일이 보이지 않으면 직접 다시 받기</a>';
          return preservedBtnsHtml ? (preservedBtnsHtml + retryLink) : retryLink;
        }},
        onConfirm: null
      }});
    }}

    function downloadTaxExportBtn(btn) {{
      if (!btn) return;
      downloadTaxExportFile(
        btn.getAttribute('data-dl-url') || '',
        btn.getAttribute('data-dl-name') || ''
      );
    }}

    function renderTaxPackDownloadButtonsHtml(d) {{
      const urls = (d && d.download_urls) || {{}};
      const ym = escHtml(d.year_month || '');
      const zipName = escHtml(d.zip_filename || ('SoloLedger_세무증빙_' + ym + '.zip'));
      const csvName = escHtml(d.csv_filename || ('SoloLedger_기장원장_' + ym + '.csv'));
      const exclName = escHtml(d.excluded_csv_filename || ('SoloLedger_경비제외_가지급금정산_' + ym + '.csv'));
      let btns = '';
      if (urls.zip) {{
        btns += '<button type="button" style="background:#15803d; font-weight:700; padding:6px 12px;" '
          + 'data-dl-url="' + escHtml(urls.zip) + '" data-dl-name="' + zipName + '" '
          + 'onclick="downloadTaxExportBtn(this)">📦 세무증빙 ZIP 따로 다운로드</button>';
      }}
      if (urls.csv) {{
        btns += '<button type="button" style="background:#0284c7; font-weight:700; padding:6px 12px;" '
          + 'data-dl-url="' + escHtml(urls.csv) + '" data-dl-name="' + csvName + '" '
          + 'onclick="downloadTaxExportBtn(this)">📊 기장원장 CSV 따로 다운로드</button>';
      }}
      if (urls.excluded_csv) {{
        btns += '<button type="button" class="secondary" style="font-weight:700; padding:6px 12px;" '
          + 'data-dl-url="' + escHtml(urls.excluded_csv) + '" data-dl-name="' + exclName + '" '
          + 'onclick="downloadTaxExportBtn(this)">🚫 경비제외 CSV 따로 다운로드</button>';
      }}
      return btns;
    }}

    async function loadTaxExportHistory() {{
      const tbody = document.getElementById('tax-export-history-tbody');
      const filterEl = document.getElementById('tax-export-history-filter-ym');
      const stEl = document.getElementById('tax-export-history-status');
      if (!tbody) return;
      const rawYm = filterEl ? String(filterEl.value || '').replace(/\\D/g, '') : '';
      const q = (rawYm.length === 6) ? ('?year_month=' + encodeURIComponent(rawYm)) : '';
      if (stEl) {{
        stEl.style.color = '#1e40af';
        stEl.textContent = '⏳ 생성 이력을 불러오는 중입니다...';
      }}
      try {{
        const res = await fetch('/api/v1/exports/tax-pack/history' + q, {{ headers: API_HEADERS }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) {{
          if (stEl) {{
            stEl.style.color = '#b91c1c';
            stEl.textContent = '❌ 이력 조회 실패: ' + extractUploadErrorMessage(data, res.status);
          }}
          return;
        }}
        const items = Array.isArray(data.items) ? data.items : [];
        if (stEl) {{
          stEl.style.color = '#15803d';
          stEl.textContent = '✅ 이력 조회 완료: [' + (data.company_name || ACTIVE_COMPANY_NAME)
            + '] 총 ' + items.length + '건의 세무 패키지 생성 이력이 확인되었습니다.';
        }}
        if (items.length === 0) {{
          tbody.innerHTML = '<tr><td colspan="8" class="empty">'
            + '아직 생성된 세무사 제출용 패키지가 없습니다. '
            + '위 [세무사 제출용 ZIP + CSV 생성 실행] 버튼을 눌러 생성해 보세요.'
            + '</td></tr>';
          return;
        }}
        let htmlRows = '';
        items.forEach((it) => {{
          const urls = it.download_urls || {{}};
          const runTag = it.is_legacy
            ? '<span class="badge warn">기존보관</span>'
            : ('<strong>#' + Number(it.export_id) + '</strong>');
          const cName = escHtml(it.company_name || ACTIVE_COMPANY_NAME);
          const ym = escHtml(it.year_month || '');
          const expCnt = Number(it.exported_count || 0).toLocaleString('ko-KR') + '건';
          const excCnt = Number(it.excluded_count || 0) > 0
            ? (' <span style="color:#64748b;">(제외 ' + Number(it.excluded_count) + '건)</span>')
            : '';
          const totAmt = Number(it.total_amount || 0).toLocaleString('ko-KR') + '원';
          const vatAmt = Number(it.deductible_vat_amount || 0).toLocaleString('ko-KR') + '원';
          const zipName = escHtml(it.zip_filename || ('SoloLedger_세무증빙_' + ym + '.zip'));
          const csvName = escHtml(it.csv_filename || ('SoloLedger_기장원장_' + ym + '.csv'));
          const exclName = escHtml(it.excluded_csv_filename || ('SoloLedger_경비제외_가지급금정산_' + ym + '.csv'));
          let rowBtns = '';
          if (urls.zip) {{
            rowBtns += '<button type="button" style="background:#15803d; padding:4px 8px; font-size:11.5px; '
              + 'margin-right:4px;" data-dl-url="' + escHtml(urls.zip) + '" '
              + 'data-dl-name="' + zipName + '" onclick="downloadTaxExportBtn(this)">'
              + '📦 ZIP 받기</button>';
          }}
          if (urls.csv) {{
            rowBtns += '<button type="button" style="background:#0284c7; padding:4px 8px; font-size:11.5px; '
              + 'margin-right:4px;" data-dl-url="' + escHtml(urls.csv) + '" '
              + 'data-dl-name="' + csvName + '" onclick="downloadTaxExportBtn(this)">'
              + '📊 CSV 받기</button>';
          }}
          if (urls.excluded_csv) {{
            rowBtns += '<button type="button" class="secondary" style="padding:4px 8px; font-size:11.5px;" '
              + 'data-dl-url="' + escHtml(urls.excluded_csv) + '" '
              + 'data-dl-name="' + exclName + '" onclick="downloadTaxExportBtn(this)">'
              + '🚫 제외CSV</button>';
          }}
          htmlRows += '<tr>'
            + '<td class="nowrap">' + runTag + '</td>'
            + '<td class="nowrap">' + escHtml(it.created_at || '-') + '</td>'
            + '<td class="nowrap">' + cName + '</td>'
            + '<td class="nowrap"><strong>' + ym + '</strong></td>'
            + '<td class="num nowrap">' + expCnt + excCnt + '</td>'
            + '<td class="num nowrap"><strong>' + totAmt + '</strong></td>'
            + '<td class="num nowrap">' + vatAmt + '</td>'
            + '<td class="nowrap">' + (rowBtns || '-') + '</td>'
            + '</tr>';
        }});
        tbody.innerHTML = htmlRows;
      }} catch (err) {{
        if (stEl) {{
          stEl.style.color = '#b91c1c';
          stEl.textContent = '❌ 이력 조회 중 네트워크 오류: ' + err;
        }}
      }}
    }}

    async function executeTaxPackGeneration() {{
      const ymEl = document.getElementById('tax-export-ym');
      const forceChk = document.getElementById('tax-export-force-chk');
      const auditChk = document.getElementById('tax-export-audit-chk');
      const strictChk = document.getElementById('tax-export-strict-chk');
      const liveSt = document.getElementById('tax-export-live-status');
      const latestBox = document.getElementById('tax-export-latest-downloads');
      const targetYm = ymEl ? String(ymEl.value || '').replace(/\\D/g, '') : '';
      if (targetYm.length !== 6) {{
        window.alert('귀속연월 6자리(예: 202611)를 정확히 입력해 주세요.');
        if (ymEl) ymEl.focus();
        return;
      }}
      if (ymEl) ymEl.value = targetYm;
      const runPreAudit = !!(auditChk && auditChk.checked);
      const strictAudit = !!(strictChk && strictChk.checked);
      const forceReexport = !!(forceChk && forceChk.checked);

      if (runPreAudit && !strictAudit) {{
        try {{
          if (liveSt) {{
            liveSt.style.color = '#1e40af';
            liveSt.textContent = '⏳ 1/2단계: [' + targetYm + '] 사전 세무감사 점검 중...';
          }}
          const auditRes = await fetch('/api/v1/audits/tax-pack/' + encodeURIComponent(targetYm), {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{ include_exported: forceReexport }})
          }});
          if (auditRes.ok) {{
            const auditData = await auditRes.json();
            if (!auditData.ready_for_export && Number(auditData.error_count || 0) > 0) {{
              const proceed = window.confirm(
                '사전 세무감사 결과 [' + targetYm + '] 미분류/증빙 누락 오류 '
                + auditData.error_count + '건이 발견되었습니다.\\n'
                + '확인: 무시하고 세무 패키지(ZIP+CSV) 생성 계속\\n'
                + '취소: 세무감사·지식그래프 창에서 먼저 소명하기'
              );
              if (!proceed) {{
                closeTaxExportModal();
                const auditYmEl = document.getElementById('audit-year-month');
                if (auditYmEl) auditYmEl.value = targetYm;
                openGraphAuditModal();
                await runPreExportTaxAudit();
                return;
              }}
            }}
          }}
        }} catch (e) {{}}
      }}

      if (liveSt) {{
        liveSt.style.color = '#1e40af';
        liveSt.textContent = '⏳ 2/2단계: [' + ACTIVE_COMPANY_NAME + ' · ' + targetYm
          + '] 세무사 제출용 ZIP + 기장원장 CSV 생성 및 이력 저장 중...';
      }}

      const data = await runTrackedAction({{
        title: '⏳ 세무사 제출용 ZIP + CSV 패키지 생성 진행 중...',
        stepLabel: ACTIVE_COMPANY_NAME + ' [' + targetYm + '] 세무증빙 ZIP · 기장원장 CSV 생성 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/exports/tax-pack', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              year_month: targetYm,
              force_reexport: forceReexport,
              run_pre_audit: runPreAudit,
              strict_audit: strictAudit
            }})
          }});
          const payload = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(payload, res.status));
          }}
          return payload;
        }},
        doneTitle: '✅ 세무사 제출용 ZIP + CSV 생성 완료',
        doneSubtitle: '[' + ACTIVE_COMPANY_NAME + '] ' + targetYm
          + ' 귀속분 세무 패키지가 생성되었습니다. 아래 버튼에서 각각 따로 다운로드할 수 있습니다.',
        buildSummary: function(d) {{
          return '회차: <strong>#' + Number(d.export_id || 1) + '</strong> · '
            + '출고 전표: <strong>' + Number(d.exported_count || 0) + '건</strong>'
            + (Number(d.excluded_count || 0) > 0
                ? ' (경비제외 ' + Number(d.excluded_count) + '건 별도분리)' : '')
            + '<br/>인정경비 합계: <strong>' + Number(d.total_amount || 0).toLocaleString('ko-KR')
            + '원</strong> · 공제 부가세: <strong>'
            + Number(d.deductible_vat_amount || 0).toLocaleString('ko-KR') + '원</strong>';
        }},
        buildExtraActions: function(d) {{
          return renderTaxPackDownloadButtonsHtml(d);
        }},
        onConfirm: null
      }});

      if (data) {{
        if (liveSt) {{
          liveSt.style.color = '#15803d';
          liveSt.innerHTML = '✅ <strong>[' + escHtml(ACTIVE_COMPANY_NAME) + ' · ' + escHtml(targetYm)
            + '] 세무사 제출용 패키지(#' + Number(data.export_id || 1) + ') 생성 완료!</strong> '
            + '출고 ' + Number(data.exported_count || 0) + '건 · 합계 '
            + Number(data.total_amount || 0).toLocaleString('ko-KR') + '원';
        }}
        if (latestBox) {{
          latestBox.innerHTML = '<span style="font-size:12px; font-weight:800; color:#166534;">'
            + '⬇️ 방금 생성한 파일 개별 다운로드:</span>' + renderTaxPackDownloadButtonsHtml(data);
          latestBox.style.display = 'flex';
        }}
        await loadTaxExportHistory();
      }} else if (liveSt) {{
        liveSt.style.color = '#b91c1c';
        liveSt.textContent = '❌ 세무 패키지 생성에 실패했습니다. 오류 메시지를 확인해 주세요.';
      }}
    }}

    async function exportTaxPack(yearMonth) {{
      openTaxExportModal(yearMonth);
      await executeTaxPackGeneration();
    }}

    async function backupToNas() {{
      await runTrackedAction({{
        title: '⏳ NAS 백업 동기화 진행 중...',
        stepLabel: ACTIVE_COMPANY_NAME + ' 원장 DB 및 증빙 아카이브 증분 백업 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/system/backup-nas', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{}})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ NAS 백업 동기화 완료',
        doneSubtitle: ACTIVE_COMPANY_NAME + ' 원장 및 증빙 파일 백업이 완료되었습니다.',
        buildSummary: function(data) {{
          return '백업 상태: <strong>' + escapeUploadHtml(data.status || 'completed') + '</strong>'
            + (data.target_dir ? '<br/>대상 경로: <code>' + escapeUploadHtml(data.target_dir) + '</code>' : '');
        }},
        onConfirm: function() {{ window.location.reload(); }}
      }});
    }}
    function openCoupangModal() {{
      document.getElementById('coupang-modal-backdrop').classList.add('open');
    }}
    function closeCoupangModal() {{
      document.getElementById('coupang-modal-backdrop').classList.remove('open');
    }}
    function onCoupangBackdropClick(ev) {{
      if (ev.target && ev.target.id === 'coupang-modal-backdrop') {{
        closeCoupangModal();
      }}
    }}
    async function runCoupangAutoCrawl() {{
      const btn = document.getElementById('btn-coupang-auto-crawl');
      const st = document.getElementById('coupang-crawl-status');
      btn.disabled = true;
      st.style.color = '#1e40af';
      st.textContent =
        '⏳ 전용 브라우저가 실행되었습니다. '
        + '주문목록 전체 페이지 및 주문상세·카드영수증을 정밀 수집 중입니다 (최대 1~3분 소요)...';
      try {{
        const res = await fetch('/api/v1/scraper/coupang-auto-crawl', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{ max_wait_sec: 240 }})
        }});
        const data = await res.json();
        if (data.status === 'crawled') {{
          st.style.color = '#15803d';
          const createdNote = data.created_orders ? ` (신규생성 ${{data.created_orders}}건 포함)` : '';
          st.textContent =
            `✅ 쿠팡 주문내역 ${{data.collected_orders_count || 0}}건 수집 · `
            + `카드전표 ${{data.matched_orders || 0}}건 매칭${{createdNote}} 및 전자 거래명세서 작성 완료!`;
          setTimeout(() => {{ window.location.href = DASHBOARD_BASE_PATH + '?year_month=ALL'; }}, 1200);
        }} else {{
          st.style.color = '#b91c1c';
          st.textContent = `⚠️ ${{data.message || '수집이 중단되었습니다.'}}`;
          btn.disabled = false;
        }}
      }} catch (err) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 자동 수집 요청 중 오류가 발생했습니다.';
        btn.disabled = false;
      }}
    }}
    async function runCoupangEmailScrollFromModal(btnEl) {{
      const st = document.getElementById('coupang-crawl-status');
      const prevTxt = btnEl ? btnEl.textContent : '';
      if (btnEl) btnEl.disabled = true;
      st.style.color = '#c2410c';
      st.textContent =
        '⏳ 연결된 이메일 계정(전체보관함·프로모션함·받은편지함)에서 '
        + '쿠팡 주문메일을 정밀 스크롤링 중입니다...';
      try {{
        const res = await fetch('/api/v1/scraper/email-scroll-coupang', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{ page_size: 50, max_pages: 80 }})
        }});
        const data = await res.json();
        if (data.status === 'scrolled') {{
          st.style.color = '#15803d';
          st.textContent = `✅ ${{data.message}}`;
          if (Number(data.matched_count || 0) > 0) {{
            setTimeout(() => {{ window.location.href = DASHBOARD_BASE_PATH + '?year_month=ALL'; }}, 1200);
          }}
        }} else {{
          st.style.color = '#b91c1c';
          st.textContent = `⚠️ ${{data.message || '쿠팡 메일 스크롤링 실패'}}`;
        }}
      }} catch (err) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 쿠팡 메일 스크롤링 요청 중 오류가 발생했습니다.';
      }} finally {{
        if (btnEl) {{
          btnEl.disabled = false;
          btnEl.textContent = prevTxt;
        }}
      }}
    }}
    async function runCoupangBackupRematch(btnEl) {{
      const st = document.getElementById('coupang-crawl-status');
      if (btnEl) btnEl.disabled = true;
      st.style.color = '#1e40af';
      st.textContent = '⏳ 기수집된 쿠팡 백업 파일(coupang_orders_auto.json)로 정밀 재매칭 중입니다...';
      try {{
        const res = await fetch('/api/v1/scraper/coupang-reconcile-backup', {{
          method: 'POST',
          headers: API_HEADERS
        }});
        const data = await res.json();
        if (data.status === 'ingested') {{
          st.style.color = '#15803d';
          st.textContent = `✅ 백업 재매칭 완료! 카드전표 ${{data.matched_orders || 0}}건 반영 완료!`;
          setTimeout(() => {{ window.location.href = DASHBOARD_BASE_PATH + '?year_month=ALL'; }}, 1000);
        }} else {{
          st.style.color = '#b91c1c';
          st.textContent = `⚠️ ${{data.message || '백업 파일이 없습니다.'}}`;
        }}
      }} catch (err) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 재매칭 요청 중 오류가 발생했습니다.';
      }} finally {{
        if (btnEl) btnEl.disabled = false;
      }}
    }}
    async function triggerCoupangEmailScroll(btnEl) {{
      const st = document.getElementById('coupang-email-scroll-status');
      const prevTxt = btnEl ? btnEl.textContent : '';
      if (btnEl) {{
        btnEl.disabled = true;
        btnEl.textContent = '⏳ 쿠팡 메일 스크롤링 중...';
      }}
      st.style.color = '#c2410c';
      st.textContent = '⏳ 전체보관함·프로모션함·받은편지함에서 쿠팡 주문·결제 메일을 스크롤 탐색 중입니다...';
      try {{
        const sDt = (document.getElementById('coupang-scroll-start').value || '').trim();
        const eDt = (document.getElementById('coupang-scroll-end').value || '').trim();
        const res = await fetch('/api/v1/scraper/email-scroll-coupang', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{
            start_date: sDt || undefined,
            end_date: eDt || undefined,
            page_size: 50,
            max_pages: 80
          }})
        }});
        const data = await res.json();
        await refreshEmailWatcherState();
        if (data.status === 'scrolled') {{
          st.style.color = '#15803d';
          st.textContent = `✅ ${{data.message}}`;
          if (Number(data.created_count || 0) > 0 || Number(data.newly_stated_count || 0) > 0) {{
            setTimeout(() => {{ window.location.reload(); }}, 1300);
          }}
        }} else {{
          st.style.color = '#b91c1c';
          st.textContent = `⚠️ ${{data.message || '쿠팡 메일 스크롤링 실패'}}`;
        }}
      }} catch (err) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 쿠팡 메일 스크롤링 요청 중 오류가 발생했습니다.';
      }} finally {{
        if (btnEl) {{
          btnEl.disabled = false;
          btnEl.textContent = prevTxt;
        }}
      }}
    }}
    async function copyCoupangExtractorScript() {{
      const st = document.getElementById('coupang-copy-status');
      if (st) st.textContent = '⏳ 수집 스크립트를 클립보드에 복사하는 중...';
      const res = await fetch('/api/v1/scraper/coupang-script', {{ headers: API_HEADERS }});
      const data = await res.json();
      await navigator.clipboard.writeText(data.script);
      if (st) {{
        st.textContent =
          '✅ 수집 스크립트 복사 완료! 쿠팡 주문목록 탭에서 F12 -> Console에 붙여넣고 Enter를 누르세요.';
      }}
    }}
    async function submitCoupangPaste() {{
      const txt = (document.getElementById('coupang-paste-input').value || '').trim();
      if (!txt) {{
        window.alert('붙여넣을 쿠팡 주문 내역 텍스트를 먼저 입력해 주세요.');
        return;
      }}
      await runTrackedAction({{
        title: '⏳ 쿠팡 주문내역 붙여넣기 매칭 진행 중...',
        stepLabel: '쿠팡 주문 파싱 및 카드전표 매칭·거래명세서 생성 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/scraper/ingest', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              portal: 'COUPANG',
              raw_content: txt,
              auto_generate_slips: true
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          return data;
        }},
        doneTitle: '✅ 쿠팡 주문내역 반영 완료',
        doneSubtitle: ACTIVE_COMPANY_NAME + ' 원장에 쿠팡 주문 매칭 결과가 반영되었습니다.',
        buildSummary: function(data) {{
          return '매칭된 주문: <strong>' + Number(data.matched_orders || 0) + '건</strong>'
            + ' · 신규 전표: <strong>' + Number(data.created_orders || 0) + '건</strong>';
        }},
        onConfirm: function() {{ window.location.href = DASHBOARD_BASE_PATH + '?year_month=ALL'; }}
      }});
    }}
    const EMAIL_HOST_MAP = {{
      NAVER: {{ host: 'imap.naver.com', port: 993 }},
      GMAIL: {{ host: 'imap.gmail.com', port: 993 }},
      DAUM_KAKAO: {{ host: 'imap.daum.net', port: 993 }},
      WORKSMOBILE: {{ host: 'imap.worksmobile.com', port: 993 }},
      OUTLOOK: {{ host: 'outlook.office365.com', port: 993 }},
      CUSTOM: {{ host: '', port: 993 }}
    }};
    let cachedEmailAccounts = [];
    function onEmailProviderChange() {{
      const prov = document.getElementById('email-provider').value;
      const preset = EMAIL_HOST_MAP[prov];
      if (preset && preset.host) {{
        document.getElementById('email-imap-host').value = preset.host;
        document.getElementById('email-imap-port').value = preset.port;
      }}
    }}
    function resetEmailAccountForm() {{
      document.getElementById('email-editing-id').value = '';
      document.getElementById('email-form-title').textContent =
        '➕ 새 이메일 계정 추가 (개수 제한 없음)';
      document.getElementById('email-label').value = '';
      document.getElementById('email-provider').value = 'NAVER';
      document.getElementById('email-imap-host').value = 'imap.naver.com';
      document.getElementById('email-imap-port').value = 993;
      document.getElementById('email-address').value = '';
      document.getElementById('email-app-password').value = '';
    }}
    function editEmailAccountByIdx(idx) {{
      const acc = cachedEmailAccounts[idx];
      if (!acc) return;
      document.getElementById('email-editing-id').value = acc.account_id || '';
      document.getElementById('email-form-title').textContent =
        '✏️ 이메일 계정 수정 (' + (acc.email_address || '') + ')';
      document.getElementById('email-label').value = acc.label || '';
      document.getElementById('email-provider').value = acc.provider || 'CUSTOM';
      document.getElementById('email-imap-host').value = acc.imap_host || '';
      document.getElementById('email-imap-port').value = acc.imap_port || 993;
      document.getElementById('email-address').value = acc.email_address || '';
      document.getElementById('email-app-password').value = acc.app_password || '';
    }}
    function escHtml(val) {{
      return String(val || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }}
    function scanEmailAccountByIdx(idx, btnEl) {{
      const acc = cachedEmailAccounts[idx];
      if (!acc) return;
      const stLine = document.getElementById('email-acc-status-' + idx);
      if (stLine) {{
        stLine.style.color = '#1e40af';
        stLine.textContent = '⏳ IMAP 메일함 접속 및 최근 주문·결제 메일 정밀 스캔 중...';
      }}
      triggerEmailSyncNow(false, acc.account_id, btnEl);
    }}
    async function toggleEmailAccountByIdx(idx) {{
      const acc = cachedEmailAccounts[idx];
      if (!acc) return;
      const nextEnabled = !(acc.enabled !== false);
      await toggleEmailAccount(acc.account_id, nextEnabled);
    }}
    async function deleteEmailAccountByIdx(idx) {{
      const acc = cachedEmailAccounts[idx];
      if (!acc) return;
      await deleteEmailAccount(acc.account_id);
    }}
    function renderEmailAccountsList(cfg) {{
      const box = document.getElementById('email-accounts-list');
      cachedEmailAccounts = Array.isArray(cfg.accounts) ? cfg.accounts : [];
      if (cachedEmailAccounts.length === 0) {{
        box.innerHTML =
          '<div style="color:#64748b; font-size:12px; padding:6px;">' +
          '아직 등록된 이메일 계정이 없습니다. 아래 폼에서 네이버·Gmail·회사메일 등을 추가해 주세요.' +
          '</div>';
        return;
      }}
      let htmlRows = '';
      cachedEmailAccounts.forEach((acc, idx) => {{
        const isOn = acc.enabled !== false;
        const badgeColor = isOn ? '#dcfce7' : '#f1f5f9';
        const badgeTxtColor = isOn ? '#166534' : '#64748b';
        const badgeLabel = isOn ? '감시중 ON' : '일시정지 OFF';
        const stInfo = acc.last_sync_at
          ? (acc.last_status === 'error'
              ? '⚠️ ' + escHtml(acc.last_message || '오류')
              : '✅ ' + escHtml(acc.last_sync_at) + ' · ' + escHtml(acc.last_message || '완료'))
          : '대기중';
        htmlRows +=
          '<div style="display:flex; justify-content:space-between; align-items:center; ' +
          'gap:8px; flex-wrap:wrap; padding:6px 4px; border-bottom:1px solid #f1f5f9;">' +
          '<div style="font-size:12px;">' +
          '<span style="background:' + badgeColor + '; color:' + badgeTxtColor + '; ' +
          'padding:2px 6px; border-radius:4px; font-weight:700; font-size:11px; margin-right:6px;">' +
          badgeLabel + '</span>' +
          '<strong>' + escHtml(acc.label || acc.provider) + '</strong> · ' +
          '<code>' + escHtml(acc.email_address) + '</code> ' +
          '<span style="color:#64748b; font-size:11px;">(' +
          escHtml(acc.imap_host) + ':' + escHtml(acc.imap_port) + ')</span>' +
          '<div id="email-acc-status-' + idx + '" style="font-size:11px; color:#475569; margin-top:2px;">' +
          stInfo + '</div>' +
          '</div>' +
          '<div style="display:flex; gap:4px; flex-wrap:wrap;">' +
          '<button class="secondary" style="padding:3px 7px; font-size:11px;" ' +
          'onclick="scanEmailAccountByIdx(' + idx + ', this)">스캔</button>' +
          '<button class="secondary" style="padding:3px 7px; font-size:11px;" ' +
          'onclick="toggleEmailAccountByIdx(' + idx + ')">' +
          (isOn ? '일시정지' : '켜기') + '</button>' +
          '<button class="secondary" style="padding:3px 7px; font-size:11px;" ' +
          'onclick="editEmailAccountByIdx(' + idx + ')">수정</button>' +
          '<button class="danger" style="padding:3px 7px; font-size:11px;" ' +
          'onclick="deleteEmailAccountByIdx(' + idx + ')">삭제</button>' +
          '</div></div>';
      }});
      box.innerHTML = htmlRows;
    }}
    let stmtFilterOnly = false;
    let ctrlFRowFilterOnly = false;
    let activeCtrlFQuery = '';
    let activeCtrlFRegex = null;
    let ctrlFHitElements = [];
    let ctrlFActiveIndex = -1;
    let ctrlFAnchorPos = null;
    let ctrlFAnchorStale = true;
    let ctrlFProgrammaticScrollUntil = 0;

    function getLedgerRowSearchText(tr) {{
      let txt = tr.textContent || '';
      const inputs = tr.querySelectorAll('input[type="text"]');
      inputs.forEach((inp) => {{
        if (inp.value) txt += ' ' + inp.value;
      }});
      return txt;
    }}

    function rowMatchesCtrlF(tr, regex) {{
      if (!regex) return true;
      regex.lastIndex = 0;
      return regex.test(getLedgerRowSearchText(tr));
    }}

    function applyMainLedgerRowVisibility() {{
      const tbody = document.getElementById('main-ledger-tbody');
      const pendingTbody = document.getElementById('pending-ledger-tbody');
      const badgeEl = document.getElementById('ledger-account-filter-badge');
      const clearBtn = document.getElementById('btn-clear-acc-filter');
      const searchBadgeEl = document.getElementById('ledger-search-filter-badge');
      const clearSearchBtn = document.getElementById('btn-clear-search-filter');
      let matchAccCount = 0;
      let matchSearchCount = 0;
      let matchSearchAmt = 0;
      if (tbody) {{
        const rows = tbody.querySelectorAll('tr[data-has-stmt]');
        rows.forEach((tr) => {{
          const hasStmt = tr.getAttribute('data-has-stmt') === '1';
          const rowAcc = tr.getAttribute('data-account-code') || '';
          const rowAmt = parseInt(tr.getAttribute('data-total-amount') || '0', 10) || 0;
          const stmtOk = !stmtFilterOnly || hasStmt;
          const accOk = !activeLedgerAccountFilter || rowAcc === activeLedgerAccountFilter;
          const hitsQuery = !activeCtrlFRegex || rowMatchesCtrlF(tr, activeCtrlFRegex);
          if (stmtOk && accOk && activeCtrlFRegex && hitsQuery) {{
            matchSearchCount += 1;
            matchSearchAmt += rowAmt;
          }}
          const searchOk = !ctrlFRowFilterOnly || hitsQuery;
          const visible = stmtOk && accOk && searchOk;
          tr.style.display = visible ? '' : 'none';
          if (accOk) matchAccCount += 1;
        }});
      }}
      if (pendingTbody) {{
        const pRows = pendingTbody.querySelectorAll('tr[data-tx-id]');
        pRows.forEach((tr) => {{
          const pOk = !ctrlFRowFilterOnly
            || !activeCtrlFRegex
            || rowMatchesCtrlF(tr, activeCtrlFRegex);
          tr.style.display = pOk ? '' : 'none';
        }});
      }}
      if (badgeEl && clearBtn) {{
        if (activeLedgerAccountFilter) {{
          badgeEl.style.display = 'inline-block';
          badgeEl.textContent = '📂 계정 필터: ' + activeLedgerAccountFilter + ' (' + matchAccCount + '건)';
          clearBtn.style.display = 'inline-block';
        }} else {{
          badgeEl.style.display = 'none';
          badgeEl.textContent = '';
          clearBtn.style.display = 'none';
        }}
      }}
      if (searchBadgeEl && clearSearchBtn) {{
        if (ctrlFRowFilterOnly && activeCtrlFQuery) {{
          const fmtAmt = matchSearchAmt.toLocaleString('ko-KR') + '원';
          searchBadgeEl.style.display = 'inline-block';
          searchBadgeEl.textContent =
            '🔎 검색 필터: "' + activeCtrlFQuery + '" (' + matchSearchCount + '건 · ' + fmtAmt + ')';
          clearSearchBtn.style.display = 'inline-block';
        }} else {{
          searchBadgeEl.style.display = 'none';
          searchBadgeEl.textContent = '';
          clearSearchBtn.style.display = 'none';
        }}
      }}
      if (typeof syncStickySectionOffsets === 'function') {{
        syncStickySectionOffsets();
      }}
      return {{ matchSearchCount, matchSearchAmt }};
    }}
    function toggleStatementRowsFilter(stmtCnt) {{
      stmtFilterOnly = !stmtFilterOnly;
      applyMainLedgerRowVisibility();
      refreshCtrlFIfOpen();
      const btn = document.getElementById('btn-filter-stmt-only');
      if (btn) {{
        btn.className = stmtFilterOnly ? '' : 'secondary';
        btn.textContent = stmtFilterOnly
          ? '📋 전체 전표 다시 보기'
          : ('📄 거래명세서 발급 전표만 보기 (' + (stmtCnt || 0) + '건)');
      }}
    }}
    let cachedEmailMatchedItems = [];
    async function openMatchedStatementByIdx(idx) {{
      const item = cachedEmailMatchedItems[idx];
      if (!item || !item.tx_id) return;
      closeEmailOrderModal();
      await openStatementModal(item.tx_id);
    }}
    function renderEmailMatchedList(cfg) {{
      const box = document.getElementById('email-matched-list');
      const cntEl = document.getElementById('email-matched-count');
      cachedEmailMatchedItems = Array.isArray(cfg.recent_matched_items)
        ? cfg.recent_matched_items
        : [];
      if (cntEl) {{
        cntEl.textContent = String(cachedEmailMatchedItems.length);
      }}
      if (!box) return;
      if (cachedEmailMatchedItems.length === 0) {{
        box.innerHTML =
          '<div style="color:#64748b; font-size:12px; padding:8px;">' +
          '아직 자동 작성된 거래명세서가 없습니다. 위 <b>[🚀 연결된 전체 메일함 즉시 통합 스캔]</b>을 실행해 보세요.' +
          '</div>';
        return;
      }}
      let rows =
        '<table style="width:100%; border-collapse:collapse; font-size:12px;">' +
        '<thead><tr style="background:#f0fdf4;">' +
        '<th style="padding:5px 6px; white-space:nowrap;">전표</th>' +
        '<th style="padding:5px 6px; white-space:nowrap;">거래일시</th>' +
        '<th style="padding:5px 6px; white-space:nowrap;">가맹점</th>' +
        '<th style="padding:5px 6px;">추출 품목명 (거래명세서 내역)</th>' +
        '<th style="padding:5px 6px; text-align:right; white-space:nowrap;">결제금액</th>' +
        '<th style="padding:5px 6px; text-align:center; white-space:nowrap;">확인</th>' +
        '</tr></thead><tbody>';
      cachedEmailMatchedItems.forEach((it, idx) => {{
        const amtFmt = Number(it.total_amount || 0).toLocaleString('ko-KR') + '원';
        const dtShort = escHtml(String(it.transacted_at || '').slice(0, 16));
        const liCnt = Number(it.line_items_count || 1);
        const liBadge = liCnt > 1
          ? (' <span style="background:#dbeafe; color:#1e40af; padding:1px 5px; ' +
             'border-radius:4px; font-size:10px; font-weight:700;">상세 ' + liCnt + '품목</span>')
          : '';
        const newBadge = it.is_created
          ? (' <span style="background:#fef3c7; color:#b45309; padding:1px 5px; ' +
             'border-radius:4px; font-size:10px; font-weight:700;">⚡실시간 자동전표</span>')
          : '';
        const bizSub = it.biz_reg_no
          ? ('<div style="font-size:10px; color:#15803d; font-weight:600;">' +
             escHtml(it.biz_reg_no) + '</div>')
          : (it.marketplace_seller
              ? ('<div style="font-size:10px; color:#b45309;">입점: ' +
                 escHtml(it.marketplace_seller) + '</div>')
              : '');
        rows +=
          '<tr>' +
          '<td style="padding:5px 6px; white-space:nowrap;"><strong>#' + it.tx_id + '</strong></td>' +
          '<td style="padding:5px 6px; white-space:nowrap;">' + dtShort + '</td>' +
          '<td style="padding:5px 6px; white-space:nowrap;">' +
          escHtml(it.raw_merchant_name) + bizSub + '</td>' +
          '<td style="padding:5px 6px;"><strong>' + escHtml(it.item_name) + '</strong>' +
          liBadge + newBadge + '</td>' +
          '<td style="padding:5px 6px; text-align:right; white-space:nowrap;"><strong>' +
          amtFmt + '</strong></td>' +
          '<td style="padding:5px 6px; text-align:center; white-space:nowrap;">' +
          '<button style="padding:3px 8px; font-size:11px; background:#0f766e;" ' +
          'onclick="openMatchedStatementByIdx(' + idx + ')">📄 명세서 보기</button></td>' +
          '</tr>';
      }});
      rows += '</tbody></table>';
      box.innerHTML = rows;
    }}
    function setEmailLookbackPreset(days) {{
      const el = document.getElementById('email-lookback-days');
      if (el) el.value = String(days);
    }}
    async function refreshEmailWatcherState() {{
      const res = await fetch('/api/v1/scraper/email-config', {{ headers: API_HEADERS }});
      if (!res.ok) return null;
      const cfg = await res.json();
      renderEmailAccountsList(cfg);
      renderEmailMatchedList(cfg);
      document.getElementById('email-lookback-days').value = cfg.lookback_days || 365;
      document.getElementById('email-poll-interval').value = cfg.poll_interval_sec || 120;
      document.getElementById('email-auto-poll').checked = !!cfg.auto_poll_enabled;
      const st = document.getElementById('email-sync-status');
      if (cfg.last_sync_at) {{
        st.textContent = `최근 통합 동기화 (${{cfg.last_sync_at}}): ${{cfg.last_sync_message || ''}}`;
      }} else {{
        st.textContent = cfg.last_sync_message || '';
      }}
      return cfg;
    }}
    async function openEmailOrderModal() {{
      document.getElementById('email-modal-backdrop').classList.add('open');
      resetEmailAccountForm();
      try {{
        await refreshEmailWatcherState();
      }} catch (e) {{}}
    }}
    function closeEmailOrderModal() {{
      document.getElementById('email-modal-backdrop').classList.remove('open');
    }}
    function onEmailBackdropClick(ev) {{
      if (ev.target && ev.target.id === 'email-modal-backdrop') {{
        closeEmailOrderModal();
      }}
    }}
    async function toggleEmailAccount(accountId, nextEnabled) {{
      const st = document.getElementById('email-sync-status');
      if (st) {{
        st.style.color = '#1e40af';
        st.textContent = '⏳ 이메일 계정 감시 상태를 변경하는 중입니다...';
      }}
      const res = await fetch('/api/v1/scraper/email-accounts/' + encodeURIComponent(accountId), {{
        method: 'PATCH',
        headers: API_HEADERS,
        body: JSON.stringify({{ enabled: !!nextEnabled }})
      }});
      if (res.ok) {{
        const cfg = await res.json();
        renderEmailAccountsList(cfg);
        if (st) {{
          st.style.color = '#15803d';
          st.textContent = '✅ 이메일 계정 감시 상태(' + (nextEnabled ? '감시중 ON' : '일시정지 OFF') + ') 변경 완료!';
        }}
      }}
    }}
    async function deleteEmailAccount(accountId) {{
      const st = document.getElementById('email-sync-status');
      if (st) {{
        st.style.color = '#1e40af';
        st.textContent = '⏳ 선택한 이메일 계정을 삭제하는 중입니다...';
      }}
      const res = await fetch('/api/v1/scraper/email-accounts/' + encodeURIComponent(accountId), {{
        method: 'DELETE',
        headers: API_HEADERS
      }});
      if (res.ok) {{
        const cfg = await res.json();
        renderEmailAccountsList(cfg);
        if (st) {{
          st.style.color = '#15803d';
          st.textContent = '✅ 선택한 이메일 계정이 삭제되었습니다.';
        }}
      }}
    }}
    async function saveGlobalEmailPollSettings() {{
      const st = document.getElementById('email-sync-status');
      if (st) {{
        st.style.color = '#1e40af';
        st.textContent = '⏳ 자동 감지 주기 및 스캔 기간 설정을 저장하는 중입니다...';
      }}
      const bodyObj = {{
        lookback_days: parseInt(document.getElementById('email-lookback-days').value || '365', 10),
        poll_interval_sec: parseInt(document.getElementById('email-poll-interval').value || '120', 10),
        auto_poll_enabled: document.getElementById('email-auto-poll').checked
      }};
      const res = await fetch('/api/v1/scraper/email-config', {{
        method: 'POST',
        headers: API_HEADERS,
        body: JSON.stringify(bodyObj)
      }});
      if (res.ok) {{
        st.style.color = '#15803d';
        st.textContent = '✅ 실시간 자동 감지 주기 및 스캔 기간 설정이 저장되었습니다.';
      }} else if (st) {{
        st.style.color = '#b91c1c';
        st.textContent = '❌ 이메일 설정 저장 중 오류가 발생했습니다.';
      }}
    }}
    async function saveAndSyncEmailWatcher(syncNow) {{
      const st = document.getElementById('email-sync-status');
      const btn = document.getElementById('btn-email-save-sync');
      const addr = document.getElementById('email-address').value.trim();
      if (!addr) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 추가할 이메일 주소를 입력해 주세요.';
        return;
      }}
      btn.disabled = true;
      st.style.color = '#1e40af';
      st.textContent = syncNow
        ? '⏳ 계정을 저장하고 연결된 메일함을 스캔하여 거래명세서를 작성 중입니다...'
        : '⏳ 이메일 계정을 저장하는 중...';
      try {{
        const bodyObj = {{
          account_id: document.getElementById('email-editing-id').value.trim() || undefined,
          label: document.getElementById('email-label').value.trim(),
          provider: document.getElementById('email-provider').value,
          imap_host: document.getElementById('email-imap-host').value.trim(),
          imap_port: parseInt(document.getElementById('email-imap-port').value || '993', 10),
          email_address: addr,
          app_password: document.getElementById('email-app-password').value,
          lookback_days: parseInt(document.getElementById('email-lookback-days').value || '365', 10),
          poll_interval_sec: parseInt(document.getElementById('email-poll-interval').value || '120', 10),
          auto_poll_enabled: document.getElementById('email-auto-poll').checked,
          sync_now: !!syncNow
        }};
        const res = await fetch('/api/v1/scraper/email-config', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify(bodyObj)
        }});
        const data = await res.json();
        btn.disabled = false;
        renderEmailAccountsList(data);
        renderEmailMatchedList(data);
        resetEmailAccountForm();
        if (syncNow && data.sync_result) {{
          const sr = data.sync_result;
          if (sr.status === 'synced') {{
            st.style.color = '#15803d';
            st.textContent = `✅ ${{sr.message}}`;
            if (sr.matched_count > 0) {{
              setTimeout(() => {{ window.location.reload(); }}, 1100);
            }}
          }} else {{
            st.style.color = '#b91c1c';
            st.textContent = `⚠️ ${{sr.message || '동기화 실패'}}`;
          }}
        }} else {{
          st.style.color = '#15803d';
          st.textContent =
            `✅ 이메일 계정이 저장되었습니다 (현재 총 ${{data.total_accounts_count || 1}}개 연결됨).`;
        }}
      }} catch (err) {{
        btn.disabled = false;
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 이메일 계정 저장 또는 동기화 중 오류가 발생했습니다.';
      }}
    }}
    async function triggerEmailSyncNow(forceRescan, accountId, btnEl) {{
      const st = document.getElementById('email-sync-status');
      const prevTxt = btnEl ? btnEl.textContent : '';
      const lbDays = parseInt(document.getElementById('email-lookback-days').value || '365', 10) || 365;
      if (btnEl) {{
        btnEl.disabled = true;
        btnEl.textContent = '⏳ 통합 스크롤 중...';
      }}
      st.style.color = '#1e40af';
      st.textContent = accountId
        ? `⏳ 선택한 이메일 계정의 최근 ${{lbDays}}일 주문·결제 및 토스페이먼츠 메일을 통합 스크롤 중입니다...`
        : `⏳ 연결된 모든 활성 계정의 최근 ${{lbDays}}일 주문·결제 및 토스페이먼츠 메일을 통합 스크롤 중입니다...`;
      try {{
        const res = await fetch('/api/v1/scraper/email-sync', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{
            force_rescan: !!forceRescan,
            account_id: accountId || '',
            lookback_days: lbDays,
            include_toss_scroll: true
          }})
        }});
        const sr = await res.json();
        await refreshEmailWatcherState();
        if (sr.status === 'synced') {{
          const hasNew = Number(sr.created_count || 0) > 0 || Number(sr.newly_stated_count || 0) > 0;
          st.style.color = '#15803d';
          if (hasNew) {{
            st.textContent =
              `✅ ${{sr.message}} — 원장 테이블에 즉시 반영합니다...`;
            setTimeout(() => {{ window.location.reload(); }}, 1200);
          }} else {{
            st.textContent =
              `✅ ${{sr.message}} (추가 미반영 주문 없음 · 최신 동기화 상태)`;
          }}
        }} else {{
          st.style.color = '#b91c1c';
          st.textContent = `⚠️ ${{sr.message || '동기화 실패'}}`;
        }}
      }} catch (err) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 이메일 스캔 요청 중 네트워크 오류가 발생했습니다.';
      }} finally {{
        if (btnEl) {{
          btnEl.disabled = false;
          btnEl.textContent = prevTxt;
        }}
      }}
    }}
    async function triggerTossEmailScroll(btnEl) {{
      const st = document.getElementById('toss-scroll-status');
      const resBox = document.getElementById('toss-scroll-results');
      const portalSel = document.getElementById('email-scroll-portal-filter');
      const portalFilter = portalSel ? (portalSel.value || 'ALL') : 'ALL';
      const prevTxt = btnEl ? btnEl.textContent : '';
      if (btnEl) {{
        btnEl.disabled = true;
        btnEl.textContent = '⏳ 법인카드 메일 스크롤링 중...';
      }}
      st.style.color = '#0369a1';
      st.textContent =
        '⏳ 메일함에서 카드결제 관련 메일 본문을 확인해 법인카드 사용내역을 스크롤 중입니다...';
      try {{
        const sDt = (document.getElementById('toss-scroll-start').value || '').trim();
        const eDt = (document.getElementById('toss-scroll-end').value || '').trim();
        const endpoint = portalFilter === 'TOSS'
          ? '/api/v1/scraper/email-scroll-toss'
          : '/api/v1/scraper/email-scroll';
        const res = await fetch(endpoint, {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{
            portal_filter: portalFilter,
            start_date: sDt || undefined,
            end_date: eDt || undefined,
            page_size: 50,
            max_pages: 80,
            verify_receipt_slip: true,
            auto_create_corp_tx: true
          }})
        }});
        const data = await res.json();
        await refreshEmailWatcherState();
        if (data.status === 'scrolled') {{
          st.style.color = '#15803d';
          st.textContent = `✅ ${{data.message}}`;
          const items = Array.isArray(data.items) ? data.items : [];
          if (resBox) {{
            if (items.length === 0) {{
              resBox.style.display = 'block';
              const scannedCnt = data.parsed_total_count ?? data.parsed_toss_count ?? 0;
              resBox.innerHTML =
                '<div style="color:#64748b; font-size:12px; padding:6px;">' +
                '해당 기간 내 법인카드 사용내역으로 확인된 결제 메일이 없습니다 ' +
                `(분석 ${{scannedCnt}}건 · 개인카드·미확인 ${{data.skipped_personal_count || 0}}건 제외).` +
                '</div>';
            }} else {{
              let tbl =
                '<table style="width:100%; border-collapse:collapse; font-size:12px;">' +
                '<thead><tr style="background:#e0f2fe;">' +
                '<th style="padding:5px 6px;">전표</th>' +
                '<th style="padding:5px 6px;">결제일시</th>' +
                '<th style="padding:5px 6px;">법인카드</th>' +
                '<th style="padding:5px 6px;">판매가맹점</th>' +
                '<th style="padding:5px 6px;">구매상품</th>' +
                '<th style="padding:5px 6px; text-align:right;">결제금액</th>' +
                '<th style="padding:5px 6px; text-align:center;">증빙</th>' +
                '</tr></thead><tbody>';
              items.forEach((it) => {{
                const amtFmt = Number(it.total_amount || 0).toLocaleString('ko-KR') + '원';
                const bdgSty = 'padding:1px 5px;border-radius:4px;font-size:10px;font-weight:700;';
                const actBadge = it.is_created
                  ? `<span style="background:#dbeafe;color:#1e40af;${{bdgSty}}">신규생성</span>`
                  : `<span style="background:#dcfce7;color:#166534;${{bdgSty}}">전표매칭</span>`;
                const bizInfo = it.biz_reg_no
                  ? `<div style="font-size:10px;color:#15803d;">${{escHtml(it.biz_reg_no)}}</div>`
                  : '';
                const dtTxt = escHtml(String(it.transacted_at || '').slice(0, 16));
                const cLbl = escHtml(it.card_label || it.card_last4 || '');
                tbl +=
                  '<tr>' +
                  `<td style="padding:5px 6px;white-space:nowrap;"><strong>#${{it.tx_id}}</strong> ${{actBadge}}</td>` +
                  `<td style="padding:5px 6px;white-space:nowrap;">${{dtTxt}}</td>` +
                  `<td style="padding:5px 6px;white-space:nowrap;">${{cLbl}}</td>` +
                  `<td style="padding:5px 6px;">${{escHtml(it.raw_merchant_name)}}${{bizInfo}}</td>` +
                  `<td style="padding:5px 6px;"><strong>${{escHtml(it.item_name)}}</strong></td>` +
                  `<td style="padding:5px 6px;text-align:right;white-space:nowrap;"><strong>${{amtFmt}}</strong></td>` +
                  `<td style="padding:5px 6px;text-align:center;white-space:nowrap;">` +
                  `<button style="padding:3px 8px;font-size:11px;background:#0f766e;" ` +
                  `onclick="closeEmailOrderModal(); openStatementModal(${{it.tx_id}})">📄 명세서</button></td>` +
                  '</tr>';
              }});
              tbl += '</tbody></table>';
              resBox.style.display = 'block';
              resBox.innerHTML = tbl;
            }}
          }}
          if (Number(data.corp_created_count || 0) > 0) {{
            setTimeout(() => {{ window.location.reload(); }}, 1500);
          }}
        }} else {{
          st.style.color = '#b91c1c';
          st.textContent = `⚠️ ${{data.message || '법인카드 결제메일 스크롤링 실패'}}`;
        }}
      }} catch (err) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 법인카드 결제메일 스크롤링 요청 중 오류가 발생했습니다.';
      }} finally {{
        if (btnEl) {{
          btnEl.disabled = false;
          btnEl.textContent = prevTxt;
        }}
      }}
    }}
    async function submitEmailPaste() {{
      const txt = (document.getElementById('email-paste-input').value || '').trim();
      if (!txt) return;
      const st = document.getElementById('email-sync-status');
      st.style.color = '#1e40af';
      st.textContent = '⏳ 붙여넣은 이메일 내역을 분석하여 전표 매칭 및 거래명세서를 작성 중입니다...';
      const res = await fetch('/api/v1/scraper/email-webhook', {{
        method: 'POST',
        headers: API_HEADERS,
        body: JSON.stringify({{ raw_content: txt }})
      }});
      const data = await res.json();
      if (data.matched_count > 0) {{
        st.style.color = '#15803d';
        st.textContent =
          `✅ 주문 ${{data.parsed_orders_count}}건 추출 · 전표 ${{data.matched_count}}건 매칭 및 거래명세서 작성 완료!`;
        setTimeout(() => {{ window.location.reload(); }}, 900);
      }} else {{
        st.style.color = '#b91c1c';
        st.textContent =
          `⚠️ 추출된 주문(${{data.parsed_orders_count || 0}}건)과 일치하는 금액·날짜의 카드 전표를 찾지 못했습니다.`;
      }}
    }}
    async function uploadEmlFile(inputEl) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length || uploadModalState === 'loading') return;
      const total = files.length;
      openUploadLoadingModal('이메일 주문 파일 업로드 실행 중 (로딩 중...)', total);
      let successFiles = 0;
      let failedFiles = 0;
      let totalParsedOrders = 0;
      let totalMatchedCount = 0;

      for (let i = 0; i < total; i++) {{
        const file = files[i];
        updateUploadLoadingProgress(i + 1, total, file.name, false);
        try {{
          const b64 = await readFileAsBase64(file);
          const res = await fetch('/api/v1/scraper/email-webhook', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{ content_b64: b64 }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(data, res.status));
          }}
          successFiles += 1;
          const pCnt = Number(data.parsed_orders_count || 0);
          const mCnt = Number(data.matched_count || 0);
          totalParsedOrders += pCnt;
          totalMatchedCount += mCnt;
          appendUploadFileLog(
            '✔ <strong>' + escapeUploadHtml(file.name) + '</strong> — 주문 '
            + pCnt + '건 추출 · 전표 ' + mCnt + '건 매칭'
          );
        }} catch (err) {{
          failedFiles += 1;
          appendUploadFileLog(
            '<span style="color:#b91c1c;">✖ <strong>' + escapeUploadHtml(file.name)
            + '</strong> — 실패 (' + escapeUploadHtml(err.message || String(err)) + ')</span>'
          );
        }}
        updateUploadLoadingProgress(i + 1, total, file.name, true);
      }}

      const st = document.getElementById('email-sync-status');
      if (st && successFiles > 0) {{
        st.style.color = totalMatchedCount > 0 ? '#15803d' : '#b91c1c';
        st.textContent =
          '✅ 파일 ' + successFiles + '개 주문 ' + totalParsedOrders
          + '건 추출 · 전표 ' + totalMatchedCount + '건 매칭 완료!';
      }}
      const allOk = (failedFiles === 0 && successFiles > 0);
      showUploadCompletionModal({{
        icon: allOk ? '✅' : (successFiles > 0 ? '⚠️' : '❌'),
        title: allOk ? '업로드 실행 완료' : (successFiles > 0 ? '업로드 완료 (일부 파일 오류)' : '업로드 실패'),
        subtitle: allOk
          ? ('선택한 ' + total + '개 이메일 파일 처리가 완료되었습니다.')
          : ('총 ' + total + '개 파일 중 ' + failedFiles + '개 실패했습니다.'),
        summaryHtml:
          '처리 파일: 총 <strong>' + total + '개</strong> '
          + '(성공 ' + successFiles + '개 / 실패 ' + failedFiles + '개)<br/>'
          + '추출 주문: <strong>' + totalParsedOrders + '건</strong> · '
          + '전표 매칭: <strong>' + totalMatchedCount + '건</strong>',
        boxBg: allOk ? '#f0fdf4' : (successFiles > 0 ? '#fffbeb' : '#fef2f2'),
        boxBorder: allOk ? '#86efac' : (successFiles > 0 ? '#fcd34d' : '#fca5a5'),
        onConfirm: successFiles > 0 ? function() {{ window.location.reload(); }} : null
      }});
    }}
    function isCtrlFSearchOpen() {{
      const bar = document.getElementById('ctrlf-search-bar');
      return !!(bar && bar.classList.contains('open'));
    }}

    function escapeCtrlFRegExp(rawStr) {{
      return String(rawStr || '').replace(/[.*+?^${{}}()|[\\]\\\\]/g, '\\\\$&');
    }}

    function buildCtrlFRegex(rawQuery) {{
      const trimmed = String(rawQuery || '').trim();
      if (!trimmed) return null;
      const litPat = escapeCtrlFRegExp(trimmed);
      const numCand = trimmed.replace(/[\\s,]/g, '').replace(/원$/, '');
      if (/^\\d{{2,}}$/.test(numCand)) {{
        const sep = numCand.length === 10 ? '[-,]?' : ',?';
        const numPat = numCand.split('').join(sep);
        const combined = litPat === numPat ? litPat : (litPat + '|' + numPat);
        return new RegExp(combined, 'gi');
      }}
      return new RegExp(litPat, 'gi');
    }}

    function clearCtrlFHighlights() {{
      const marks = document.querySelectorAll('mark.sl-find-hit');
      marks.forEach((m) => {{
        const parent = m.parentNode;
        if (parent) {{
          parent.replaceChild(document.createTextNode(m.textContent || ''), m);
          parent.normalize();
        }}
      }});
      const inputHits = document.querySelectorAll('.sl-find-input-hit');
      inputHits.forEach((inp) => {{
        inp.classList.remove('sl-find-input-hit', 'sl-find-active');
      }});
      ctrlFHitElements = [];
      ctrlFActiveIndex = -1;
    }}

    function isCtrlFElementVisible(el, openModal) {{
      if (!el) return false;
      if (openModal && !openModal.contains(el)) return false;
      let cur = el;
      while (cur && cur !== document.body) {{
        const tag = (cur.tagName || '').toUpperCase();
        if (
          tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT'
          || tag === 'OPTION' || tag === 'SELECT' || tag === 'TEXTAREA'
        ) {{
          return false;
        }}
        if (cur.id === 'ctrlf-search-bar') return false;
        if (!openModal && cur.classList && cur.classList.contains('modal-backdrop')) {{
          return false;
        }}
        if (cur.hidden) return false;
        if (cur.style && cur.style.display === 'none') return false;
        if (window.getComputedStyle) {{
          const cs = window.getComputedStyle(cur);
          if (cs.display === 'none' || cs.visibility === 'hidden') return false;
        }}
        cur = cur.parentElement;
      }}
      return true;
    }}

    function highlightCtrlFMatches(regex) {{
      const openModal = document.querySelector('.modal-backdrop.open');
      const rootNode = openModal || document.body;
      if (!rootNode || !regex) return;

      const textNodes = [];
      const walker = document.createTreeWalker(rootNode, NodeFilter.SHOW_TEXT, null);
      let curNode;
      while ((curNode = walker.nextNode())) {{
        const val = curNode.nodeValue || '';
        if (!val.trim()) continue;
        if (!isCtrlFElementVisible(curNode.parentElement, openModal)) continue;
        regex.lastIndex = 0;
        if (regex.test(val)) {{
          textNodes.push(curNode);
        }}
      }}

      textNodes.forEach((tNode) => {{
        const text = tNode.nodeValue || '';
        regex.lastIndex = 0;
        const frag = document.createDocumentFragment();
        let lastIdx = 0;
        let m;
        while ((m = regex.exec(text)) !== null) {{
          if (m[0].length === 0) {{
            regex.lastIndex += 1;
            continue;
          }}
          if (m.index > lastIdx) {{
            frag.appendChild(document.createTextNode(text.slice(lastIdx, m.index)));
          }}
          const mark = document.createElement('mark');
          mark.className = 'sl-find-hit';
          mark.textContent = m[0];
          frag.appendChild(mark);
          ctrlFHitElements.push(mark);
          lastIdx = m.index + m[0].length;
        }}
        if (lastIdx < text.length) {{
          frag.appendChild(document.createTextNode(text.slice(lastIdx)));
        }}
        if (tNode.parentNode) {{
          tNode.parentNode.replaceChild(frag, tNode);
        }}
      }});

      const inputs = rootNode.querySelectorAll('input[type="text"]');
      let hasInputHit = false;
      inputs.forEach((inp) => {{
        if (inp.id === 'ctrlf-search-input') return;
        const v = inp.value || '';
        if (!v.trim()) return;
        if (!isCtrlFElementVisible(inp, openModal)) return;
        regex.lastIndex = 0;
        if (regex.test(v)) {{
          inp.classList.add('sl-find-input-hit');
          ctrlFHitElements.push(inp);
          hasInputHit = true;
        }}
      }});

      if (hasInputHit && ctrlFHitElements.length > 1) {{
        ctrlFHitElements.sort((a, b) => {{
          if (a === b) return 0;
          const pos = a.compareDocumentPosition(b);
          return (pos & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1;
        }});
      }}
    }}

    function updateCtrlFCounterUI(ledgerStats) {{
      const cntEl = document.getElementById('ctrlf-match-count');
      const pillEl = document.getElementById('ctrlf-filter-summary');
      const total = ctrlFHitElements.length;
      if (cntEl) {{
        if (!activeCtrlFQuery) {{
          cntEl.textContent = '0 / 0';
          cntEl.classList.remove('zero');
        }} else if (total === 0) {{
          cntEl.textContent = '0 / 0';
          cntEl.classList.add('zero');
        }} else {{
          cntEl.textContent = (ctrlFActiveIndex + 1) + ' / ' + total;
          cntEl.classList.remove('zero');
        }}
      }}
      if (pillEl) {{
        if (activeCtrlFQuery && ledgerStats) {{
          const fmtAmt = Number(ledgerStats.matchSearchAmt || 0).toLocaleString('ko-KR') + '원';
          pillEl.style.display = 'inline-block';
          pillEl.textContent =
            '원장 ' + (ledgerStats.matchSearchCount || 0) + '건 · ' + fmtAmt;
        }} else {{
          pillEl.style.display = 'none';
          pillEl.textContent = '';
        }}
      }}
    }}

    function getActiveStickyTopOffset() {{
      if (document.body.classList.contains('unfreeze-headers')) return 0;
      let maxOffset = 0;
      const sections = document.querySelectorAll('.section');
      for (let i = 0; i < sections.length; i += 1) {{
        const sec = sections[i];
        const secRect = sec.getBoundingClientRect();
        if (secRect.top <= 4 && secRect.bottom > 80) {{
          let bar = null;
          let tbl = null;
          for (let j = 0; j < sec.children.length; j += 1) {{
            const child = sec.children[j];
            if (!bar && child.classList && child.classList.contains('section-sticky-bar')) {{
              bar = child;
            }} else if (!tbl && child.classList && child.classList.contains('sticky-ledger-table')) {{
              tbl = child;
            }}
          }}
          let offset = bar ? bar.getBoundingClientRect().height : 0;
          if (tbl) {{
            const tblRect = tbl.getBoundingClientRect();
            if (tblRect.top <= offset + 4 && tblRect.bottom > offset + 48) {{
              const thead = tbl.tHead;
              if (thead) offset += thead.getBoundingClientRect().height;
              if (tbl.tBodies && tbl.tBodies[0]) {{
                const pinned = tbl.tBodies[0].querySelectorAll('tr.pinned-ledger-row');
                for (let k = 0; k < pinned.length; k += 1) {{
                  if (pinned[k].style.display !== 'none') {{
                    offset += pinned[k].getBoundingClientRect().height;
                  }}
                }}
              }}
            }}
          }}
          if (offset > maxOffset) maxOffset = offset;
        }}
      }}
      return maxOffset;
    }}

    function getCtrlFScrollContext() {{
      const openModal = document.querySelector('.modal-backdrop.open');
      if (openModal) {{
        const scrollBox = openModal.querySelector('.modal-card, .receipt-modal') || openModal;
        const boxRect = scrollBox.getBoundingClientRect();
        const st = scrollBox.scrollTop || 0;
        return {{
          mode: 'modal',
          openModal: openModal,
          scrollBox: scrollBox,
          scrollTop: st,
          viewportTop: boxRect.top,
          viewportBottom: boxRect.bottom,
          currentAnchorY: st
        }};
      }}
      const scrollY = window.scrollY || window.pageYOffset || 0;
      const stickyOffset = getActiveStickyTopOffset();
      const vh = window.innerHeight || document.documentElement.clientHeight || 800;
      return {{
        mode: 'window',
        openModal: null,
        scrollBox: null,
        scrollTop: scrollY,
        viewportTop: stickyOffset,
        viewportBottom: vh,
        currentAnchorY: scrollY + stickyOffset
      }};
    }}

    function captureCtrlFSearchAnchor() {{
      const ctx = getCtrlFScrollContext();
      ctrlFAnchorPos = {{
        mode: ctx.mode,
        scrollBox: ctx.scrollBox,
        y: ctx.currentAnchorY
      }};
      ctrlFAnchorStale = false;
      return ctrlFAnchorPos;
    }}

    function getCtrlFElementFlowMidY(el, ctx) {{
      const rect = el.getBoundingClientRect();
      const halfH = Math.max(0, rect.height || 0) * 0.5;
      if (ctx.mode === 'modal') {{
        const thead = el.closest ? el.closest('thead') : null;
        if (thead) {{
          const tbl = thead.closest('table');
          if (tbl) {{
            return (tbl.getBoundingClientRect().top - ctx.viewportTop) + ctx.scrollTop + halfH;
          }}
        }}
        return (rect.top - ctx.viewportTop) + ctx.scrollTop + halfH;
      }}
      if (!document.body.classList.contains('unfreeze-headers') && el.closest) {{
        const stickyBar = el.closest('.section-sticky-bar');
        if (stickyBar) {{
          const sec = stickyBar.closest('.section');
          if (sec) {{
            return sec.getBoundingClientRect().top + ctx.scrollTop + halfH;
          }}
        }}
        const thead = el.closest('thead');
        if (thead) {{
          const tbl = thead.closest('table');
          if (tbl) {{
            return tbl.getBoundingClientRect().top + ctx.scrollTop + halfH;
          }}
        }}
        const pinnedTr = el.closest('tr.pinned-ledger-row');
        if (pinnedTr) {{
          const tbl = pinnedTr.closest('table');
          if (tbl) {{
            return tbl.getBoundingClientRect().top + ctx.scrollTop + (pinnedTr.offsetTop || 0) + halfH;
          }}
        }}
      }}
      return rect.top + ctx.scrollTop + halfH;
    }}

    function findInitialCtrlFMatchIndex(overrideAnchorY) {{
      const total = ctrlFHitElements.length;
      if (total === 0) return -1;
      const ctx = getCtrlFScrollContext();
      let anchorY = ctx.currentAnchorY;
      if (typeof overrideAnchorY === 'number' && !Number.isNaN(overrideAnchorY)) {{
        anchorY = overrideAnchorY;
      }} else if (
        ctrlFAnchorPos
        && ctrlFAnchorPos.mode === ctx.mode
        && ctrlFAnchorPos.scrollBox === ctx.scrollBox
      ) {{
        anchorY = ctrlFAnchorPos.y;
      }}
      for (let i = 0; i < total; i += 1) {{
        if (getCtrlFElementFlowMidY(ctrlFHitElements[i], ctx) >= anchorY) {{
          return i;
        }}
      }}
      return 0;
    }}

    function isCtrlFTargetInSafeViewport(el, ctx) {{
      if (!el || !el.getBoundingClientRect) return false;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 && rect.height <= 0) return false;
      const safeTop = ctx.viewportTop + 4;
      const safeBottom = ctx.viewportBottom - 16;
      if (rect.top < safeTop || rect.bottom > safeBottom) return false;
      const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
      if (rect.left < 0 || rect.right > vw) return false;
      const bar = document.getElementById('ctrlf-search-bar');
      if (bar && bar.classList.contains('open')) {{
        const barRect = bar.getBoundingClientRect();
        const overlapsBar = (
          rect.bottom > barRect.top - 4
          && rect.top < barRect.bottom + 4
          && rect.right > barRect.left - 4
          && rect.left < barRect.right + 4
        );
        if (overlapsBar) return false;
      }}
      if (el.closest) {{
        const subWrap = el.closest('.acc-detail-table-wrap');
        if (subWrap) {{
          const subRect = subWrap.getBoundingClientRect();
          if (rect.top < subRect.top + 36 || rect.bottom > subRect.bottom - 8) {{
            return false;
          }}
        }}
      }}
      return true;
    }}

    function activateCtrlFMatch(idx, shouldScroll) {{
      const total = ctrlFHitElements.length;
      if (total === 0) {{
        ctrlFActiveIndex = -1;
        return;
      }}
      if (ctrlFActiveIndex >= 0 && ctrlFActiveIndex < total) {{
        ctrlFHitElements[ctrlFActiveIndex].classList.remove('sl-find-active');
      }}
      const normalized = ((idx % total) + total) % total;
      ctrlFActiveIndex = normalized;
      const target = ctrlFHitElements[normalized];
      if (target) {{
        target.classList.add('sl-find-active');
        if (shouldScroll && target.scrollIntoView) {{
          const ctx = getCtrlFScrollContext();
          if (!isCtrlFTargetInSafeViewport(target, ctx)) {{
            ctrlFProgrammaticScrollUntil = Date.now() + 700;
            target.scrollIntoView({{ behavior: 'smooth', block: 'center', inline: 'nearest' }});
          }}
        }}
      }}
    }}

    function executeCtrlFSearch(shouldScrollToMatch, overrideAnchorY) {{
      const inp = document.getElementById('ctrlf-search-input');
      const rawVal = inp ? inp.value : '';
      clearCtrlFHighlights();
      activeCtrlFQuery = String(rawVal || '').trim();
      activeCtrlFRegex = buildCtrlFRegex(activeCtrlFQuery);
      const ledgerStats = applyMainLedgerRowVisibility();
      if (activeCtrlFRegex) {{
        highlightCtrlFMatches(activeCtrlFRegex);
        if (ctrlFHitElements.length > 0) {{
          const initialIdx = findInitialCtrlFMatchIndex(overrideAnchorY);
          activateCtrlFMatch(initialIdx, !!shouldScrollToMatch);
        }}
      }}
      updateCtrlFCounterUI(ledgerStats);
    }}

    function refreshCtrlFIfOpen() {{
      if (isCtrlFSearchOpen() && activeCtrlFQuery) {{
        captureCtrlFSearchAnchor();
        executeCtrlFSearch(false);
      }}
    }}

    function stepCtrlFMatch(delta) {{
      if (!activeCtrlFQuery) return;
      if (ctrlFHitElements.length === 0) {{
        executeCtrlFSearch(true);
        return;
      }}
      const nextIdx = ctrlFActiveIndex < 0
        ? findInitialCtrlFMatchIndex()
        : (ctrlFActiveIndex + delta);
      activateCtrlFMatch(nextIdx, true);
      ctrlFAnchorStale = true;
      updateCtrlFCounterUI(applyMainLedgerRowVisibility());
    }}

    function onCtrlFInput() {{
      const ctx = getCtrlFScrollContext();
      if (
        ctrlFAnchorStale
        || !ctrlFAnchorPos
        || ctrlFAnchorPos.mode !== ctx.mode
        || ctrlFAnchorPos.scrollBox !== ctx.scrollBox
      ) {{
        captureCtrlFSearchAnchor();
      }}
      executeCtrlFSearch(true);
    }}

    function onCtrlFRowFilterToggle() {{
      const chk = document.getElementById('ctrlf-filter-rows-chk');
      ctrlFRowFilterOnly = !!(chk && chk.checked);
      applyMainLedgerRowVisibility();
      captureCtrlFSearchAnchor();
      executeCtrlFSearch(true);
    }}

    function onCtrlFInputKeydown(ev) {{
      if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) {{
        ev.preventDefault();
        stepCtrlFMatch(ev.shiftKey ? -1 : 1);
      }}
    }}

    function openCtrlFSearch(presetQuery) {{
      const bar = document.getElementById('ctrlf-search-bar');
      const inp = document.getElementById('ctrlf-search-input');
      if (!bar || !inp) return;
      captureCtrlFSearchAnchor();
      bar.classList.add('open');
      let selectionAnchorY = null;
      if (typeof presetQuery === 'string' && presetQuery.trim()) {{
        inp.value = presetQuery.trim();
      }} else if (window.getSelection) {{
        const selObj = window.getSelection();
        const anchorNode = selObj ? selObj.anchorNode : null;
        const anchorEl = anchorNode && anchorNode.nodeType === 1
          ? anchorNode
          : (anchorNode ? anchorNode.parentElement : null);
        const insideBar = !!(anchorEl && bar.contains(anchorEl));
        const sel = insideBar ? '' : String((selObj && selObj.toString()) || '').trim();
        if (sel && sel.length <= 80 && !sel.includes('\\n')) {{
          inp.value = sel;
          try {{
            if (selObj && selObj.rangeCount > 0) {{
              const rangeRect = selObj.getRangeAt(0).getBoundingClientRect();
              if (rangeRect && (rangeRect.width > 0 || rangeRect.height > 0)) {{
                const ctx = getCtrlFScrollContext();
                selectionAnchorY = ctx.mode === 'modal'
                  ? (rangeRect.top - ctx.viewportTop) + ctx.scrollTop - 2
                  : rangeRect.top + ctx.scrollTop - 2;
              }}
            }}
          }} catch (e) {{}}
        }}
      }}
      inp.focus();
      inp.select();
      if (inp.value.trim()) {{
        executeCtrlFSearch(true, selectionAnchorY);
      }}
    }}

    function closeCtrlFSearch() {{
      const bar = document.getElementById('ctrlf-search-bar');
      const chk = document.getElementById('ctrlf-filter-rows-chk');
      if (bar) bar.classList.remove('open');
      if (chk) chk.checked = false;
      ctrlFRowFilterOnly = false;
      activeCtrlFQuery = '';
      activeCtrlFRegex = null;
      ctrlFAnchorPos = null;
      ctrlFAnchorStale = true;
      clearCtrlFHighlights();
      applyMainLedgerRowVisibility();
      updateCtrlFCounterUI(null);
    }}

    document.addEventListener('scroll', function() {{
      if (!isCtrlFSearchOpen()) return;
      if (Date.now() <= ctrlFProgrammaticScrollUntil) return;
      ctrlFAnchorStale = true;
    }}, {{ capture: true, passive: true }});

    document.addEventListener('click', function(ev) {{
      const allowDl = ev.target && ev.target.closest
        ? ev.target.closest('[data-programmatic-download="1"]')
        : null;
      if (allowDl) {{
        return;
      }}
      if (uploadModalState === 'loading') {{
        ev.preventDefault();
        ev.stopPropagation();
        return;
      }}
      if (uploadModalState === 'done') {{
        const modalBd = document.getElementById('upload-status-modal-backdrop');
        if (!modalBd || !modalBd.contains(ev.target)) {{
          ev.preventDefault();
          ev.stopPropagation();
        }}
      }}
    }}, true);

    document.addEventListener('keydown', function(ev) {{
      if (uploadModalState === 'loading') {{
        ev.preventDefault();
        ev.stopPropagation();
        return;
      }}
      if (uploadModalState === 'done') {{
        ev.preventDefault();
        ev.stopPropagation();
        if (ev.key === 'Enter' || ev.key === 'Escape' || ev.key === ' ') {{
          confirmUploadStatusModal();
        }}
      }}
    }}, true);

    document.addEventListener('keydown', function(ev) {{
      const isFindKey = (ev.ctrlKey || ev.metaKey)
        && !ev.altKey
        && !ev.shiftKey
        && (ev.key === 'f' || ev.key === 'F' || ev.code === 'KeyF');
      if (isFindKey) {{
        ev.preventDefault();
        openCtrlFSearch();
        return;
      }}
      if (ev.key === 'F3') {{
        ev.preventDefault();
        if (!isCtrlFSearchOpen()) {{
          openCtrlFSearch();
        }} else {{
          stepCtrlFMatch(ev.shiftKey ? -1 : 1);
        }}
        return;
      }}
      if (ev.key === 'Escape') {{
        if (isCtrlFSearchOpen()) {{
          ev.preventDefault();
          closeCtrlFSearch();
          return;
        }}
        closeReceiptModal();
        closeCoupangModal();
        closeEmailOrderModal();
        closeCorpCardModal();
        closeGraphAuditModal();
        closeTaxExportModal();
        closeCloudSyncModal();
      }}
    }});

    const FREEZE_HEADER_STORAGE_KEY = 'sololedger_freeze_header';
    let freezeHeadersEnabled = true;
    let activeHoverTh = null;
    let stickyScrollRafPending = false;

    function readSavedFreezePreference() {{
      try {{
        const saved = window.localStorage.getItem(FREEZE_HEADER_STORAGE_KEY);
        if (saved === '0' || saved === 'false') return false;
      }} catch (e) {{}}
      return true;
    }}

    function saveFreezePreference(enabled) {{
      try {{
        window.localStorage.setItem(FREEZE_HEADER_STORAGE_KEY, enabled ? '1' : '0');
      }} catch (e) {{}}
    }}

    function setHoverHeaderCell(nextTh) {{
      if (activeHoverTh === nextTh) return;
      if (activeHoverTh) activeHoverTh.classList.remove('col-hover-active');
      activeHoverTh = nextTh || null;
      if (activeHoverTh) activeHoverTh.classList.add('col-hover-active');
    }}

    function syncStickySectionOffsets() {{
      const sections = document.querySelectorAll('.section');
      let totalPinnedRows = 0;
      sections.forEach((sec) => {{
        let bar = null;
        let tbl = null;
        for (let i = 0; i < sec.children.length; i += 1) {{
          const child = sec.children[i];
          if (!bar && child.classList && child.classList.contains('section-sticky-bar')) {{
            bar = child;
          }} else if (!tbl && child.classList && child.classList.contains('sticky-ledger-table')) {{
            tbl = child;
          }}
        }}
        const barH = bar ? bar.getBoundingClientRect().height : 0;
        const thead = tbl && tbl.tHead ? tbl.tHead : null;
        const theadH = thead ? thead.getBoundingClientRect().height : 0;
        sec.style.setProperty('--sticky-bar-h', barH.toFixed(2) + 'px');
        sec.style.setProperty('--sticky-thead-h', theadH.toFixed(2) + 'px');

        if (tbl && tbl.tBodies && tbl.tBodies[0]) {{
          let cumulativeTop = barH + theadH;
          const pinnedRows = tbl.tBodies[0].querySelectorAll('tr.pinned-ledger-row');
          pinnedRows.forEach((tr) => {{
            if (tr.style.display === 'none') return;
            totalPinnedRows += 1;
            tr.style.setProperty('--pinned-row-top', cumulativeTop.toFixed(2) + 'px');
            cumulativeTop += tr.getBoundingClientRect().height;
          }});
        }}
      }});

      const clearPinnedBtn = document.getElementById('btn-clear-pinned-rows');
      if (clearPinnedBtn) {{
        if (totalPinnedRows > 0) {{
          clearPinnedBtn.style.display = 'inline-block';
          clearPinnedBtn.textContent = '📌 기준행 고정 해제 (' + totalPinnedRows + '건)';
        }} else {{
          clearPinnedBtn.style.display = 'none';
        }}
      }}
    }}

    function updateStickyStuckClasses() {{
      const sections = document.querySelectorAll('.section');
      if (!freezeHeadersEnabled || document.body.classList.contains('unfreeze-headers')) {{
        sections.forEach((sec) => sec.classList.remove('is-stuck'));
        return;
      }}
      sections.forEach((sec) => {{
        let hasTable = false;
        for (let i = 0; i < sec.children.length; i += 1) {{
          if (sec.children[i].classList && sec.children[i].classList.contains('sticky-ledger-table')) {{
            hasTable = true;
            break;
          }}
        }}
        if (!hasTable) return;
        const rect = sec.getBoundingClientRect();
        const isStuck = rect.top <= 2 && rect.bottom > 110;
        sec.classList.toggle('is-stuck', isStuck);
      }});
    }}

    function applyFreezeHeaderState(enabled) {{
      freezeHeadersEnabled = !!enabled;
      document.body.classList.toggle('unfreeze-headers', !freezeHeadersEnabled);
      const topBtn = document.getElementById('btn-toggle-freeze-header');
      const ledgerBtn = document.getElementById('btn-ledger-freeze-header');
      if (topBtn) {{
        topBtn.classList.toggle('off', !freezeHeadersEnabled);
        topBtn.textContent = freezeHeadersEnabled ? '📌 상단 행 고정 ON' : '📌 상단 행 고정 OFF';
      }}
      if (ledgerBtn) {{
        ledgerBtn.classList.toggle('off', !freezeHeadersEnabled);
        ledgerBtn.textContent = freezeHeadersEnabled ? '📌 행 고정 ON' : '📌 행 고정 OFF';
      }}
      syncStickySectionOffsets();
      updateStickyStuckClasses();
    }}

    function toggleFreezeHeaders() {{
      const nextState = !freezeHeadersEnabled;
      saveFreezePreference(nextState);
      applyFreezeHeaderState(nextState);
    }}

    function clearAllPinnedLedgerRows() {{
      const pinned = document.querySelectorAll('tr.pinned-ledger-row');
      pinned.forEach((tr) => {{
        tr.classList.remove('pinned-ledger-row');
        tr.style.removeProperty('--pinned-row-top');
      }});
      syncStickySectionOffsets();
    }}

    function scrollToDashboardTop() {{
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }}

    (function initStickyLedgerFreeze() {{
      applyFreezeHeaderState(readSavedFreezePreference());

      window.addEventListener('scroll', function() {{
        if (stickyScrollRafPending) return;
        stickyScrollRafPending = true;
        window.requestAnimationFrame(function() {{
          stickyScrollRafPending = false;
          updateStickyStuckClasses();
        }});
      }}, {{ passive: true }});

      window.addEventListener('resize', function() {{
        syncStickySectionOffsets();
        updateStickyStuckClasses();
      }});

      if (typeof ResizeObserver !== 'undefined') {{
        const ro = new ResizeObserver(function() {{
          syncStickySectionOffsets();
        }});
        document.querySelectorAll('.section-sticky-bar, .sticky-ledger-table > thead').forEach((el) => {{
          ro.observe(el);
        }});
      }}

      document.addEventListener('mouseover', function(ev) {{
        const target = ev.target;
        const td = target && target.closest ? target.closest('tbody td') : null;
        if (!td || td.colSpan > 1) {{
          setHoverHeaderCell(null);
          return;
        }}
        const tr = td.parentElement;
        if (!tr || tr.classList.contains('acc-detail-row')) {{
          setHoverHeaderCell(null);
          return;
        }}
        const tbl = tr.closest('table.sticky-ledger-table, table.acc-detail-table');
        if (!tbl || !tbl.tHead || !tbl.tHead.rows || !tbl.tHead.rows[0]) {{
          setHoverHeaderCell(null);
          return;
        }}
        const headCell = tbl.tHead.rows[0].cells[td.cellIndex] || null;
        setHoverHeaderCell(headCell);
      }});

      document.addEventListener('mouseleave', function() {{
        setHoverHeaderCell(null);
      }});

      document.addEventListener('click', function(ev) {{
        const target = ev.target;
        const pinCell = target && target.closest ? target.closest('td.tx-pin-cell') : null;
        if (!pinCell) return;
        const tr = pinCell.parentElement;
        if (!tr) return;
        tr.classList.toggle('pinned-ledger-row');
        if (!tr.classList.contains('pinned-ledger-row')) {{
          tr.style.removeProperty('--pinned-row-top');
        }}
        syncStickySectionOffsets();
      }});
    }})();

    (function initUrlFindQuery() {{
      try {{
        const params = new URLSearchParams(window.location.search || '');
        const initialFind = params.get('find') || params.get('q') || '';
        if (initialFind.trim()) {{
          openCtrlFSearch(initialFind.trim());
        }}
      }} catch (e) {{}}
    }})();

    const CORP_ISSUER_PREFIX_MAP = {{
      WOORI: '우리법인',
      KB: 'KB국민법인',
      SHINHAN: '신한법인',
      HANA: '하나법인',
      SAMSUNG: '삼성법인',
      HYUNDAI: '현대법인',
      LOTTE: '롯데법인',
      NH: 'NH농협법인',
      IBK: 'IBK기업법인',
      BC: 'BC법인',
      CORP: '법인카드'
    }};

    function onCorpIssuerChange() {{
      const iss = document.getElementById('corp-card-issuer').value;
      const last4 = (document.getElementById('corp-card-last4').value || '').trim();
      const prefix = CORP_ISSUER_PREFIX_MAP[iss] || '법인카드';
      if (last4) {{
        document.getElementById('corp-card-label').value = `${{prefix}}(${{last4}})`;
      }}
    }}

    async function refreshCorpCardPolicyState() {{
      const res = await fetch('/api/v1/system/corp-card-policy', {{ headers: API_HEADERS }});
      if (!res.ok) return null;
      const pol = await res.json();
      document.getElementById('corp-only-mode-chk').checked = !!pol.corp_only_mode;
      document.getElementById('corp-strict-registered-chk').checked = !!pol.strict_registered_only;
      document.getElementById('corp-block-unmatched-email-chk').checked = !!pol.block_unmatched_email_orders;
      document.getElementById('corp-auto-reg-upload-chk').checked = !!pol.auto_register_on_statement_upload;
      const cards = Array.isArray(pol.registered_corp_cards) ? pol.registered_corp_cards : [];
      cachedRegisteredCorpCards = cards;
      document.getElementById('corp-reg-count').textContent = String(cards.length);
      const listEl = document.getElementById('corp-registered-list');
      if (cards.length === 0) {{
        listEl.innerHTML =
          '<div style="color:#b45309; font-size:12px; padding:6px;">' +
          '등록된 법인카드가 없습니다. 위 입력창에서 끝 4자리를 추가하거나 법인카드 명세서를 업로드해 주세요.' +
          '</div>';
      }} else {{
        let rows = '';
        cards.forEach((c, idx) => {{
          const c4 = escHtml(c.card_last4);
          const lbl = escHtml(c.card_label || c.label || c.card_last4);
          const iss = escHtml(c.issuer || 'CORP');
          rows +=
            '<div style="display:flex; justify-content:space-between; align-items:center; ' +
            'padding:6px 4px; border-bottom:1px solid #e2e8f0;">' +
            '<div><span class="badge card" style="background:#0f766e; color:#fff; margin-right:8px;">' +
            lbl + '</span>' +
            '<code style="font-size:12px;">끝 4자리/식별자: ' + c4 + '</code> ' +
            '<span style="color:#64748b; font-size:11px;">(' + iss + ')</span></div>' +
            '<button class="danger" style="padding:3px 8px; font-size:11px;" ' +
            'onclick="deleteRegisteredCorpCardByIdx(' + idx + ')">삭제</button>' +
            '</div>';
        }});
        listEl.innerHTML = rows;
      }}
      return pol;
    }}

    async function openCorpCardModal() {{
      document.getElementById('corp-card-modal-backdrop').classList.add('open');
      await refreshCorpCardPolicyState();
    }}

    function closeCorpCardModal() {{
      document.getElementById('corp-card-modal-backdrop').classList.remove('open');
    }}

    function onCorpCardBackdropClick(ev) {{
      if (ev.target && ev.target.id === 'corp-card-modal-backdrop') {{
        closeCorpCardModal();
      }}
    }}

    async function saveCorpCardPolicySettings() {{
      const st = document.getElementById('corp-policy-status');
      if (st) {{
        st.style.color = '#1e40af';
        st.textContent = '⏳ 카드 전용 수집 정책을 저장하는 중입니다...';
      }}
      const bodyObj = {{
        corp_only_mode: document.getElementById('corp-only-mode-chk').checked,
        strict_registered_only: document.getElementById('corp-strict-registered-chk').checked,
        block_unmatched_email_orders: document.getElementById('corp-block-unmatched-email-chk').checked,
        auto_register_on_statement_upload: document.getElementById('corp-auto-reg-upload-chk').checked
      }};
      const res = await fetch('/api/v1/system/corp-card-policy', {{
        method: 'POST',
        headers: API_HEADERS,
        body: JSON.stringify(bodyObj)
      }});
      if (res.ok) {{
        if (st) {{
          st.style.color = '#0f766e';
          st.textContent = '✅ 카드 전용 모드 정책이 저장되었습니다.';
        }}
        setTimeout(() => {{ window.location.reload(); }}, 700);
      }} else if (st) {{
        st.style.color = '#b91c1c';
        st.textContent = '❌ 카드 정책 저장 중 오류가 발생했습니다.';
      }}
    }}

    async function registerNewCorpCard() {{
      const st = document.getElementById('corp-policy-status');
      const iss = document.getElementById('corp-card-issuer').value;
      const last4 = (document.getElementById('corp-card-last4').value || '').trim();
      let label = (document.getElementById('corp-card-label').value || '').trim();
      if (!last4) {{
        st.style.color = '#b91c1c';
        st.textContent = '⚠️ 카드 끝 4자리 번호를 입력해 주세요.';
        return;
      }}
      if (!label) {{
        const prefix = CORP_ISSUER_PREFIX_MAP[iss] || '법인카드';
        label = `${{prefix}}(${{last4}})`;
      }}
      if (st) {{
        st.style.color = '#1e40af';
        st.textContent = '⏳ 카드 [' + label + '] 정보를 등록하는 중입니다...';
      }}
      const res = await fetch('/api/v1/system/corp-card-policy', {{
        method: 'POST',
        headers: API_HEADERS,
        body: JSON.stringify({{
          issuer: iss,
          card_last4: last4,
          label: label
        }})
      }});
      if (res.ok) {{
        document.getElementById('corp-card-last4').value = '';
        document.getElementById('corp-card-label').value = '';
        st.style.color = '#0f766e';
        st.textContent = `✅ 카드 [${{label}}] 등록 완료!`;
        await refreshCorpCardPolicyState();
      }} else if (st) {{
        st.style.color = '#b91c1c';
        st.textContent = '❌ 카드 등록 중 오류가 발생했습니다.';
      }}
    }}

    let cachedRegisteredCorpCards = [];
    async function deleteRegisteredCorpCardByIdx(idx) {{
      const entry = cachedRegisteredCorpCards[idx];
      if (!entry || !entry.card_last4) return;
      await deleteRegisteredCorpCard(entry.card_last4);
    }}

    async function deleteRegisteredCorpCard(cardLast4) {{
      const st = document.getElementById('corp-policy-status');
      if (st) {{
        st.style.color = '#1e40af';
        st.textContent = '⏳ 등록 카드(' + cardLast4 + ')를 삭제하는 중입니다...';
      }}
      const res = await fetch('/api/v1/system/corp-cards/' + encodeURIComponent(cardLast4), {{
        method: 'DELETE',
        headers: API_HEADERS
      }});
      if (res.ok) {{
        await refreshCorpCardPolicyState();
        if (st) {{
          st.style.color = '#0f766e';
          st.textContent = '✅ 등록 카드(' + cardLast4 + ') 삭제 완료!';
        }}
      }}
    }}

    function uploadCorpStatementFile(inputEl) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length) return;
      const portalEl = document.getElementById('corp-upload-portal');
      const portal = (portalEl && portalEl.value) ? portalEl.value : 'HOMETAX';
      runBatchStatementIngest(files, portal);
    }}

    function openGraphAuditModal() {{
      const bd = document.getElementById('graph-audit-modal-backdrop');
      if (bd) bd.classList.add('open');
    }}

    function closeGraphAuditModal() {{
      const bd = document.getElementById('graph-audit-modal-backdrop');
      if (bd) bd.classList.remove('open');
    }}

    function onGraphAuditBackdropClick(ev) {{
      if (ev.target && ev.target.id === 'graph-audit-modal-backdrop') {{
        closeGraphAuditModal();
      }}
    }}

    async function runPreExportTaxAudit() {{
      const ymInput = document.getElementById('audit-year-month');
      const incChk = document.getElementById('audit-include-exported-chk');
      const outEl = document.getElementById('audit-graph-results');
      const ym = ymInput ? String(ymInput.value || '').replace(/\\D/g, '') : '';
      if (ym.length !== 6) {{
        if (outEl) {{
          outEl.innerHTML = '<span style="color:#b91c1c; font-weight:700;">'
            + '⚠️ 귀속연월 6자리(예: 202611)를 입력해 주세요.</span>';
        }}
        return;
      }}
      if (ymInput) ymInput.value = ym;
      if (outEl) outEl.textContent = '병렬 세무감사 그래프를 실행하는 중...';
      try {{
        const res = await fetch('/api/v1/audits/tax-pack/' + encodeURIComponent(ym), {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{
            include_exported: !!(incChk && incChk.checked),
            auto_revert_unverified_to_queue: false
          }})
        }});
        const d = await res.json();
        if (!res.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">오류: '
              + escHtml(d.detail || res.statusText) + '</span>';
          }}
          return;
        }}
        const badge = d.ready_for_export
          ? '<span style="background:#dcfce7; color:#166534; padding:2px 7px; border-radius:4px; '
            + 'font-weight:700;">✅ 세무 제출 준비 완료</span>'
          : '<span style="background:#fee2e2; color:#b91c1c; padding:2px 7px; border-radius:4px; '
            + 'font-weight:700;">⚠️ 보완 필요 (' + Number(d.error_count || 0) + '건)</span>';
        const nodesTxt = Array.isArray(d.visited_nodes) ? d.visited_nodes.join(' → ') : '';
        let htmlOut = '<div style="margin-bottom:6px;">' + badge
          + ' · 스캔: <strong>' + Number(d.scanned_count || 0) + '건</strong>'
          + ' · 오류: <strong>' + Number(d.error_count || 0) + '건</strong>'
          + ' · 경고: <strong>' + Number(d.warning_count || 0) + '건</strong></div>'
          + '<div style="font-size:11px; color:#64748b; margin-bottom:6px;">경로: '
          + escHtml(nodesTxt) + '</div>';
        const issues = Array.isArray(d.issues) ? d.issues : [];
        if (issues.length === 0) {{
          htmlOut += '<div style="color:#166534; font-weight:700;">'
            + '적발된 세무 리스크 또는 증빙 누락 항목이 없습니다.</div>';
        }} else {{
          htmlOut += '<div style="max-height:170px; overflow-y:auto; border:1px solid #e2e8f0; '
            + 'border-radius:6px; background:#fff; padding:6px;">';
          issues.slice(0, 30).forEach((iss) => {{
            const isErr = iss.severity === 'ERROR';
            const sevColor = isErr ? '#b91c1c' : '#b45309';
            const txBtn = iss.tx_id
              ? (' <a href="javascript:void(0)" class="tx-date-link" onclick="openReceiptModal('
                + Number(iss.tx_id) + ')">#' + Number(iss.tx_id) + '</a>'
                + ' <button type="button" class="secondary" style="padding:2px 6px; font-size:11px;" '
                + 'onclick="runTxWorkflowGraph(' + Number(iss.tx_id) + ')">🔄 그래프 소명</button>')
              : '';
            htmlOut += '<div style="padding:4px 2px; border-bottom:1px dashed #e2e8f0;">'
              + '<strong style="color:' + sevColor + ';">[' + escHtml(iss.severity) + '/'
              + escHtml(iss.category) + ']</strong> '
              + escHtml(iss.message) + txBtn + '</div>';
          }});
          if (issues.length > 30) {{
            htmlOut += '<div style="color:#64748b; padding:4px;">외 ' + (issues.length - 30) + '건 더 있음</div>';
          }}
          htmlOut += '</div>';
        }}
        if (outEl) outEl.innerHTML = htmlOut;
      }} catch (err) {{
        if (outEl) outEl.textContent = '요청 실패: ' + err;
      }}
    }}

    function renderWorkflowResultHtml(d) {{
      const nodesTxt = Array.isArray(d.visited_nodes) ? d.visited_nodes.join(' → ') : '';
      const stColor = d.status === 'COMPLETED' ? '#166534' : '#b45309';
      return '<div style="background:#f8fafc; border:1px solid #cbd5e1; border-radius:6px; padding:8px;">'
        + '<div>전표 <strong>#' + escHtml(d.tx_id) + '</strong> · 상태: '
        + '<strong style="color:' + stColor + ';">' + escHtml(d.status) + '</strong>'
        + (d.checkpoint_id ? ' (체크포인트 #' + escHtml(d.checkpoint_id) + ')' : '') + '</div>'
        + '<div>분류 계정: <strong>' + escHtml(d.account_code) + ' ' + escHtml(d.account_name) + '</strong>'
        + ' · VAT: <strong>' + escHtml(d.vat_deduction_type) + '</strong></div>'
        + (d.interrupt_reason
            ? '<div style="color:#b45309;">중단 사유: ' + escHtml(d.interrupt_reason) + '</div>'
            : '')
        + '<div style="font-size:11px; color:#64748b;">경로: ' + escHtml(nodesTxt) + '</div>'
        + '</div>';
    }}

    async function runTxWorkflowGraph(txId, itemHint) {{
      const txEl = document.getElementById('wf-tx-id');
      const outEl = document.getElementById('wf-graph-results');
      if (txEl) txEl.value = String(txId);
      if (outEl) outEl.textContent = '전표 #' + txId + ' 상태그래프 실행 중...';
      try {{
        const bodyObj = {{}};
        if (itemHint && String(itemHint).trim()) {{
          bodyObj.item_hint = String(itemHint).trim();
        }}
        const res = await fetch('/api/v1/workflows/transactions/' + encodeURIComponent(txId) + '/run', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify(bodyObj)
        }});
        const d = await res.json();
        if (!res.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">오류: '
              + escHtml(d.detail || res.statusText) + '</span>';
          }}
          return;
        }}
        if (outEl) outEl.innerHTML = renderWorkflowResultHtml(d);
      }} catch (err) {{
        if (outEl) outEl.textContent = '요청 실패: ' + err;
      }}
    }}

    async function runTxWorkflowFromModal() {{
      const txEl = document.getElementById('wf-tx-id');
      const hintEl = document.getElementById('wf-item-hint');
      const outEl = document.getElementById('wf-graph-results');
      const rawId = txEl ? String(txEl.value || '').replace(/[^0-9]/g, '') : '';
      if (!rawId) {{
        if (outEl) {{
          outEl.innerHTML = '<span style="color:#b91c1c;">⚠️ 실행할 전표 번호(#tx_id)를 입력하세요.</span>';
        }}
        return;
      }}
      await runTxWorkflowGraph(parseInt(rawId, 10), hintEl ? hintEl.value : '');
    }}

    async function resumeTxWorkflowFromModal() {{
      const txEl = document.getElementById('wf-tx-id');
      const accEl = document.getElementById('wf-resume-acc');
      const memoEl = document.getElementById('wf-resume-memo');
      const learnChk = document.getElementById('wf-resume-learn-chk');
      const outEl = document.getElementById('wf-graph-results');
      const rawId = txEl ? String(txEl.value || '').replace(/[^0-9]/g, '') : '';
      if (!rawId) {{
        if (outEl) {{
          outEl.innerHTML = '<span style="color:#b91c1c;">⚠️ 재개할 전표 번호(#tx_id)를 입력하세요.</span>';
        }}
        return;
      }}
      if (outEl) outEl.textContent = '전표 #' + rawId + ' 체크포인트 재개 중...';
      try {{
        const res = await fetch('/api/v1/workflows/transactions/' + encodeURIComponent(rawId) + '/resume', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{
            account_code: accEl ? accEl.value : '830',
            counterparty_info: memoEl && memoEl.value.trim() ? memoEl.value.trim() : null,
            learn_rule: learnChk ? !!learnChk.checked : true
          }})
        }});
        const d = await res.json();
        if (!res.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">오류: '
              + escHtml(d.detail || res.statusText) + '</span>';
          }}
          return;
        }}
        if (outEl) {{
          outEl.innerHTML = renderWorkflowResultHtml(d)
            + '<div style="margin-top:4px; color:#0f766e;">✅ 재개 반영 완료 (새로고침 시 원장에 표시)</div>';
        }}
      }} catch (err) {{
        if (outEl) outEl.textContent = '요청 실패: ' + err;
      }}
    }}

    async function runSnapshotBackupNow() {{
      const outEl = document.getElementById('bq-graph-results');
      if (outEl) outEl.textContent = 'SQLite 핫 스냅샷 백업을 실행 중...';
      try {{
        const res = await fetch('/api/v1/cloud/jobs/snapshot-backup', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{ verify_archive_keys: true }})
        }});
        const d = await res.json();
        if (!res.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">오류: '
              + escHtml(d.detail || res.statusText) + '</span>';
          }}
          return;
        }}
        const backendName = d.backend || d.storage_backend || 'local';
        const snapUri = d.latest_uri || d.snapshot_key || '-';
        const sizeKb = (Number(d.size_bytes || 0) / 1024).toFixed(1);
        if (outEl) {{
          outEl.innerHTML = '<div style="background:#f0fdf4; border:1px solid #86efac; '
            + 'border-radius:6px; padding:8px;">'
            + '<div><strong>✅ SQLite 스냅샷 백업 완료</strong></div>'
            + '<div>백엔드: <code>' + escHtml(backendName) + '</code>'
            + ' · 크기: <strong>' + sizeKb + ' KB</strong>'
            + ' · 아카이브 키: <strong>' + Number(d.archive_keys_count || 0) + '건</strong></div>'
            + '<div style="font-size:11px; color:#475569;">경로: <code>'
            + escHtml(snapUri) + '</code></div></div>';
        }}
      }} catch (err) {{
        if (outEl) outEl.textContent = '요청 실패: ' + err;
      }}
    }}

    async function runBigQueryGraphExport() {{
      const outEl = document.getElementById('bq-graph-results');
      if (outEl) outEl.textContent = 'BigQuery Property Graph 엔티티 추출 및 리스크 분석 중...';
      try {{
        const res = await fetch('/api/v1/analytics/bigquery-export', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{ execute_bigquery_load: false }})
        }});
        const d = await res.json();
        if (!res.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">오류: '
              + escHtml(d.detail || res.statusText) + '</span>';
          }}
          return;
        }}
        const nc = d.node_counts || {{}};
        const ec = d.edge_counts || {{}};
        const nodeSum = Object.values(nc).reduce((a, b) => a + Number(b || 0), 0);
        const edgeSum = Object.values(ec).reduce((a, b) => a + Number(b || 0), 0);
        const an = d.analytics || {{}};
        const mixed = Array.isArray(an.mixed_account_merchants) ? an.mixed_account_merchants : [];
        const recs = Array.isArray(an.item_account_recommendations) ? an.item_account_recommendations : [];
        const sites = Array.isArray(an.construction_site_rollup) ? an.construction_site_rollup : [];
        let extra = '';
        if (mixed.length > 0) {{
          extra += '<div>• 혼재 가맹점 예시: '
            + mixed.slice(0, 3).map((m) => escHtml(m.merchant_name || m.biz_reg_no)).join(', ')
            + '</div>';
        }}
        if (recs.length > 0) {{
          extra += '<div>• 품목 추천 예시: '
            + recs.slice(0, 3).map((r) => escHtml(r.normalized_keyword + '→' + r.account_name)).join(', ')
            + '</div>';
        }}
        if (sites.length > 0) {{
          extra += '<div>• 현장 원가 집계: '
            + sites.slice(0, 3).map((s) => escHtml(s.site_name) + '('
              + Number(s.total_site_cost || 0).toLocaleString('ko-KR') + '원)').join(', ')
            + '</div>';
        }}
        if (outEl) {{
          outEl.innerHTML = '<div style="background:#f8fafc; border:1px solid #93c5fd; '
            + 'border-radius:6px; padding:8px;">'
            + '<div><strong>🕸️ BigQuery 지식그래프 내보내기 완료</strong>'
            + ' (무결성: <strong>' + (d.referential_integrity_ok ? 'PASS' : 'FAIL') + '</strong>)</div>'
            + '<div>노드: <strong>' + nodeSum + '개</strong> (가맹점 ' + Number(nc.merchants || 0)
            + ' · 전표 ' + Number(nc.card_transactions || 0) + ' · 품목 '
            + Number(nc.order_line_items || 0) + ') · 엣지: <strong>' + edgeSum + '개</strong></div>'
            + '<div>혼재 가맹점 <strong>' + mixed.length + '곳</strong>'
            + ' · 품목-계정 추천 <strong>' + recs.length + '건</strong>'
            + ' · 공사현장 집계 <strong>' + sites.length + '건</strong></div>'
            + extra + '</div>';
        }}
      }} catch (err) {{
        if (outEl) outEl.textContent = '요청 실패: ' + err;
      }}
    }}

    async function runBigQueryCloudSync() {{
      const outEl = document.getElementById('bq-graph-results');
      if (outEl) outEl.textContent = '로컬 ADC / gcloud 연결 상태를 확인하는 중...';
      try {{
        const stRes = await fetch('/api/v1/analytics/bigquery-status', {{ headers: API_HEADERS }});
        const stData = await stRes.json();
        if (!stData.ready_for_cloud_load) {{
          if (outEl) {{
            outEl.innerHTML = '<div style="background:#fffbeb; border:1px solid #fcd34d; '
              + 'border-radius:6px; padding:8px;">'
              + '<div><strong>⚠️ BigQuery 실서버 인증(ADC) 미설정</strong></div>'
              + '<div>ADC 파일: <strong>' + (stData.adc_found ? '확인됨' : '미설치')
              + '</strong> · gcloud CLI: <strong>' + (stData.gcloud_cli_found ? '설치됨' : '미설치')
              + '</strong> · 프로젝트: <code>' + escHtml(stData.configured_project_id || '미지정')
              + '</code></div>'
              + '<div style="margin-top:4px; color:#92400e;">PowerShell에서 '
              + '<code>scripts/setup_gcp_bigquery.ps1 -InstallSdk -ProjectId &lt;GCP프로젝트ID&gt;</code>'
              + ' 실행 후 다시 시도해 주세요.</div></div>';
          }}
          return;
        }}
        if (outEl) outEl.textContent = 'BigQuery 데이터셋/DDL 프로비저닝 및 실서버 적재 중...';
        const provRes = await fetch('/api/v1/analytics/bigquery-provision', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{}})
        }});
        const provData = await provRes.json();
        if (!provRes.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">프로비저닝 오류: '
              + escHtml(provData.detail || provRes.statusText) + '</span>';
          }}
          return;
        }}
        const expRes = await fetch('/api/v1/analytics/bigquery-export', {{
          method: 'POST',
          headers: API_HEADERS,
          body: JSON.stringify({{ execute_bigquery_load: true, run_gql_audit: true }})
        }});
        const expData = await expRes.json();
        if (!expRes.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">적재 오류: '
              + escHtml(expData.detail || expRes.statusText) + '</span>';
          }}
          return;
        }}
        const bqLoad = expData.bigquery_load || {{}};
        const loadedTbls = bqLoad.loaded_counts ? Object.keys(bqLoad.loaded_counts).length : 0;
        const gqlRows = Array.isArray(expData.gql_audit_rows) ? expData.gql_audit_rows : [];
        if (outEl) {{
          outEl.innerHTML = '<div style="background:#f0fdf4; border:1px solid #86efac; '
            + 'border-radius:6px; padding:8px;">'
            + '<div><strong>🚀 BigQuery 실서버 적재 및 GQL 감사 완료</strong></div>'
            + '<div>대상: <code>' + escHtml(provData.project_id + '.' + provData.dataset_id)
            + '</code> (데이터셋: ' + escHtml(provData.dataset_status)
            + ', DDL ' + Number(provData.ddl_statements_executed || 0) + '문 실행)</div>'
            + '<div>적재 테이블: <strong>' + loadedTbls + '개</strong>'
            + ' · 원격 GQL 감사 결과: <strong>' + gqlRows.length + '건</strong></div></div>';
        }}
      }} catch (err) {{
        if (outEl) outEl.textContent = '요청 실패: ' + err;
      }}
    }}

    async function runEngineeringGraphCheck() {{
      const outEl = document.getElementById('bq-graph-results');
      if (outEl) outEl.textContent = '코드·런타임·스키마·상태그래프 무결성을 검증 중...';
      try {{
        const res = await fetch('/api/v1/system/engineering-graph', {{ headers: API_HEADERS }});
        const d = await res.json();
        if (!res.ok) {{
          if (outEl) {{
            outEl.innerHTML = '<span style="color:#b91c1c;">오류: '
              + escHtml(d.detail || res.statusText) + '</span>';
          }}
          return;
        }}
        const sm = d.summary || {{}};
        const statusBadge = d.passed
          ? '<span style="color:#166534; font-weight:800;">✅ PASS (무결성 검증 통과)</span>'
          : '<span style="color:#b91c1c; font-weight:800;">❌ FAIL ('
            + (Array.isArray(d.errors) ? d.errors.length : 0) + '건 오류)</span>';
        const errBlock = (!d.passed && Array.isArray(d.errors))
          ? ('<div style="color:#b91c1c; margin-top:4px;">'
            + d.errors.map((e) => escHtml(e)).join('<br/>') + '</div>')
          : '';
        if (outEl) {{
          outEl.innerHTML = '<div style="background:#f8fafc; border:1px solid #cbd5e1; '
            + 'border-radius:6px; padding:8px;">'
            + '<div><strong>🏗️ 파이프라인·코드 그래프 검증: </strong>' + statusBadge + '</div>'
            + '<div>모듈: <strong>' + Number(sm.module_count || 0) + '개</strong>'
            + ' · 순환참조: <strong>' + Number(sm.cycle_count || 0) + '건</strong>'
            + ' · 미테스트 모듈: <strong>' + Number(sm.untested_module_count || 0) + '개</strong></div>'
            + '<div>자동직결 라우트: <strong>' + Number(sm.autowire_verified_count || 0) + '/5개</strong>'
            + ' · StateGraph 노드: <strong>' + Number(sm.state_graph_node_count || 0) + '개</strong>'
            + ' · DB 테이블: <strong>' + Number(sm.sqlite_table_count || 0) + '개</strong>'
            + ' · BQ 테이블: <strong>' + Number(sm.bq_table_count || 0) + '개</strong></div>'
            + errBlock + '</div>';
        }}
      }} catch (err) {{
        if (outEl) outEl.textContent = '요청 실패: ' + err;
      }}
    }}

    function openCloudSyncModal() {{
      const bd = document.getElementById('cloud-sync-modal-backdrop');
      if (bd) bd.classList.add('open');
      loadCloudSyncStatus();
    }}

    function closeCloudSyncModal() {{
      const bd = document.getElementById('cloud-sync-modal-backdrop');
      if (bd) bd.classList.remove('open');
    }}

    function onCloudSyncBackdropClick(ev) {{
      if (ev.target && ev.target.id === 'cloud-sync-modal-backdrop') {{
        closeCloudSyncModal();
      }}
    }}

    function _applyCloudBadgeState(data) {{
      const badge = document.getElementById('cloud-sync-badge');
      if (!badge || !data) return;
      if (data.mode === 'cloud_instance') {{
        const ver = (data.local && data.local.version) ? data.local.version : '';
        badge.style.background = '#dcfce7';
        badge.style.color = '#166534';
        badge.textContent = '☁️ 클라우드 본프로그램 운영 중 (v' + ver + ')';
        return;
      }}
      if (!data.configured) {{
        badge.style.background = '#f1f5f9';
        badge.style.color = '#475569';
        badge.textContent = '🛠️ PC 디버깅 (클라우드 미연결)';
        return;
      }}
      if (!data.reachable) {{
        badge.style.background = '#fee2e2';
        badge.style.color = '#991b1b';
        badge.textContent = '⚠️ 클라우드 본프로그램 응답 없음';
        return;
      }}
      if (data.in_sync) {{
        const cver = (data.cloud && data.cloud.version) ? data.cloud.version : '';
        badge.style.background = '#dcfce7';
        badge.style.color = '#166534';
        badge.textContent = '🛠️ PC·클라우드 동기화 일치 (v' + cver + ')';
      }} else {{
        badge.style.background = '#fef3c7';
        badge.style.color = '#92400e';
        badge.textContent = '⚠️ 클라우드→PC 동기화 필요';
      }}
    }}

    async function loadCloudSyncStatus() {{
      const banner = document.getElementById('cloud-sync-summary-banner');
      const tbody = document.getElementById('cloud-sync-compare-tbody');
      const openLink = document.getElementById('cloud-dashboard-open-link');
      const pullBtn = document.getElementById('btn-cloud-pull');
      const scopeSel = document.getElementById('cloud-pull-scope');
      if (banner) {{
        banner.textContent = '⏳ 클라우드 본프로그램 및 PC 디버깅 상태를 조회하는 중입니다...';
      }}
      try {{
        const res = await fetch('/api/v1/cloud/sync/status', {{ headers: API_HEADERS }});
        if (!res.ok) return;
        const d = await res.json();
        _applyCloudBadgeState(d);

        if (openLink) {{
          if (d.cloud_url) {{
            openLink.href = d.cloud_url + DASHBOARD_BASE_PATH;
            openLink.style.display = 'inline';
          }} else {{
            openLink.style.display = 'none';
          }}
        }}

        const loc = d.local || {{}};
        const cld = d.cloud || {{}};
        if (d.mode === 'cloud_instance') {{
          if (pullBtn) pullBtn.disabled = true;
          if (scopeSel) scopeSel.disabled = true;
          if (banner) {{
            banner.style.background = '#f0fdf4';
            banner.style.borderColor = '#86efac';
            banner.innerHTML = '<strong>☁️ 현재 접속 화면이 클라우드 본프로그램(Cloud Run)입니다.</strong> '
              + '(사업자: <strong>' + escHtml(d.company_name || ACTIVE_COMPANY_NAME) + '</strong> · '
              + '버전: <code>v' + escHtml(loc.version || '-') + '</code> · 전표 '
              + Number(loc.tx_count || 0).toLocaleString() + '건 · '
              + '<strong>PC 데이터 수신 차단됨</strong>)';
          }}
        }} else if (!d.configured || !d.reachable) {{
          if (banner) {{
            banner.style.background = '#fef2f2';
            banner.style.borderColor = '#fca5a5';
            banner.innerHTML = '<strong>⚠️ 클라우드 연결 확인 필요:</strong> '
              + escHtml((d.diff_reasons || []).join(' / ') || '연결 불가');
          }}
        }} else if (d.in_sync) {{
          if (pullBtn) pullBtn.disabled = false;
          if (banner) {{
            banner.style.background = '#f0fdf4';
            banner.style.borderColor = '#86efac';
            banner.innerHTML = '<strong>✅ PC 디버깅 원장과 클라우드 본프로그램('
              + escHtml(d.company_name || ACTIVE_COMPANY_NAME) + ') 데이터가 일치합니다.</strong> '
              + '(<code>' + escHtml(d.cloud_url || '') + '</code>)';
          }}
        }} else {{
          if (pullBtn) pullBtn.disabled = false;
          if (banner) {{
            banner.style.background = '#fffbeb';
            banner.style.borderColor = '#fcd34d';
            const reasons = Array.isArray(d.diff_reasons) ? d.diff_reasons : [];
            banner.innerHTML = '<strong>⚠️ 클라우드 본프로그램과 PC 디버깅 원장 간 차이가 감지되었습니다:</strong><br/>'
              + reasons.map((r) => '• ' + escHtml(r)).join('<br/>');
          }}
        }}

        if (tbody) {{
          const fmtAmt = (v) => (v === null || v === undefined)
            ? '<span style="color:#94a3b8;">-</span>'
            : (Number(v).toLocaleString() + '원');
          const fmtCnt = (v) => (v === null || v === undefined)
            ? '-'
            : (Number(v).toLocaleString() + '건');
          const okTag = (ok) => ok
            ? '<span style="color:#166534; font-weight:700;">✅ 일치</span>'
            : '<span style="color:#b45309; font-weight:700;">⚠️ 다름</span>';
          tbody.innerHTML = ''
            + '<tr><td><strong>프로그램 버전</strong></td>'
            + '<td><code>v' + escHtml(loc.version || '-') + '</code></td>'
            + '<td><code>' + (cld.version ? ('v' + escHtml(cld.version)) : '-') + '</code></td>'
            + '<td>' + okTag(Boolean(d.version_match)) + '</td></tr>'
            + '<tr><td><strong>전체 전표 건수</strong></td>'
            + '<td>' + fmtCnt(loc.tx_count) + ' (경비제외 ' + Number(loc.excluded_tx_count || 0) + '건)</td>'
            + '<td>' + fmtCnt(cld.tx_count) + '</td>'
            + '<td>' + okTag(Boolean(d.tx_count_match)) + '</td></tr>'
            + '<tr><td><strong>인정 경비 합계</strong></td>'
            + '<td>' + fmtAmt(loc.active_total_amount) + '</td>'
            + '<td>' + fmtAmt(cld.active_total_amount) + '</td>'
            + '<td>' + okTag(Boolean(d.amount_match)) + '</td></tr>'
            + '<tr><td><strong>활성 세무규칙 / 최종수정</strong></td>'
            + '<td>' + Number(loc.active_tax_rules || 0) + '개 / ' + escHtml(loc.max_updated_at || '-') + '</td>'
            + '<td>' + Number(cld.active_tax_rules || 0) + '개 / ' + escHtml(cld.max_updated_at || '-') + '</td>'
            + '<td>' + okTag(Boolean(d.in_sync)) + '</td></tr>';
        }}
      }} catch (err) {{
        if (banner) banner.textContent = '❌ 상태 조회 오류: ' + err;
      }}
    }}

    async function pushLedgerToCloud() {{
      const outEl = document.getElementById('cloud-sync-action-result');
      const blockedMsg = '🔒 보안 정책: 클라우드 본프로그램은 PC 디버깅 데이터를 동기화(덮어쓰기) 받지 않습니다.';
      if (outEl) {{
        outEl.innerHTML = '<span style="color:#b91c1c; font-weight:700;">' + blockedMsg + '</span>';
      }}
      window.alert(blockedMsg);
    }}

    async function pullLedgerFromCloud() {{
      if (IS_CLOUD_MAIN_MODE) {{
        window.alert('현재 접속 화면은 클라우드 본프로그램입니다. PC 디버깅 프로그램에서만 실행할 수 있습니다.');
        return;
      }}
      const scopeSel = document.getElementById('cloud-pull-scope');
      const cfgChk = document.getElementById('cloud-pull-configs-chk');
      const scopeVal = scopeSel ? (scopeSel.value || 'all') : 'all';
      const syncConfigs = cfgChk ? !!cfgChk.checked : true;
      const scopeLabel = scopeVal === 'all'
        ? '전체 사업자 (법인 디자인도하다 + 개인 이스케이프디)'
        : (scopeVal === 'personal' ? '개인회사 이스케이프디' : '법인회사 디자인도하다');
      const pullMsg = '클라우드 본프로그램에서 [' + scopeLabel + '] 원장을 '
        + '현재 PC 디버깅 환경으로 동기화하시겠습니까?\\n'
        + '(기존 PC 원장은 archive/backups/ 폴더에 안전 백업됩니다)';
      if (!confirm(pullMsg)) return;
      const outEl = document.getElementById('cloud-sync-action-result');
      const btn = document.getElementById('btn-cloud-pull');
      if (btn) btn.disabled = true;
      if (outEl) {{
        outEl.innerHTML = '⏳ 로컬 안전 백업 생성 후 클라우드 본프로그램([' + escHtml(scopeLabel)
          + ']) 데이터를 PC로 동기화하는 중입니다...';
      }}
      try {{
        const data = await runTrackedAction({{
          title: '⏳ 클라우드 → PC 디버깅 원장 동기화 진행 중...',
          stepLabel: scopeLabel + ' 스냅샷 수신 및 로컬 반영 중',
          runFn: async function() {{
            const res = await fetch('/api/v1/cloud/sync/pull', {{
              method: 'POST',
              headers: API_HEADERS,
              body: JSON.stringify({{
                sync_configs: syncConfigs,
                company_scope: scopeVal
              }})
            }});
            const payload = await res.json().catch(() => ({{}}));
            if (!res.ok) {{
              throw new Error(extractUploadErrorMessage(payload, res.status));
            }}
            return payload;
          }},
          doneTitle: '✅ 클라우드 → PC 동기화 완료',
          doneSubtitle: '[' + scopeLabel + '] 클라우드 본프로그램 데이터가 PC 디버깅 원장에 반영되었습니다.',
          buildSummary: function(d) {{
            const synced = Array.isArray(d.synced_companies) ? d.synced_companies : [];
            if (synced.length > 0) {{
              return synced.map(function(c) {{
                const fp = c.fingerprint || {{}};
                return '• <strong>' + escapeUploadHtml(c.company_name || c.company_id) + '</strong>: 전표 <strong>'
                  + Number(fp.tx_count || 0).toLocaleString('ko-KR') + '건</strong> ('
                  + Math.max(1, Math.round(Number(c.bytes_received || 0) / 1024)) + ' KB)';
              }}).join('<br/>');
            }}
            return '동기화 완료';
          }},
          onConfirm: function() {{ window.location.reload(); }}
        }});
        if (data && outEl) {{
          outEl.innerHTML = '<span style="color:#166534; font-weight:700;">'
            + '✅ 클라우드 본프로그램 데이터 → PC 디버깅 원장 동기화가 완료되었습니다!</span>';
        }}
      }} finally {{
        if (btn) btn.disabled = false;
      }}
    }}

    const MERCHANT_AGENT_ACCOUNT_OPTIONS = [
      ['501', '501 원재료비'],
      ['511', '511 외주용역비'],
      ['811', '811 복리후생비'],
      ['812', '812 여비교통비'],
      ['813', '813 기업업무추진비'],
      ['821', '821 보험료'],
      ['822', '822 차량유지비'],
      ['826', '826 도서인쇄비'],
      ['830', '830 소모품비'],
      ['831', '831 지급수수료'],
      ['212', '212 비품'],
      ['900', '900 경비제외'],
      ['999', '999 미분류']
    ];

    function openMerchantAgentModal() {{
      const el = document.getElementById('merchant-agent-modal-backdrop');
      if (el) el.style.display = 'flex';
      loadMerchantAgentQueue();
    }}

    function closeMerchantAgentModal() {{
      const el = document.getElementById('merchant-agent-modal-backdrop');
      if (el) el.style.display = 'none';
    }}

    function onMerchantAgentBackdropClick(ev) {{
      if (ev && ev.target && ev.target.id === 'merchant-agent-modal-backdrop') {{
        closeMerchantAgentModal();
      }}
    }}

    function toggleAllMerchantQueueChecks(masterEl) {{
      const checked = !!(masterEl && masterEl.checked);
      document.querySelectorAll('.ma-cluster-chk').forEach((chk) => {{
        chk.checked = checked;
      }});
    }}

    function renderMerchantAgentQueueTable(data) {{
      const sumEl = document.getElementById('ma-queue-summary');
      const wrapEl = document.getElementById('ma-queue-table-wrap');
      if (!wrapEl) return;
      const counts = data.counts_by_status || {{}};
      if (sumEl) {{
        sumEl.innerHTML = '활성 미분류 클러스터: <strong>'
          + Number(data.total_active_999_clusters || 0) + '개</strong> ('
          + Number(data.total_active_999_tx_count || 0) + '건) · '
          + '검토대기: <strong>' + Number(counts.PENDING_REVIEW || 0) + '</strong> · '
          + '미분석: <strong>' + Number(counts.UNANALYZED || 0) + '</strong> · '
          + '자동확정: <strong>' + Number(counts.AUTO_APPLIED || 0) + '</strong> · '
          + '승인됨: <strong>' + Number(counts.APPROVED || 0) + '</strong> · '
          + '보류: <strong>' + Number(counts.DISMISSED || 0) + '</strong>';
      }}
      const items = Array.isArray(data.items) ? data.items : [];
      if (items.length === 0) {{
        wrapEl.innerHTML = '<div style="padding:18px; text-align:center; color:#64748b; font-size:13px;">'
          + '선택한 필터 조건에 해당하는 가맹점 클러스터가 없습니다.</div>';
        return;
      }}
      let rowsHtml = '<table style="width:100%; border-collapse:collapse; font-size:12px;">'
        + '<thead style="background:#f8fafc; position:sticky; top:0; z-index:2;">'
        + '<tr>'
        + '<th style="padding:7px 6px; width:28px;"><input type="checkbox" '
        + 'onchange="toggleAllMerchantQueueChecks(this)" /></th>'
        + '<th style="padding:7px 6px; text-align:left;">대표 상호명 · 사업자</th>'
        + '<th style="padding:7px 6px; text-align:right;">미분류 건수/금액</th>'
        + '<th style="padding:7px 6px; text-align:left;">식별 업종 · 검색 근거</th>'
        + '<th style="padding:7px 6px; text-align:left;">추천 계정과목 · 적요</th>'
        + '<th style="padding:7px 6px; text-align:center;">신뢰도/상태</th>'
        + '<th style="padding:7px 6px; text-align:center;">검토 실행</th>'
        + '</tr></thead><tbody>';

      items.forEach((it, idx) => {{
        const cKey = String(it.cluster_key || '');
        const sugCode = String(it.suggested_account_code || '999');
        const optsHtml = MERCHANT_AGENT_ACCOUNT_OPTIONS.map((pair) => {{
          const sel = pair[0] === sugCode ? ' selected' : '';
          return '<option value="' + pair[0] + '"' + sel + '>' + escHtml(pair[1]) + '</option>';
        }}).join('');
        const variants = Array.isArray(it.variant_names) ? it.variant_names : [];
        const varBadge = variants.length > 1
          ? (' <span style="font-size:10.5px; color:#4f46e5;" title="'
            + escHtml(variants.join(', ')) + '">(변형 ' + variants.length + '종)</span>')
          : '';
        const bizTxt = it.biz_reg_no
          ? ('<div style="font-size:11px; color:#64748b;">사업자: ' + escHtml(it.biz_reg_no) + '</div>')
          : '';
        const indTxt = escHtml(it.inferred_industry || '분석 전');
        const gSum = it.grounding_summary
          ? ('<div style="font-size:10.5px; color:#0369a1; margin-top:2px;">🔎 '
            + escHtml(it.grounding_summary) + '</div>')
          : '';
        const srcs = Array.isArray(it.grounding_sources) ? it.grounding_sources : [];
        const srcLinks = srcs.slice(0, 2).map((s) => {{
          const u = String(s.url || '');
          const t = String(s.title || '출처');
          if (!u) return '';
          return '<a href="' + escHtml(u) + '" target="_blank" rel="noopener" '
            + 'style="font-size:10.5px; margin-right:6px; color:#2563eb;">[' + escHtml(t) + ']</a>';
        }}).join('');
        const confPct = Math.round(Number(it.confidence || 0) * 100);
        const confBg = confPct >= 85 ? '#dcfce7' : (confPct >= 70 ? '#fef3c7' : '#f1f5f9');
        const confFg = confPct >= 85 ? '#166534' : (confPct >= 70 ? '#92400e' : '#475569');
        const memoVal = escHtml(it.suggested_memo || '');
        rowsHtml += '<tr style="border-top:1px solid #e2e8f0;">'
          + '<td style="padding:6px; text-align:center;"><input type="checkbox" class="ma-cluster-chk" '
          + 'data-idx="' + idx + '" value="' + escHtml(cKey) + '" /></td>'
          + '<td style="padding:6px;"><strong>' + escHtml(it.canonical_merchant_name || '') + '</strong>'
          + varBadge + bizTxt + '</td>'
          + '<td style="padding:6px; text-align:right; white-space:nowrap;"><strong>'
          + Number(it.active_999_tx_count || 0) + '건</strong><br/>'
          + Number(it.total_amount_sum || 0).toLocaleString('ko-KR') + '원</td>'
          + '<td style="padding:6px; max-width:240px;">' + indTxt + gSum + srcLinks + '</td>'
          + '<td style="padding:6px;">'
          + '<select id="ma-acc-' + idx + '" style="width:140px; margin-bottom:3px;">'
          + optsHtml + '</select><br/>'
          + '<input type="text" id="ma-memo-' + idx + '" value="' + memoVal + '" '
          + 'placeholder="적요/참석자 입력" style="width:185px; font-size:11.5px;" />'
          + '</td>'
          + '<td style="padding:6px; text-align:center; white-space:nowrap;">'
          + '<span style="background:' + confBg + '; color:' + confFg
          + '; padding:2px 6px; border-radius:4px; font-weight:700;">' + confPct + '%</span><br/>'
          + '<span style="font-size:10.5px; color:#64748b;">' + escHtml(it.review_status || '') + '</span>'
          + '</td>'
          + '<td style="padding:6px; text-align:center; white-space:nowrap;">'
          + '<button type="button" data-ckey="' + escHtml(cKey) + '" data-act="approve" '
          + 'style="background:#15803d; padding:4px 7px; font-size:11px; margin-right:3px;" '
          + 'onclick="reviewSingleMerchantCluster(' + idx + ', this.dataset.ckey, this.dataset.act)">'
          + '승인</button>'
          + '<button type="button" data-ckey="' + escHtml(cKey) + '" data-act="exclude_900" '
          + 'style="background:#b91c1c; padding:4px 7px; font-size:11px; margin-right:3px;" '
          + 'onclick="reviewSingleMerchantCluster(' + idx + ', this.dataset.ckey, this.dataset.act)">'
          + '900제외</button>'
          + '<button type="button" class="secondary" data-ckey="' + escHtml(cKey) + '" data-act="dismiss" '
          + 'style="padding:4px 7px; font-size:11px;" '
          + 'onclick="reviewSingleMerchantCluster(' + idx + ', this.dataset.ckey, this.dataset.act)">'
          + '보류</button>'
          + '</td></tr>';
      }});
      rowsHtml += '</tbody></table>';
      wrapEl.innerHTML = rowsHtml;
    }}

    async function loadMerchantAgentQueue() {{
      const filterEl = document.getElementById('ma-status-filter');
      const sumEl = document.getElementById('ma-queue-summary');
      const stFilter = filterEl ? filterEl.value : 'ALL';
      if (sumEl) sumEl.textContent = '⏳ 가맹점 분류 큐를 조회하는 중...';
      try {{
        const res = await fetch(
          '/api/v1/workflows/merchants/queue?status_filter=' + encodeURIComponent(stFilter),
          {{ headers: API_HEADERS }}
        );
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) {{
          if (sumEl) {{
            sumEl.innerHTML = '<span style="color:#b91c1c;">조회 실패: '
              + escHtml(extractUploadErrorMessage(data, res.status)) + '</span>';
          }}
          return;
        }}
        renderMerchantAgentQueueTable(data);
      }} catch (err) {{
        if (sumEl) sumEl.textContent = '큐 조회 오류: ' + err;
      }}
    }}

    async function runMerchantBatchClassify() {{
      const policyEl = document.getElementById('ma-apply-policy');
      const gChk = document.getElementById('ma-grounding-chk');
      const forceChk = document.getElementById('ma-force-reanalyze-chk');
      const policyVal = policyEl ? policyEl.value : 'auto_high_confidence';
      const useGrounding = gChk ? !!gChk.checked : true;
      const forceReanalyze = forceChk ? !!forceChk.checked : false;
      await runTrackedAction({{
        title: '⏳ 미분류 가맹점 일괄 AI·업종 분류 진행 중...',
        stepLabel: '정규화 상호 클러스터링 및 Search Grounding 업종 추론 실행 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/workflows/merchants/batch-classify', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              apply_policy: policyVal,
              use_search_grounding: useGrounding,
              force_reanalyze: forceReanalyze
            }})
          }});
          const payload = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(payload, res.status));
          }}
          return payload;
        }},
        doneTitle: '✅ 상호명 기반 일괄 분류 분석 완료',
        doneSubtitle: '고신뢰 일반경비는 반영되고, 확인이 필요한 가맹점은 승인 큐에 준비되었습니다.',
        buildSummary: function(d) {{
          return '• 분석 클러스터: <strong>' + Number(d.evaluated_clusters || 0) + '개</strong><br/>'
            + '• 즉시 원장 자동확정: <strong>' + Number(d.auto_applied_clusters || 0)
            + '개 가맹점 (' + Number(d.auto_applied_tx_count || 0) + '건)</strong><br/>'
            + '• 승인 큐 검토대기 적재: <strong>' + Number(d.queued_clusters || 0)
            + '개 가맹점 (' + Number(d.queued_tx_count || 0) + '건)</strong>';
        }},
        onConfirm: function() {{
          loadMerchantAgentQueue();
        }}
      }});
    }}

    async function reviewSingleMerchantCluster(idx, clusterKey, action) {{
      const accEl = document.getElementById('ma-acc-' + idx);
      const memoEl = document.getElementById('ma-memo-' + idx);
      const accVal = accEl ? accEl.value : null;
      const memoVal = memoEl && memoEl.value.trim() ? memoEl.value.trim() : null;
      if (action === 'approve' && (!accVal || accVal === '999')) {{
        window.alert('승인할 계정과목(999 미분류 제외)을 먼저 선택해 주세요.');
        return;
      }}
      const actionLabel = action === 'approve' ? '승인·학습' : (action === 'exclude_900' ? '900 경비제외' : '보류');
      await runTrackedAction({{
        title: '⏳ 가맹점 클러스터 ' + actionLabel + ' 반영 중...',
        stepLabel: '동일 상호 미분류 전표 일괄 업데이트 및 규칙 학습 처리 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/workflows/merchants/review', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              cluster_keys: [clusterKey],
              action: action,
              account_code: action === 'approve' ? accVal : null,
              counterparty_info: memoVal,
              learn_rule: true
            }})
          }});
          const payload = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(payload, res.status));
          }}
          return payload;
        }},
        doneTitle: '✅ 가맹점 클러스터 ' + actionLabel + ' 완료',
        doneSubtitle: '선택한 가맹점 클러스터 검토 결과가 원장에 반영되었습니다.',
        buildSummary: function(d) {{
          return '처리 클러스터: <strong>' + Number(d.processed_clusters || 0) + '개</strong> · '
            + '원장 반영 전표: <strong>' + Number(d.updated_tx_count || 0) + '건</strong>';
        }},
        onConfirm: function() {{
          loadMerchantAgentQueue();
        }}
      }});
    }}

    async function reviewSelectedMerchantClusters(action) {{
      const checked = Array.from(document.querySelectorAll('.ma-cluster-chk:checked'));
      if (checked.length === 0) {{
        window.alert('처리할 가맹점 클러스터를 먼저 체크박스로 선택해 주세요.');
        return;
      }}
      const keys = checked.map((el) => String(el.value || '')).filter((v) => v.length > 0);
      const actionLabel = action === 'approve'
        ? '일괄 승인·학습'
        : (action === 'exclude_900' ? '일괄 900 경비제외' : '일괄 보류');
      await runTrackedAction({{
        title: '⏳ 선택 가맹점 ' + keys.length + '개 ' + actionLabel + ' 진행 중...',
        stepLabel: '선택 클러스터 소속 미분류 전표 일괄 반영 중',
        runFn: async function() {{
          const res = await fetch('/api/v1/workflows/merchants/review', {{
            method: 'POST',
            headers: API_HEADERS,
            body: JSON.stringify({{
              cluster_keys: keys,
              action: action,
              learn_rule: true
            }})
          }});
          const payload = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            throw new Error(extractUploadErrorMessage(payload, res.status));
          }}
          return payload;
        }},
        doneTitle: '✅ 선택 가맹점 ' + actionLabel + ' 완료',
        doneSubtitle: '총 ' + keys.length + '개 가맹점 클러스터가 처리되었습니다.',
        buildSummary: function(d) {{
          return '처리 클러스터: <strong>' + Number(d.processed_clusters || 0) + '개</strong> · '
            + '원장 반영 전표: <strong>' + Number(d.updated_tx_count || 0) + '건</strong>';
        }},
        onConfirm: function() {{
          loadMerchantAgentQueue();
        }}
      }});
    }}

    window.addEventListener('DOMContentLoaded', () => {{
      loadCloudSyncStatus();
    }});
  </script>
</body>
</html>"""
