"""Multimodal Vision LLM Receipt OCR Parser & Ledger Linking Engine."""

import base64
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from sololedger.archiver import (
    DuplicateReceiptError,
    build_archived_filename,
    build_pending_archived_filename,
    check_duplicate_receipt_hash,
    compute_sha256_hex,
    detect_receipt_mime_type,
    save_receipt_files,
)
from sololedger.cloud_sync import resolve_archived_receipt_bytes
from sololedger.config import settings
from sololedger.dashboard import update_transaction_classification
from sololedger.merchant_service import (
    apply_merchant_tax_status_to_ledger,
    get_or_verify_merchant,
)
from sololedger.models import OcrExtractionResult, OcrLineItem, ReconcileItem
from sololedger.nts_client import validate_biz_reg_no_checksum
from sololedger.reconciler import reconcile_single_item
from sololedger.storage_backend import StorageBackend
from sololedger.tax_engine import calculate_supply_and_vat, generate_default_memo
from sololedger.telegram_bot import _detect_memo_account_override


def summarize_line_items(line_items: List[OcrLineItem]) -> Optional[str]:
    """Build concise Korean accounting item summary (e.g., '모니터암 외 2건')."""
    if not line_items:
        return None
    first_item = (line_items[0].item or "").strip()
    if not first_item:
        return None
    extra_count = len(line_items) - 1
    if extra_count > 0:
        return f"{first_item} 외 {extra_count}건"
    return first_item


def sanitize_ocr_identifiers(
    raw_biz_reg_no: Optional[str], raw_approval_no: Optional[str]
) -> Tuple[Optional[str], Optional[str]]:
    """Filter out phone numbers or long e-commerce order IDs misidentified by OCR."""
    clean_biz_no: Optional[str] = None
    if raw_biz_reg_no:
        digits = re.sub(r"\D", "", raw_biz_reg_no)
        # Reject 10-digit strings starting with Korean phone prefixes (02, 010, 031~064, 15xx, 16xx, 18xx)
        is_phone_like = digits.startswith(("02", "010", "15", "16", "18"))
        if len(digits) == 10 and not is_phone_like:
            clean_biz_no = digits

    clean_approval_no: Optional[str] = None
    if raw_approval_no:
        candidate = re.sub(r"[^A-Za-z0-9]", "", raw_approval_no.strip())
        # Standard Korean card approval numbers are 6~12 alphanumeric characters (usually 8 digits)
        if 6 <= len(candidate) <= 12:
            clean_approval_no = candidate

    return clean_biz_no, clean_approval_no


def sanitize_ocr_card_last4(raw_card_last4: Optional[str]) -> Optional[str]:
    """Extract clean 4-character card suffix (e.g. '6534' or '12*4') from OCR/user text."""
    if not raw_card_last4:
        return None
    cleaned = str(raw_card_last4).strip()
    if not cleaned or cleaned == "0000":
        return None
    m_exact = re.search(r"([0-9*]{4})\s*$", cleaned)
    if m_exact and any(ch.isdigit() for ch in m_exact.group(1)):
        cand = m_exact.group(1)
        if cand != "0000":
            return cand
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) >= 4 and digits[-4:] != "0000":
        return digits[-4:]
    return None


async def parse_receipt_image_with_vision(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    api_key: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> OcrExtractionResult:
    """Extract structured receipt fields via Gemini Multimodal Vision API.

    Falls back to a deterministic offline response when no API key and no transport are supplied.
    """
    resolved_key = api_key if api_key is not None else settings.gemini_api_key
    clean_mime = (mime_type or "image/jpeg").split(";")[0].strip().lower() or "image/jpeg"
    if not resolved_key and transport is None:
        return OcrExtractionResult(
            biz_reg_no=None,
            merchant_name="영수증가맹점",
            approval_no=None,
            card_last4=None,
            transacted_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            total_amount=0,
            line_items=[],
            confidence=0.0,
            raw_response={"mode": "OFFLINE_FALLBACK", "mime_type": clean_mime},
        )

    model_name = os.getenv("GEMINI_VISION_MODEL", "gemini-2.0-flash").strip() or "gemini-2.0-flash"
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_name}:generateContent"
    )
    prompt = (
        "Extract Korean receipt or online order details as strict JSON with keys: "
        "biz_reg_no, merchant_name, approval_no, card_last4, transacted_at (YYYY-MM-DD HH:MM:SS), "
        "total_amount (int), supply_value (int), vat_amount (int), "
        "line_items ([{item, qty, price}]), confidence (0.0~1.0)."
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": clean_mime,
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json"},
    }

    async with httpx.AsyncClient(transport=transport, timeout=25.0) as client:
        resp = await client.post(url, params={"key": resolved_key or "mock-key"}, json=payload)
        resp.raise_for_status()
        raw_json = resp.json()

    # Support either Gemini candidate wrapper or direct JSON object from mock transport
    if "candidates" in raw_json:
        text_part = raw_json["candidates"][0]["content"]["parts"][0]["text"]
        parsed_data = json.loads(text_part)
    else:
        parsed_data = dict(raw_json)

    if isinstance(parsed_data, list):
        parsed_data = (
            dict(parsed_data[0]) if parsed_data and isinstance(parsed_data[0], dict) else {}
        )
    elif isinstance(parsed_data, dict):
        parsed_data = dict(parsed_data)
    parsed_data["raw_response"] = dict(raw_json) if isinstance(raw_json, dict) else {"raw": raw_json}
    return OcrExtractionResult(**parsed_data)


async def process_and_link_receipt(
    cursor: sqlite3.Cursor,
    file_bytes: bytes,
    original_file_name: str = "receipt.jpg",
    source_channel: str = "TELEGRAM_BOT",
    explicit_tx_id: Optional[int] = None,
    explicit_card_last4: Optional[str] = None,
    manual_merchant_name: Optional[str] = None,
    manual_total_amount: Optional[int] = None,
    manual_transacted_at: Optional[str] = None,
    manual_account_code: Optional[str] = None,
    manual_memo: Optional[str] = None,
    ocr_override: Optional[OcrExtractionResult] = None,
    archive_dir: Optional[Path] = None,
    vision_transport: Optional[httpx.AsyncBaseTransport] = None,
    nts_transport: Optional[httpx.AsyncBaseTransport] = None,
    storage: Optional[StorageBackend] = None,
) -> Dict[str, Any]:
    """Full receipt processing pipeline:
    1. Compute SHA-256 hash and block duplicate uploads.
    2. Auto-detect MIME type and extract receipt fields via Vision LLM (with safe error fallback).
    3. Verify merchant NTS tax status if biz_reg_no is present.
    4. If OCR is unavailable/unrecognized (total_amount <= 0) and no explicit_tx_id or manual amount
       is provided, safely archive the photo as PENDING_MANUAL_LINK without creating a 0-KRW dummy tx.
    5. Otherwise link to existing card_transactions row (or create/reconcile) and archive normalized file.
    """
    file_hash = compute_sha256_hex(file_bytes)
    existing_receipt_id = check_duplicate_receipt_hash(cursor, file_hash)
    if existing_receipt_id is not None:
        raise DuplicateReceiptError(file_hash, existing_receipt_id)

    detected_mime = detect_receipt_mime_type(file_bytes, original_file_name).split(";")[0].strip()

    if ocr_override is not None:
        ocr_res = ocr_override
    else:
        try:
            ocr_res = await parse_receipt_image_with_vision(
                file_bytes,
                mime_type=detected_mime,
                transport=vision_transport,
            )
        except Exception as vision_exc:
            ocr_res = OcrExtractionResult(
                biz_reg_no=None,
                merchant_name="영수증가맹점",
                approval_no=None,
                card_last4=None,
                transacted_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                total_amount=0,
                line_items=[],
                confidence=0.0,
                raw_response={
                    "mode": "VISION_ERROR_FALLBACK",
                    "mime_type": detected_mime,
                    "error": str(vision_exc),
                },
            )

    effective_merchant = (
        manual_merchant_name.strip()
        if manual_merchant_name and manual_merchant_name.strip()
        else ocr_res.merchant_name
    )
    effective_total_amount = (
        int(manual_total_amount)
        if manual_total_amount is not None and int(manual_total_amount) > 0
        else int(ocr_res.total_amount or 0)
    )
    effective_transacted_at = (
        manual_transacted_at.strip()
        if manual_transacted_at and manual_transacted_at.strip()
        else ocr_res.transacted_at
    )
    resolved_card_last4 = (
        sanitize_ocr_card_last4(explicit_card_last4)
        or sanitize_ocr_card_last4(ocr_res.card_last4)
        or "0000"
    )

    clean_biz_no, clean_approval_no = sanitize_ocr_identifiers(
        ocr_res.biz_reg_no, ocr_res.approval_no
    )
    nts_status = None
    if clean_biz_no:
        nts_status = await get_or_verify_merchant(
            cursor,
            biz_reg_no=clean_biz_no,
            merchant_name=effective_merchant,
            transport=nts_transport,
        )

    # Safe guard: never create a 0-KRW dummy ledger transaction when OCR is unavailable/unrecognized
    if explicit_tx_id is None and effective_total_amount <= 0:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        pending_archived_name = build_pending_archived_filename(
            original_file_name=original_file_name,
            file_hash_sha256=file_hash,
            uploaded_at=effective_transacted_at or now_str,
        )
        orig_path, _ = save_receipt_files(
            file_bytes,
            original_file_name=original_file_name,
            archived_file_name=pending_archived_name,
            archive_dir=archive_dir,
            card_last4=resolved_card_last4 if resolved_card_last4 != "0000" else None,
            storage=storage,
        )
        line_items_str = json.dumps(
            [li.model_dump() for li in ocr_res.line_items], ensure_ascii=False
        )
        raw_ocr_str = json.dumps(ocr_res.raw_response, ensure_ascii=False)
        cursor.execute(
            """
            INSERT INTO receipt_ocr_metadata (
                tx_id, source_channel, original_file_path, archived_file_name,
                file_hash_sha256, ocr_biz_reg_no, ocr_total_amount,
                line_items_json, raw_ocr_response, ocr_confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                None,
                source_channel,
                orig_path,
                pending_archived_name,
                file_hash,
                clean_biz_no,
                0,
                line_items_str,
                raw_ocr_str,
                ocr_res.confidence,
            ),
        )
        receipt_id = int(cursor.lastrowid)
        ocr_mode = (
            str(ocr_res.raw_response.get("mode"))
            if isinstance(ocr_res.raw_response, dict) and ocr_res.raw_response.get("mode")
            else "LOW_CONFIDENCE"
        )
        return {
            "receipt_id": receipt_id,
            "tx_id": None,
            "match_stage": "PENDING_MANUAL_LINK",
            "requires_manual_link": True,
            "ocr_mode": ocr_mode,
            "detected_mime_type": detected_mime,
            "card_last4": resolved_card_last4,
            "archived_file_name": pending_archived_name,
            "file_hash_sha256": file_hash,
            "amount_mismatch": False,
            "ocr_biz_reg_no": clean_biz_no,
            "is_valid_biz_checksum": (
                validate_biz_reg_no_checksum(clean_biz_no) if clean_biz_no else False
            ),
            "account_code": None,
            "account_name": None,
            "vat_deduction_type": None,
            "receipt_file_url": f"/api/v1/receipts/{receipt_id}/file",
            "user_guidance": (
                "영수증 사진이 안전하게 보관되었습니다. 자동 OCR 금액을 확인할 수 없으므로 "
                "가맹점·결제금액을 직접 입력하거나 기존 카드 전표를 선택해 연결해 주세요 "
                "(0원 가짜 전표 생성 자동 차단됨)."
            ),
        }

    amount_mismatch = False
    primary_item_name = (
        manual_memo.strip()
        if manual_memo and manual_memo.strip()
        else summarize_line_items(ocr_res.line_items)
    )

    if explicit_tx_id is not None:
        cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (explicit_tx_id,))
        tx_row = cursor.fetchone()
        if tx_row is None:
            raise ValueError(f"Transaction tx_id={explicit_tx_id} not found.")
        matched_tx_id = explicit_tx_id
        match_stage = "EXPLICIT_TX_ID"
        if effective_total_amount > 0 and tx_row["total_amount"] != effective_total_amount:
            amount_mismatch = True
        auto_memo = generate_default_memo(
            str(tx_row["account_code"]),
            str(tx_row["raw_merchant_name"]),
            False,
        )
        existing_memo = (tx_row["counterparty_info"] or "").strip()
        resolved_memo = (
            manual_memo.strip()
            if manual_memo and manual_memo.strip()
            else (
                primary_item_name
                if primary_item_name and (not existing_memo or existing_memo == (auto_memo or ""))
                else (tx_row["counterparty_info"] or primary_item_name)
            )
        )
        cursor.execute(
            """
            UPDATE card_transactions
            SET biz_reg_no = COALESCE(?, biz_reg_no),
                approval_no = COALESCE(?, approval_no),
                counterparty_info = ?,
                reconcile_status = CASE
                    WHEN reconcile_status = 'SMS_ONLY' THEN 'OCR_MATCHED'
                    ELSE reconcile_status
                END,
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ?
            """,
            (clean_biz_no, clean_approval_no, resolved_memo, matched_tx_id),
        )
    else:
        rec_item = ReconcileItem(
            card_last4=resolved_card_last4,
            approval_no=clean_approval_no,
            transacted_at=effective_transacted_at,
            merchant_name=effective_merchant,
            biz_reg_no=clean_biz_no,
            total_amount=effective_total_amount,
            tax_type_code=nts_status.tax_type_code if nts_status else "GENERAL",
            biz_status=nts_status.biz_status if nts_status else "ACTIVE",
            reconcile_source="OCR_MATCHED",
        )
        rec_outcome = reconcile_single_item(cursor, rec_item)
        matched_tx_id = rec_outcome["tx_id"]
        match_stage = rec_outcome["match_stage"]
        if primary_item_name:
            cursor.execute(
                "SELECT account_code, raw_merchant_name, counterparty_info "
                "FROM card_transactions WHERE tx_id = ?",
                (matched_tx_id,),
            )
            matched_row = cursor.fetchone()
            existing_memo = (matched_row["counterparty_info"] or "").strip() if matched_row else ""
            auto_memo = (
                generate_default_memo(
                    str(matched_row["account_code"]),
                    str(matched_row["raw_merchant_name"]),
                    False,
                )
                if matched_row
                else None
            )
            if (
                (manual_memo and manual_memo.strip())
                or not existing_memo
                or existing_memo == (auto_memo or "")
            ):
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET counterparty_info = ?
                    WHERE tx_id = ?
                    """,
                    (primary_item_name, matched_tx_id),
                )

    # Apply explicit manual account classification when requested by mobile user
    if manual_account_code and manual_account_code.strip():
        update_transaction_classification(
            cursor,
            tx_id=matched_tx_id,
            account_code=manual_account_code.strip(),
            counterparty_info=manual_memo.strip() if manual_memo and manual_memo.strip() else None,
            apply_to_same_merchant=False,
        )
    # Otherwise apply item-based account inference when confirmed receipt line items are extracted
    elif primary_item_name:
        cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (matched_tx_id,))
        curr_tx = cursor.fetchone()
        if curr_tx and (
            curr_tx["account_code"] in ("999", "830")
            or curr_tx["vat_deduction_type"] in ("PENDING", "PENDING_CHECK")
        ):
            inferred = _detect_memo_account_override(primary_item_name)
            if inferred:
                acc_code, acc_name, force_non_ded, reason = inferred
                # Below 300,000 KRW without explicit '비품', classify IT/office gear as 830 소모품비
                if (
                    curr_tx["account_code"] in ("999", "830")
                    and acc_code == "212"
                    and int(curr_tx["total_amount"]) < 300_000
                    and "비품" not in primary_item_name
                ):
                    acc_code, acc_name, force_non_ded, reason = ("830", "소모품비", False, None)

                new_ded = "NON_DEDUCTIBLE" if force_non_ded else "DEDUCTIBLE"
                is_veh = 1 if acc_code == "822" else 0
                inf_supply, inf_vat = calculate_supply_and_vat(
                    int(curr_tx["total_amount"]), new_ded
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
                        vat_amount = ?
                    WHERE tx_id = ?
                    """,
                    (
                        acc_code,
                        acc_name,
                        new_ded,
                        reason,
                        is_veh,
                        inf_supply,
                        inf_vat,
                        matched_tx_id,
                    ),
                )
            elif curr_tx["account_code"] == "999":
                new_ded = (
                    curr_tx["vat_deduction_type"]
                    if curr_tx["vat_deduction_type"] in ("EXEMPT", "NON_DEDUCTIBLE")
                    and curr_tx["non_deduct_reason"] == "SIMPLIFIED_TAX"
                    else "DEDUCTIBLE"
                )
                inf_supply, inf_vat = calculate_supply_and_vat(
                    int(curr_tx["total_amount"]), new_ded
                )
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET account_code = '830',
                        account_name = '소모품비',
                        vat_deduction_type = ?,
                        supply_value = ?,
                        vat_amount = ?
                    WHERE tx_id = ?
                    """,
                    (new_ded, inf_supply, inf_vat, matched_tx_id),
                )
            elif curr_tx["vat_deduction_type"] in ("PENDING", "PENDING_CHECK"):
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET vat_deduction_type = 'DEDUCTIBLE'
                    WHERE tx_id = ?
                    """,
                    (matched_tx_id,),
                )

    if nts_status:
        apply_merchant_tax_status_to_ledger(cursor, nts_status)

    # Respect explicit supply_value and vat_amount from receipt (e.g. mixed tax/exempt or duty-free book)
    if (
        ocr_res.supply_value is not None
        and ocr_res.vat_amount is not None
        and ocr_res.total_amount > 0
        and not amount_mismatch
        and (ocr_res.supply_value + ocr_res.vat_amount == ocr_res.total_amount)
    ):
        cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (matched_tx_id,))
        tx_check = cursor.fetchone()
        if tx_check:
            if ocr_res.vat_amount == 0:
                new_vat_type = (
                    "EXEMPT"
                    if tx_check["vat_deduction_type"] in ("DEDUCTIBLE", "PENDING_CHECK")
                    else tx_check["vat_deduction_type"]
                )
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET supply_value = ?,
                        vat_amount = 0,
                        vat_deduction_type = ?
                    WHERE tx_id = ?
                    """,
                    (ocr_res.supply_value, new_vat_type, matched_tx_id),
                )
            elif tx_check["vat_deduction_type"] in ("DEDUCTIBLE", "PENDING_CHECK"):
                cursor.execute(
                    """
                    UPDATE card_transactions
                    SET supply_value = ?,
                        vat_amount = ?
                    WHERE tx_id = ?
                    """,
                    (ocr_res.supply_value, ocr_res.vat_amount, matched_tx_id),
                )

    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (matched_tx_id,))
    final_tx = cursor.fetchone()

    item_summary = final_tx["counterparty_info"] or primary_item_name
    archived_file_name = build_archived_filename(
        transacted_at=final_tx["transacted_at"],
        merchant_name=final_tx["raw_merchant_name"],
        account_name=final_tx["account_name"],
        total_amount=final_tx["total_amount"],
        item_summary=item_summary,
        original_file_name=original_file_name,
    )

    orig_path, _ = save_receipt_files(
        file_bytes,
        original_file_name=original_file_name,
        archived_file_name=archived_file_name,
        archive_dir=archive_dir,
        card_last4=final_tx["card_last4"],
        storage=storage,
    )

    line_items_str = json.dumps(
        [li.model_dump() for li in ocr_res.line_items], ensure_ascii=False
    )
    raw_ocr_str = json.dumps(ocr_res.raw_response, ensure_ascii=False)

    cursor.execute(
        """
        INSERT INTO receipt_ocr_metadata (
            tx_id, source_channel, original_file_path, archived_file_name,
            file_hash_sha256, ocr_biz_reg_no, ocr_total_amount,
            line_items_json, raw_ocr_response, ocr_confidence
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            matched_tx_id,
            source_channel,
            orig_path,
            archived_file_name,
            file_hash,
            clean_biz_no,
            effective_total_amount,
            line_items_str,
            raw_ocr_str,
            ocr_res.confidence,
        ),
    )
    receipt_id = cursor.lastrowid

    return {
        "receipt_id": receipt_id,
        "tx_id": matched_tx_id,
        "match_stage": match_stage,
        "requires_manual_link": False,
        "detected_mime_type": detected_mime,
        "card_last4": final_tx["card_last4"],
        "archived_file_name": archived_file_name,
        "file_hash_sha256": file_hash,
        "amount_mismatch": amount_mismatch,
        "ocr_biz_reg_no": clean_biz_no,
        "is_valid_biz_checksum": validate_biz_reg_no_checksum(clean_biz_no) if clean_biz_no else False,
        "account_code": final_tx["account_code"],
        "account_name": final_tx["account_name"],
        "vat_deduction_type": final_tx["vat_deduction_type"],
        "receipt_file_url": f"/api/v1/transactions/{matched_tx_id}/receipt-file",
    }


async def link_pending_receipt_to_ledger(
    cursor: sqlite3.Cursor,
    receipt_id: int,
    explicit_tx_id: Optional[int] = None,
    merchant_name: Optional[str] = None,
    total_amount: Optional[int] = None,
    transacted_at: Optional[str] = None,
    card_last4: Optional[str] = None,
    biz_reg_no: Optional[str] = None,
    approval_no: Optional[str] = None,
    account_code: Optional[str] = None,
    counterparty_info: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    nts_transport: Optional[httpx.AsyncBaseTransport] = None,
    storage: Optional[StorageBackend] = None,
) -> Dict[str, Any]:
    """Link a saved unlinked receipt (receipt_id) to an existing tx_id or manual transaction."""
    cursor.execute("SELECT * FROM receipt_ocr_metadata WHERE receipt_id = ?", (receipt_id,))
    rec_row = cursor.fetchone()
    if rec_row is None:
        raise LookupError(f"Receipt receipt_id={receipt_id} not found.")

    clean_biz_no, clean_approval_no = sanitize_ocr_identifiers(
        biz_reg_no or rec_row["ocr_biz_reg_no"],
        approval_no,
    )
    resolved_card = sanitize_ocr_card_last4(card_last4) or "0000"
    clean_memo = (counterparty_info or "").strip() or None

    if explicit_tx_id is not None:
        cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (explicit_tx_id,))
        tx_row = cursor.fetchone()
        if tx_row is None:
            raise LookupError(f"Transaction tx_id={explicit_tx_id} not found.")
        matched_tx_id = int(explicit_tx_id)
        match_stage = "MANUAL_LINK_EXISTING_TX"
        cursor.execute(
            """
            UPDATE card_transactions
            SET biz_reg_no = COALESCE(?, biz_reg_no),
                approval_no = COALESCE(?, approval_no),
                counterparty_info = COALESCE(?, counterparty_info),
                reconcile_status = CASE
                    WHEN reconcile_status = 'SMS_ONLY' THEN 'OCR_MATCHED'
                    ELSE reconcile_status
                END,
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ?
            """,
            (clean_biz_no, clean_approval_no, clean_memo, matched_tx_id),
        )
    else:
        clean_merchant = (merchant_name or "").strip()
        amt = int(total_amount or 0)
        if not clean_merchant:
            raise ValueError("가맹점명을 입력하거나 연결할 기존 카드 전표를 선택해 주세요.")
        if amt <= 0:
            raise ValueError("결제 금액은 1원 이상의 양수로 입력해 주세요 (0원 전표 생성 불가).")

        nts_status = None
        if clean_biz_no:
            nts_status = await get_or_verify_merchant(
                cursor,
                biz_reg_no=clean_biz_no,
                merchant_name=clean_merchant,
                transport=nts_transport,
            )

        tx_dt = (transacted_at or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if len(tx_dt) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", tx_dt):
            tx_dt = f"{tx_dt} 12:00:00"
        elif "T" in tx_dt:
            tx_dt = tx_dt.replace("T", " ")
            if len(tx_dt) == 16:
                tx_dt = f"{tx_dt}:00"

        rec_item = ReconcileItem(
            card_last4=resolved_card,
            approval_no=clean_approval_no,
            transacted_at=tx_dt,
            merchant_name=clean_merchant,
            biz_reg_no=clean_biz_no,
            total_amount=amt,
            tax_type_code=nts_status.tax_type_code if nts_status else "GENERAL",
            biz_status=nts_status.biz_status if nts_status else "ACTIVE",
            reconcile_source="OCR_MATCHED",
        )
        rec_outcome = reconcile_single_item(cursor, rec_item)
        matched_tx_id = int(rec_outcome["tx_id"])
        match_stage = f"MANUAL_{rec_outcome['match_stage']}"
        if clean_memo:
            cursor.execute(
                "UPDATE card_transactions SET counterparty_info = ? WHERE tx_id = ?",
                (clean_memo, matched_tx_id),
            )
        if nts_status:
            apply_merchant_tax_status_to_ledger(cursor, nts_status)

    if account_code and account_code.strip():
        update_transaction_classification(
            cursor,
            tx_id=matched_tx_id,
            account_code=account_code.strip(),
            counterparty_info=clean_memo,
            apply_to_same_merchant=False,
        )

    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (matched_tx_id,))
    final_tx = cursor.fetchone()
    orig_path_str = str(rec_row["original_file_path"] or "receipt.jpg")
    new_archived_name = build_archived_filename(
        transacted_at=final_tx["transacted_at"],
        merchant_name=final_tx["raw_merchant_name"],
        account_name=final_tx["account_name"],
        total_amount=final_tx["total_amount"],
        item_summary=final_tx["counterparty_info"],
        original_file_name=orig_path_str,
    )

    raw_bytes = resolve_archived_receipt_bytes(
        rec_row["original_file_path"],
        rec_row["archived_file_name"],
    )
    if raw_bytes is not None:
        save_receipt_files(
            raw_bytes,
            original_file_name=Path(orig_path_str).name or "receipt.jpg",
            archived_file_name=new_archived_name,
            archive_dir=archive_dir,
            card_last4=final_tx["card_last4"],
            storage=storage,
        )

    cursor.execute(
        """
        UPDATE receipt_ocr_metadata
        SET tx_id = ?,
            archived_file_name = ?,
            ocr_biz_reg_no = COALESCE(?, ocr_biz_reg_no),
            ocr_total_amount = CASE
                WHEN COALESCE(ocr_total_amount, 0) <= 0 THEN ?
                ELSE ocr_total_amount
            END
        WHERE receipt_id = ?
        """,
        (
            matched_tx_id,
            new_archived_name,
            clean_biz_no,
            int(final_tx["total_amount"]),
            receipt_id,
        ),
    )

    return {
        "status": "linked",
        "receipt_id": receipt_id,
        "tx_id": matched_tx_id,
        "match_stage": match_stage,
        "archived_file_name": new_archived_name,
        "card_last4": final_tx["card_last4"],
        "account_code": final_tx["account_code"],
        "account_name": final_tx["account_name"],
        "vat_deduction_type": final_tx["vat_deduction_type"],
        "total_amount": int(final_tx["total_amount"]),
        "raw_merchant_name": final_tx["raw_merchant_name"],
        "receipt_file_url": f"/api/v1/transactions/{matched_tx_id}/receipt-file",
    }
