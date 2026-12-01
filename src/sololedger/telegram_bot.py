"""Bidirectional Telegram Bot (@SoloLedgerBot) callback, reply memo, and photo handler."""

import re
import sqlite3
from typing import Any, Dict, Optional, Tuple

from sololedger.archiver import build_archived_filename

_MEMO_ACCOUNT_KEYWORDS = [
    (
        re.compile(r"(경비제외|사적사용|가사경비|가지급금|개인사용|불산입)"),
        ("900", "경비제외", True, "PERSONAL_USE"),
    ),
    (re.compile(r"(비품|모니터|노트북|키보드|책상|의자)"), ("212", "비품", False, None)),
    (re.compile(r"(주차|주유|세차|정비|하이패스|통행료)"), ("822", "차량유지비", True, "PASSENGER_CAR")),
    (
        re.compile(
            r"(택시|대중교통|후불교통|교통카드|시내버스|고속버스|시외버스|공항버스|"
            r"지하철|전철|철도|기차|승차권|항공권|KTX|SRT|대리운전)"
        ),
        ("812", "여비교통비", True, "PASSENGER_TRANSPORT"),
    ),
    (re.compile(r"(도서|책|인쇄|출판)"), ("826", "도서인쇄비", False, None)),
    (
        re.compile(r"(소프트웨어|구독|클라우드|서버|수수료|인증서|범용인증서|라이선스)"),
        ("831", "지급수수료", False, None),
    ),
    (re.compile(r"(미팅|접대|거래처|고객사|식사대접)"), ("813", "기업업무추진비", True, "ENTERTAINMENT")),
    (
        re.compile(
            r"(원재료|현장자재|부자재|자재\s*구입|목재|합판|석고보드|페인트|철물|건재|타일|벽지|장판|"
            r"인테리어필름|시트지|타카|시공자재|조명|장스탠드|펜던트등|다운라이트|"
            r"몰딩|걸레받이|도어스토퍼)"
        ),
        ("501", "원재료비", False, None),
    ),
    (
        re.compile(r"(외주|용역|중기|크레인|사다리차|스카이차|폐기물|시공비)"),
        ("511", "외주용역비", False, None),
    ),
    (
        re.compile(r"(소모품|사무용품|복사용지|탕비실|원두|케이블|마우스|멀티탭|스테이플러)"),
        ("830", "소모품비", False, None),
    ),
    (
        re.compile(r"(피자헛|도미노피자|굽네치킨|교촌치킨|도시락)"),
        ("811", "복리후생비", False, None),
    ),
    (
        re.compile(r"(처방조제|조제약|진료비|외래진료|입원비|치과치료|한의원진료)"),
        ("900", "경비제외", True, "PERSONAL_USE"),
    ),
]


def _extract_tx_id_from_text(text: str) -> Optional[int]:
    """Extract transaction ID like `#12` or `전표번호: #12` from message text."""
    if not text:
        return None
    m = re.search(r"#(\d+)", text)
    return int(m.group(1)) if m else None


def _detect_memo_account_override(
    memo_text: str,
) -> Optional[Tuple[str, str, bool, Optional[str]]]:
    """Infer accounting code override from user memo keywords if present."""
    for pattern, acc_tuple in _MEMO_ACCOUNT_KEYWORDS:
        if pattern.search(memo_text):
            return acc_tuple
    return None


def _refresh_receipt_archived_filename(cursor: sqlite3.Cursor, tx_id: int) -> Optional[str]:
    """Update archived_file_name in receipt_ocr_metadata when transaction account/memo changes."""
    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
    tx = cursor.fetchone()
    if not tx:
        return None

    cursor.execute(
        "SELECT receipt_id, original_file_path FROM receipt_ocr_metadata "
        "WHERE tx_id = ? ORDER BY receipt_id DESC LIMIT 1",
        (tx_id,),
    )
    rec = cursor.fetchone()
    if not rec:
        return None

    new_name = build_archived_filename(
        transacted_at=tx["transacted_at"],
        merchant_name=tx["raw_merchant_name"],
        account_name=tx["account_name"],
        total_amount=tx["total_amount"],
        item_summary=tx["counterparty_info"],
        original_file_name=rec["original_file_path"],
    )
    cursor.execute(
        "UPDATE receipt_ocr_metadata SET archived_file_name = ? WHERE receipt_id = ?",
        (new_name, rec["receipt_id"]),
    )
    return new_name


def handle_telegram_callback_query(
    cursor: sqlite3.Cursor, callback_query: Dict[str, Any]
) -> Dict[str, Any]:
    """Process inline keyboard button presses (`meal_solo:{tx_id}` or `meal_meeting:{tx_id}`)."""
    data = str(callback_query.get("data", "")).strip()
    m = re.fullmatch(r"(meal_solo|meal_meeting):(\d+)", data)
    if not m:
        return {"status": "ignored", "reason": f"Unsupported callback_data: {data}"}

    action, tx_id_str = m.groups()
    tx_id = int(tx_id_str)

    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
    row = cursor.fetchone()
    if row is None:
        return {"status": "error", "reason": f"Transaction #{tx_id} not found."}

    if action == "meal_solo":
        cursor.execute(
            """
            UPDATE card_transactions
            SET account_code = '811',
                account_name = '복리후생비',
                vat_deduction_type = CASE
                    WHEN non_deduct_reason = 'SIMPLIFIED_TAX' THEN vat_deduction_type
                    ELSE 'DEDUCTIBLE'
                END,
                non_deduct_reason = CASE
                    WHEN non_deduct_reason = 'ENTERTAINMENT' THEN NULL
                    ELSE non_deduct_reason
                END,
                counterparty_info = COALESCE(counterparty_info, '대표자 단독 식사'),
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ?
            """,
            (tx_id,),
        )
        _refresh_receipt_archived_filename(cursor, tx_id)
        return {
            "status": "updated",
            "tx_id": tx_id,
            "classification": "811_WELFARE",
            "account_code": "811",
            "account_name": "복리후생비",
            "vat_deduction_type": "DEDUCTIBLE",
            "reply_text": f"전표 #{tx_id} 건이 [811 복리후생비 (단독 식사)]로 확정되었습니다.",
        }

    # action == "meal_meeting" -> Corporate Business Promotion Expense (Entertainment, Non-deductible)
    cursor.execute(
        """
        UPDATE card_transactions
        SET account_code = '813',
            account_name = '기업업무추진비',
            vat_deduction_type = 'NON_DEDUCTIBLE',
            non_deduct_reason = 'ENTERTAINMENT',
            counterparty_info = CASE
                WHEN counterparty_info LIKE '임직원%'
                  OR counterparty_info LIKE '현장 시공%'
                  OR counterparty_info = '대표자 단독 식사' THEN NULL
                ELSE counterparty_info
            END,
            updated_at = CURRENT_TIMESTAMP
        WHERE tx_id = ?
        """,
        (tx_id,),
    )
    _refresh_receipt_archived_filename(cursor, tx_id)
    return {
        "status": "updated",
        "tx_id": tx_id,
        "classification": "813_ENTERTAINMENT",
        "account_code": "813",
        "account_name": "기업업무추진비",
        "vat_deduction_type": "NON_DEDUCTIBLE",
        "non_deduct_reason": "ENTERTAINMENT",
        "reply_text": (
            f"전표 #{tx_id} 건이 [813 기업업무추진비 (불공제-접대비)]로 변경되었습니다. "
            f"참석자 소속 및 성명을 답장으로 입력해 주십시오."
        ),
    }


def handle_telegram_text_reply(
    cursor: sqlite3.Cursor, message: Dict[str, Any]
) -> Dict[str, Any]:
    """Process user text reply containing item description or meeting attendees."""
    raw_text = str(message.get("text", "")).strip()
    if not raw_text:
        return {"status": "ignored", "reason": "Empty message text."}

    reply_to = message.get("reply_to_message") or {}
    reply_source_text = str(reply_to.get("text", ""))

    tx_id = _extract_tx_id_from_text(reply_source_text) or _extract_tx_id_from_text(raw_text)
    if tx_id is None:
        # Fallback to most recent transaction if no explicit #tx_id is found
        cursor.execute("SELECT tx_id FROM card_transactions ORDER BY tx_id DESC LIMIT 1")
        latest = cursor.fetchone()
        if latest is None:
            return {"status": "ignored", "reason": "No target transaction found for memo."}
        tx_id = int(latest[0])

    clean_memo = re.sub(r"^#\d+\s*", "", raw_text).strip()
    override = _detect_memo_account_override(clean_memo)

    if override:
        acc_code, acc_name, force_non_ded, reason = override
        is_veh = 1 if acc_code == "822" else 0
        if force_non_ded:
            cursor.execute(
                """
                UPDATE card_transactions
                SET counterparty_info = ?,
                    account_code = ?,
                    account_name = ?,
                    vat_deduction_type = 'NON_DEDUCTIBLE',
                    non_deduct_reason = ?,
                    is_vehicle_expense = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE tx_id = ?
                """,
                (clean_memo, acc_code, acc_name, reason, is_veh, tx_id),
            )
        else:
            cursor.execute(
                """
                UPDATE card_transactions
                SET counterparty_info = ?,
                    account_code = ?,
                    account_name = ?,
                    vat_deduction_type = CASE
                        WHEN vat_deduction_type IN ('PENDING', 'PENDING_CHECK') THEN 'DEDUCTIBLE'
                        ELSE vat_deduction_type
                    END,
                    is_vehicle_expense = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE tx_id = ?
                """,
                (clean_memo, acc_code, acc_name, is_veh, tx_id),
            )
    else:
        cursor.execute(
            """
            UPDATE card_transactions
            SET counterparty_info = ?,
                account_code = CASE WHEN account_code = '999' THEN '830' ELSE account_code END,
                account_name = CASE WHEN account_code = '999' THEN '소모품비' ELSE account_name END,
                vat_deduction_type = CASE
                    WHEN account_code = '999' AND vat_deduction_type IN ('PENDING', 'PENDING_CHECK')
                        THEN 'DEDUCTIBLE'
                    ELSE vat_deduction_type
                END,
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ?
            """,
            (clean_memo, tx_id),
        )

    new_archived_name = _refresh_receipt_archived_filename(cursor, tx_id)
    cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
    updated_row = cursor.fetchone()

    return {
        "status": "memo_recorded",
        "tx_id": tx_id,
        "counterparty_info": updated_row["counterparty_info"],
        "account_code": updated_row["account_code"],
        "account_name": updated_row["account_name"],
        "vat_deduction_type": updated_row["vat_deduction_type"],
        "archived_file_name": new_archived_name,
    }


def handle_telegram_update(
    cursor: sqlite3.Cursor, update_payload: Dict[str, Any]
) -> Dict[str, Any]:
    """Top-level dispatcher for Telegram Bot webhook updates."""
    if "callback_query" in update_payload and update_payload["callback_query"]:
        return handle_telegram_callback_query(cursor, update_payload["callback_query"])

    if "message" in update_payload and update_payload["message"]:
        msg = update_payload["message"]
        if "text" in msg and msg["text"]:
            return handle_telegram_text_reply(cursor, msg)

    return {"status": "ignored", "reason": "Unsupported Telegram update payload."}
