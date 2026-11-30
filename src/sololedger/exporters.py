"""Tax Accountant Submission Package (CSV + Evidence ZIP Archive) Exporter & History Manager."""

import csv
import io
import re
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from sololedger.config import settings
from sololedger.sms_parser import format_card_label, sanitize_card_folder_name
from sololedger.storage_backend import StorageBackend, get_storage_backend

CSV_HEADERS = [
    "전표번호",
    "거래일시",
    "카드뒷자리",
    "승인번호",
    "가맹점명",
    "사업자등록번호",
    "과세유형",
    "공급가액",
    "부가세",
    "합계금액",
    "계정과목코드",
    "계정과목명",
    "공제구분",
    "불공제사유",
    "업무용승용차여부",
    "적요_참석자_품목",
    "대사상태",
    "증빙파일명",
]

VALID_EXPORT_FILE_TYPES = ("zip", "csv", "excluded_csv")

_LEGACY_EXPORT_YM_RE = re.compile(
    r"^SoloLedger_(?:세무증빙|기장원장)_(\d{6})\.(?:zip|csv)$"
)


def _ensure_export_history_table(cursor: sqlite3.Cursor) -> None:
    """Ensure tax_export_history table exists on legacy or pre-migration SQLite connections."""
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tax_export_history (
            export_id INTEGER PRIMARY KEY AUTOINCREMENT,
            year_month CHAR(6) NOT NULL,
            company_id VARCHAR(20) NOT NULL DEFAULT 'corporate',
            company_name VARCHAR(100) NOT NULL DEFAULT '디자인도하다',
            exported_count INTEGER NOT NULL DEFAULT 0,
            excluded_count INTEGER NOT NULL DEFAULT 0,
            bundled_receipts_count INTEGER NOT NULL DEFAULT 0,
            total_supply_value INTEGER NOT NULL DEFAULT 0,
            total_vat_amount INTEGER NOT NULL DEFAULT 0,
            total_amount INTEGER NOT NULL DEFAULT 0,
            deductible_vat_amount INTEGER NOT NULL DEFAULT 0,
            excluded_amount INTEGER NOT NULL DEFAULT 0,
            csv_filename VARCHAR(255) NOT NULL,
            zip_filename VARCHAR(255) NOT NULL,
            excluded_csv_filename VARCHAR(255),
            history_csv_key VARCHAR(255) NOT NULL,
            history_zip_key VARCHAR(255) NOT NULL,
            history_excluded_csv_key VARCHAR(255),
            zip_size_bytes INTEGER NOT NULL DEFAULT 0,
            csv_size_bytes INTEGER NOT NULL DEFAULT 0,
            excluded_csv_size_bytes INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _resolve_active_storage(
    base_archive: Path,
    storage: Optional[StorageBackend] = None,
) -> Optional[StorageBackend]:
    if storage is not None:
        return storage
    if settings.storage_backend_type == "gcs" and settings.gcs_bucket:
        return get_storage_backend(archive_dir=base_archive)
    return None


def _read_storage_or_local_bytes(
    relative_key: str,
    base_archive: Path,
    active_storage: Optional[StorageBackend],
) -> Optional[bytes]:
    clean_rel = relative_key.replace("\\", "/").strip("/")
    local_file = base_archive / clean_rel
    if local_file.is_file():
        return local_file.read_bytes()
    if active_storage is not None:
        try:
            if active_storage.exists(clean_rel):
                raw = active_storage.get_bytes(clean_rel)
                local_file.parent.mkdir(parents=True, exist_ok=True)
                local_file.write_bytes(raw)
                return raw
        except Exception:
            return None
    return None


def _build_export_download_urls(
    year_month: str,
    company_id: str,
    export_id: Optional[int] = None,
    has_excluded_csv: bool = False,
) -> Dict[str, Optional[str]]:
    q_comp = f"company={company_id}"
    if export_id is not None:
        base_hist = f"/api/v1/exports/tax-pack/history/{export_id}/download"
        return {
            "zip": f"{base_hist}?file_type=zip&{q_comp}",
            "csv": f"{base_hist}?file_type=csv&{q_comp}",
            "excluded_csv": (
                f"{base_hist}?file_type=excluded_csv&{q_comp}" if has_excluded_csv else None
            ),
            "latest_zip": f"/api/v1/exports/tax-pack/{year_month}/download?auto_generate=false&{q_comp}",
            "latest_csv": f"/api/v1/exports/tax-pack/{year_month}/csv?auto_generate=false&{q_comp}",
            "latest_excluded_csv": (
                f"/api/v1/exports/tax-pack/{year_month}/excluded-csv?{q_comp}"
                if has_excluded_csv
                else None
            ),
        }
    return {
        "zip": f"/api/v1/exports/tax-pack/{year_month}/download?auto_generate=false&{q_comp}",
        "csv": f"/api/v1/exports/tax-pack/{year_month}/csv?auto_generate=false&{q_comp}",
        "excluded_csv": (
            f"/api/v1/exports/tax-pack/{year_month}/excluded-csv?{q_comp}"
            if has_excluded_csv
            else None
        ),
        "latest_zip": f"/api/v1/exports/tax-pack/{year_month}/download?auto_generate=false&{q_comp}",
        "latest_csv": f"/api/v1/exports/tax-pack/{year_month}/csv?auto_generate=false&{q_comp}",
        "latest_excluded_csv": (
            f"/api/v1/exports/tax-pack/{year_month}/excluded-csv?{q_comp}"
            if has_excluded_csv
            else None
        ),
    }


def generate_tax_accountant_pack(
    cursor: sqlite3.Cursor,
    year_month: str,
    force_reexport: bool = False,
    archive_dir: Optional[Path] = None,
    storage: Optional[StorageBackend] = None,
) -> Dict[str, Any]:
    """Generate a monthly CSV ledger + normalized receipt ZIP bundle for the tax accountant.

    Saves both canonical latest files (`exports/`) and immutable timestamped snapshots
    (`exports/history/` + `tax_export_history` table) so current and all previous exports
    can be downloaded separately (ZIP, CSV, excluded CSV) at any time.
    """
    if len(year_month) != 6 or not year_month.isdigit():
        raise ValueError(f"Invalid year_month format (expected YYYYMM): {year_month}")

    _ensure_export_history_table(cursor)
    company_profile = settings.active_company_profile
    company_id = str(company_profile["company_id"])
    company_name = str(company_profile["company_name"])

    ym_prefix = f"{year_month[:4]}-{year_month[4:6]}-%"
    base_archive = archive_dir or settings.archive_dir
    export_dir = base_archive / "exports"
    history_dir = export_dir / "history"
    export_dir.mkdir(parents=True, exist_ok=True)
    history_dir.mkdir(parents=True, exist_ok=True)

    query = """
        SELECT t.*,
               m.tax_type_code AS merchant_tax_type,
               (
                   SELECT r.archived_file_name
                   FROM receipt_ocr_metadata r
                   WHERE r.tx_id = t.tx_id
                   ORDER BY r.receipt_id DESC
                   LIMIT 1
               ) AS archived_file_name
        FROM card_transactions t
        LEFT JOIN merchants m ON t.biz_reg_no = m.biz_reg_no
        WHERE t.transacted_at LIKE ?
          AND t.reconcile_status != 'CANCELED'
    """
    if not force_reexport:
        query += " AND (t.exported_year_month IS NULL OR t.exported_year_month = '')"
    query += " ORDER BY t.transacted_at ASC, t.tx_id ASC"

    cursor.execute(query, (ym_prefix,))
    rows = cursor.fetchall()

    csv_buffer = io.StringIO()
    writer = csv.writer(csv_buffer)
    writer.writerow(CSV_HEADERS)

    excl_buffer = io.StringIO()
    excl_writer = csv.writer(excl_buffer)
    excl_writer.writerow(CSV_HEADERS)

    exported_tx_ids: List[int] = []
    excluded_tx_ids: List[int] = []
    attached_receipt_files: List[Tuple[str, str]] = []
    card_rows_map: Dict[str, List[List[Any]]] = {}
    card_stats_map: Dict[str, Dict[str, Any]] = {}
    total_supply = 0
    total_vat = 0
    total_amount = 0
    deductible_vat = 0
    excluded_amount = 0

    for row in rows:
        tx_id = int(row["tx_id"])
        supply_val = int(row["supply_value"])
        vat_val = int(row["vat_amount"])
        amt_val = int(row["total_amount"])
        c_last4 = str(row["card_last4"] or "0000")
        acc_code = str(row["account_code"] or "999")
        is_excluded_personal = (
            acc_code == "900" or str(row["non_deduct_reason"] or "") == "PERSONAL_USE"
        )
        arch_name = row["archived_file_name"] or ""

        csv_row = [
            tx_id,
            row["transacted_at"],
            c_last4,
            row["approval_no"] or "",
            row["raw_merchant_name"],
            row["biz_reg_no"] or "",
            row["merchant_tax_type"] or "UNKNOWN",
            supply_val,
            vat_val,
            amt_val,
            acc_code,
            row["account_name"],
            row["vat_deduction_type"],
            row["non_deduct_reason"] or "",
            "Y" if row["is_vehicle_expense"] else "N",
            row["counterparty_info"] or "",
            row["reconcile_status"],
            arch_name,
        ]

        if is_excluded_personal:
            excluded_tx_ids.append(tx_id)
            excluded_amount += amt_val
            excl_writer.writerow(csv_row)
            continue

        exported_tx_ids.append(tx_id)
        total_supply += supply_val
        total_vat += vat_val
        total_amount += amt_val
        if row["vat_deduction_type"] == "DEDUCTIBLE":
            deductible_vat += vat_val

        if arch_name:
            attached_receipt_files.append((c_last4, arch_name))

        writer.writerow(csv_row)
        card_rows_map.setdefault(c_last4, []).append(csv_row)

        st = card_stats_map.setdefault(
            c_last4,
            {
                "card_last4": c_last4,
                "card_label": format_card_label(c_last4),
                "tx_count": 0,
                "total_amount": 0,
                "receipt_count": 0,
            },
        )
        st["tx_count"] += 1
        st["total_amount"] += amt_val
        if arch_name:
            st["receipt_count"] += 1

    csv_filename = f"SoloLedger_기장원장_{year_month}.csv"
    csv_path = export_dir / csv_filename
    csv_bytes = csv_buffer.getvalue().encode("utf-8-sig")
    csv_path.write_bytes(csv_bytes)

    excl_csv_filename = f"SoloLedger_경비제외_가지급금정산_{year_month}.csv"
    excl_csv_path = export_dir / excl_csv_filename
    excl_csv_bytes: Optional[bytes] = None
    if excluded_tx_ids:
        excl_csv_bytes = excl_buffer.getvalue().encode("utf-8-sig")
        excl_csv_path.write_bytes(excl_csv_bytes)

    zip_filename = f"SoloLedger_세무증빙_{year_month}.zip"
    zip_path = export_dir / zip_filename
    norm_dir = base_archive / "normalized"

    active_storage = _resolve_active_storage(base_archive, storage=storage)

    bundled_receipts_count = 0
    seen_flat_receipts = set()
    seen_card_receipts = set()
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(csv_filename, csv_bytes)
        if excl_csv_bytes is not None:
            zf.writestr(excl_csv_filename, excl_csv_bytes)
        for c_last4, c_rows in card_rows_map.items():
            c_buf = io.StringIO()
            c_writer = csv.writer(c_buf)
            c_writer.writerow(CSV_HEADERS)
            c_writer.writerows(c_rows)
            c_folder = sanitize_card_folder_name(c_last4)
            zf.writestr(
                f"cards/SoloLedger_카드별원장_{year_month}_{c_folder}.csv",
                c_buf.getvalue().encode("utf-8-sig"),
            )

        for c_last4, arch_name in attached_receipt_files:
            candidate = norm_dir / arch_name
            if not candidate.exists() and active_storage is not None:
                rel_key = f"normalized/{arch_name}"
                if active_storage.exists(rel_key):
                    candidate.parent.mkdir(parents=True, exist_ok=True)
                    candidate.write_bytes(active_storage.get_bytes(rel_key))
            if candidate.exists():
                if arch_name not in seen_flat_receipts:
                    zf.write(candidate, arcname=f"receipts/{arch_name}")
                    seen_flat_receipts.add(arch_name)
                    bundled_receipts_count += 1
                c_folder = sanitize_card_folder_name(c_last4)
                card_arcname = f"receipts_by_card/{c_folder}/{arch_name}"
                if card_arcname not in seen_card_receipts:
                    zf.write(candidate, arcname=card_arcname)
                    seen_card_receipts.add(card_arcname)

    zip_bytes = zip_path.read_bytes()

    # Persist immutable timestamped history snapshots for re-downloading previous runs
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    hist_csv_key = f"exports/history/{year_month}_{stamp}_{csv_filename}"
    hist_zip_key = f"exports/history/{year_month}_{stamp}_{zip_filename}"
    hist_excl_key = (
        f"exports/history/{year_month}_{stamp}_{excl_csv_filename}"
        if excl_csv_bytes is not None
        else None
    )
    (base_archive / hist_csv_key).write_bytes(csv_bytes)
    (base_archive / hist_zip_key).write_bytes(zip_bytes)
    if excl_csv_bytes is not None and hist_excl_key is not None:
        (base_archive / hist_excl_key).write_bytes(excl_csv_bytes)

    remote_csv_uri: Optional[str] = None
    remote_zip_uri: Optional[str] = None
    if active_storage is not None and (
        storage is not None or active_storage.backend_name == "gcs"
    ):
        remote_csv_uri = active_storage.put_bytes(
            f"exports/{csv_filename}",
            csv_bytes,
            content_type="text/csv; charset=utf-8",
        )
        remote_zip_uri = active_storage.put_bytes(
            f"exports/{zip_filename}",
            zip_bytes,
            content_type="application/zip",
        )
        if excl_csv_bytes is not None:
            active_storage.put_bytes(
                f"exports/{excl_csv_filename}",
                excl_csv_bytes,
                content_type="text/csv; charset=utf-8",
            )
        active_storage.put_bytes(
            hist_csv_key,
            csv_bytes,
            content_type="text/csv; charset=utf-8",
        )
        active_storage.put_bytes(
            hist_zip_key,
            zip_bytes,
            content_type="application/zip",
        )
        if excl_csv_bytes is not None and hist_excl_key is not None:
            active_storage.put_bytes(
                hist_excl_key,
                excl_csv_bytes,
                content_type="text/csv; charset=utf-8",
            )

    created_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute(
        """
        INSERT INTO tax_export_history (
            year_month, company_id, company_name,
            exported_count, excluded_count, bundled_receipts_count,
            total_supply_value, total_vat_amount, total_amount,
            deductible_vat_amount, excluded_amount,
            csv_filename, zip_filename, excluded_csv_filename,
            history_csv_key, history_zip_key, history_excluded_csv_key,
            zip_size_bytes, csv_size_bytes, excluded_csv_size_bytes,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            year_month,
            company_id,
            company_name,
            len(exported_tx_ids),
            len(excluded_tx_ids),
            bundled_receipts_count,
            total_supply,
            total_vat,
            total_amount,
            deductible_vat,
            excluded_amount,
            csv_filename,
            zip_filename,
            excl_csv_filename if excl_csv_bytes is not None else None,
            hist_csv_key,
            hist_zip_key,
            hist_excl_key,
            len(zip_bytes),
            len(csv_bytes),
            len(excl_csv_bytes) if excl_csv_bytes is not None else 0,
            created_ts,
        ),
    )
    export_id = int(cursor.lastrowid)

    all_marked_ids = [*exported_tx_ids, *excluded_tx_ids]
    if all_marked_ids:
        placeholders = ",".join("?" for _ in all_marked_ids)
        cursor.execute(
            f"""
            UPDATE card_transactions
            SET exported_year_month = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id IN ({placeholders})
            """,
            [year_month, *all_marked_ids],
        )

    download_urls = _build_export_download_urls(
        year_month=year_month,
        company_id=company_id,
        export_id=export_id,
        has_excluded_csv=(excl_csv_bytes is not None),
    )

    result: Dict[str, Any] = {
        "status": "exported",
        "export_id": export_id,
        "company_id": company_id,
        "company_name": company_name,
        "created_at": created_ts,
        "year_month": year_month,
        "exported_count": len(exported_tx_ids),
        "excluded_count": len(excluded_tx_ids),
        "excluded_amount": excluded_amount,
        "excluded_csv_file_path": str(excl_csv_path) if excl_csv_bytes is not None else None,
        "bundled_receipts_count": bundled_receipts_count,
        "total_supply_value": total_supply,
        "total_vat_amount": total_vat,
        "total_amount": total_amount,
        "deductible_vat_amount": deductible_vat,
        "csv_file_path": str(csv_path),
        "zip_file_path": str(zip_path),
        "zip_size_bytes": len(zip_bytes),
        "csv_size_bytes": len(csv_bytes),
        "excluded_csv_size_bytes": len(excl_csv_bytes) if excl_csv_bytes is not None else 0,
        "download_urls": download_urls,
        "card_breakdown": list(card_stats_map.values()),
    }
    if remote_csv_uri:
        result["remote_csv_uri"] = remote_csv_uri
    if remote_zip_uri:
        result["remote_zip_uri"] = remote_zip_uri
    return result


def list_tax_pack_export_history(
    cursor: sqlite3.Cursor,
    year_month: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    storage: Optional[StorageBackend] = None,
) -> Dict[str, Any]:
    """List generated tax accountant export packages (both DB history runs & legacy archive files)."""
    _ensure_export_history_table(cursor)
    profile = settings.active_company_profile
    company_id = str(profile["company_id"])
    company_name = str(profile["company_name"])
    base_archive = archive_dir or settings.archive_dir
    export_dir = base_archive / "exports"
    active_storage = _resolve_active_storage(base_archive, storage=storage)

    clean_ym = (year_month or "").strip()
    if clean_ym and clean_ym.upper() != "ALL":
        if not re.fullmatch(r"\d{6}", clean_ym):
            raise ValueError(f"Invalid year_month format (expected YYYYMM): {clean_ym}")
        cursor.execute(
            "SELECT * FROM tax_export_history WHERE year_month = ? ORDER BY export_id DESC",
            (clean_ym,),
        )
    else:
        clean_ym = ""
        cursor.execute("SELECT * FROM tax_export_history ORDER BY export_id DESC")

    db_rows = [dict(r) for r in cursor.fetchall()]
    covered_yms: Set[str] = set()
    items: List[Dict[str, Any]] = []

    for r in db_rows:
        eid = int(r["export_id"])
        ym = str(r["year_month"])
        covered_yms.add(ym)
        has_excl = bool(r.get("excluded_csv_filename")) and int(r.get("excluded_count") or 0) > 0
        urls = _build_export_download_urls(
            year_month=ym,
            company_id=company_id,
            export_id=eid,
            has_excluded_csv=has_excl,
        )
        items.append(
            {
                "export_id": eid,
                "is_legacy": False,
                "year_month": ym,
                "company_id": r.get("company_id") or company_id,
                "company_name": r.get("company_name") or company_name,
                "exported_count": int(r.get("exported_count") or 0),
                "excluded_count": int(r.get("excluded_count") or 0),
                "bundled_receipts_count": int(r.get("bundled_receipts_count") or 0),
                "total_supply_value": int(r.get("total_supply_value") or 0),
                "total_vat_amount": int(r.get("total_vat_amount") or 0),
                "total_amount": int(r.get("total_amount") or 0),
                "deductible_vat_amount": int(r.get("deductible_vat_amount") or 0),
                "excluded_amount": int(r.get("excluded_amount") or 0),
                "csv_filename": r["csv_filename"],
                "zip_filename": r["zip_filename"],
                "excluded_csv_filename": r.get("excluded_csv_filename"),
                "zip_size_bytes": int(r.get("zip_size_bytes") or 0),
                "csv_size_bytes": int(r.get("csv_size_bytes") or 0),
                "excluded_csv_size_bytes": int(r.get("excluded_csv_size_bytes") or 0),
                "created_at": str(r.get("created_at") or ""),
                "download_urls": urls,
            }
        )

    # Retroactively discover pre-existing canonical exports on local disk or GCS
    discovered_yms: Set[str] = set()
    if export_dir.exists():
        for f in export_dir.iterdir():
            if f.is_file():
                m = _LEGACY_EXPORT_YM_RE.match(f.name)
                if m:
                    discovered_yms.add(m.group(1))
    if active_storage is not None:
        try:
            for key in active_storage.list_keys("exports"):
                parts = key.split("/")
                if len(parts) == 2 and parts[0] == "exports":
                    m = _LEGACY_EXPORT_YM_RE.match(parts[1])
                    if m:
                        discovered_yms.add(m.group(1))
        except Exception:
            pass

    for ym in sorted(discovered_yms - covered_yms, reverse=True):
        if clean_ym and ym != clean_ym:
            continue
        zip_fn = f"SoloLedger_세무증빙_{ym}.zip"
        csv_fn = f"SoloLedger_기장원장_{ym}.csv"
        excl_fn = f"SoloLedger_경비제외_가지급금정산_{ym}.csv"
        local_zip = export_dir / zip_fn
        local_csv = export_dir / csv_fn
        local_excl = export_dir / excl_fn
        has_excl = local_excl.is_file() or (
            active_storage is not None and active_storage.exists(f"exports/{excl_fn}")
        )
        zip_sz = local_zip.stat().st_size if local_zip.is_file() else 0
        csv_sz = local_csv.stat().st_size if local_csv.is_file() else 0
        mtime_str = (
            datetime.fromtimestamp(local_zip.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            if local_zip.is_file()
            else f"{ym[:4]}-{ym[4:6]}-01 00:00:00"
        )
        urls = _build_export_download_urls(
            year_month=ym,
            company_id=company_id,
            export_id=None,
            has_excluded_csv=has_excl,
        )
        ym_prefix = f"{ym[:4]}-{ym[4:6]}"
        cursor.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN COALESCE(account_code, '') != '900' THEN 1 ELSE 0 END), 0) AS exp_cnt,
                COALESCE(SUM(CASE WHEN COALESCE(account_code, '') = '900' THEN 1 ELSE 0 END), 0) AS exc_cnt,
                COALESCE(SUM(CASE WHEN COALESCE(account_code, '') != '900' THEN supply_value ELSE 0 END), 0) AS sup_sum,
                COALESCE(SUM(CASE WHEN COALESCE(account_code, '') != '900' THEN vat_amount ELSE 0 END), 0) AS vat_sum,
                COALESCE(SUM(CASE WHEN COALESCE(account_code, '') != '900' THEN total_amount ELSE 0 END), 0) AS tot_sum,
                COALESCE(
                    SUM(
                        CASE WHEN COALESCE(account_code, '') != '900'
                             AND vat_deduction_type = 'DEDUCTIBLE'
                        THEN vat_amount ELSE 0 END
                    ),
                    0
                ) AS ded_vat_sum,
                COALESCE(SUM(CASE WHEN COALESCE(account_code, '') = '900' THEN total_amount ELSE 0 END), 0) AS exc_sum
            FROM card_transactions
            WHERE reconcile_status != 'CANCELED'
              AND substr(transacted_at, 1, 7) = ?
            """,
            (ym_prefix,),
        )
        leg_stats = dict(cursor.fetchone() or {})
        items.append(
            {
                "export_id": None,
                "is_legacy": True,
                "year_month": ym,
                "company_id": company_id,
                "company_name": company_name,
                "exported_count": int(leg_stats.get("exp_cnt") or 0),
                "excluded_count": int(leg_stats.get("exc_cnt") or 0),
                "bundled_receipts_count": 0,
                "total_supply_value": int(leg_stats.get("sup_sum") or 0),
                "total_vat_amount": int(leg_stats.get("vat_sum") or 0),
                "total_amount": int(leg_stats.get("tot_sum") or 0),
                "deductible_vat_amount": int(leg_stats.get("ded_vat_sum") or 0),
                "excluded_amount": int(leg_stats.get("exc_sum") or 0),
                "csv_filename": csv_fn,
                "zip_filename": zip_fn,
                "excluded_csv_filename": excl_fn if has_excl else None,
                "zip_size_bytes": zip_sz,
                "csv_size_bytes": csv_sz,
                "excluded_csv_size_bytes": (
                    local_excl.stat().st_size if local_excl.is_file() else 0
                ),
                "created_at": mtime_str,
                "download_urls": urls,
            }
        )

    return {
        "company_id": company_id,
        "company_name": company_name,
        "count": len(items),
        "total_count": len(items),
        "items": items,
    }


def resolve_tax_export_file_bytes(
    cursor: sqlite3.Cursor,
    file_type: str,
    year_month: Optional[str] = None,
    export_id: Optional[int] = None,
    archive_dir: Optional[Path] = None,
    storage: Optional[StorageBackend] = None,
) -> Tuple[bytes, str, str, str]:
    """Resolve raw bytes, UTF-8 filename, ASCII fallback filename, and MIME type for download.

    Supports both historical run download (`export_id`) and latest period download (`year_month`)
    across all 3 file_types (`zip`, `csv`, `excluded_csv`), with transparent GCS cold-start recovery.
    """
    norm_type = (file_type or "zip").strip().lower()
    if norm_type not in VALID_EXPORT_FILE_TYPES:
        raise ValueError(
            f"Unsupported file_type '{file_type}' (expected one of {VALID_EXPORT_FILE_TYPES})."
        )

    _ensure_export_history_table(cursor)
    profile = settings.active_company_profile
    company_id = str(profile["company_id"])
    company_name = str(profile["company_name"])
    base_archive = archive_dir or settings.archive_dir
    active_storage = _resolve_active_storage(base_archive, storage=storage)

    media_type = "application/zip" if norm_type == "zip" else "text/csv; charset=utf-8"

    if export_id is not None:
        cursor.execute(
            "SELECT * FROM tax_export_history WHERE export_id = ?",
            (int(export_id),),
        )
        row = cursor.fetchone()
        if row is None:
            raise LookupError(f"Export history record #{export_id} not found.")
        rec = dict(row)
        ym = str(rec["year_month"])
        comp_nm = str(rec.get("company_name") or company_name)
        if norm_type == "zip":
            primary_key = str(rec["history_zip_key"])
            fallback_key = f"exports/{rec['zip_filename']}"
            utf8_name = f"SoloLedger_{comp_nm}_세무증빙_{ym}_{export_id}회차.zip"
            ascii_name = f"SoloLedger_{company_id}_tax_pack_{ym}_run{export_id}.zip"
        elif norm_type == "csv":
            primary_key = str(rec["history_csv_key"])
            fallback_key = f"exports/{rec['csv_filename']}"
            utf8_name = f"SoloLedger_{comp_nm}_기장원장_{ym}_{export_id}회차.csv"
            ascii_name = f"SoloLedger_{company_id}_ledger_{ym}_run{export_id}.csv"
        else:
            excl_fn = rec.get("excluded_csv_filename")
            hist_excl = rec.get("history_excluded_csv_key")
            if not excl_fn:
                raise LookupError(
                    f"Export history #{export_id} ({ym}) has no excluded personal/household rows."
                )
            primary_key = str(hist_excl or f"exports/{excl_fn}")
            fallback_key = f"exports/{excl_fn}"
            utf8_name = f"SoloLedger_{comp_nm}_경비제외_{ym}_{export_id}회차.csv"
            ascii_name = f"SoloLedger_{company_id}_excluded_{ym}_run{export_id}.csv"

        data = _read_storage_or_local_bytes(primary_key, base_archive, active_storage)
        if data is None:
            data = _read_storage_or_local_bytes(fallback_key, base_archive, active_storage)
        if data is None:
            raise LookupError(f"Archived export file not found on disk or storage: {primary_key}")
        return data, utf8_name, ascii_name, media_type

    if not year_month or not re.fullmatch(r"\d{6}", year_month):
        raise ValueError(f"Invalid year_month format (expected YYYYMM): {year_month}")

    if norm_type == "zip":
        canon_fn = f"SoloLedger_세무증빙_{year_month}.zip"
        utf8_name = (
            canon_fn
            if company_id == "corporate"
            else f"SoloLedger_{company_name}_세무증빙_{year_month}.zip"
        )
        ascii_name = f"SoloLedger_tax_pack_{year_month}.zip"
    elif norm_type == "csv":
        canon_fn = f"SoloLedger_기장원장_{year_month}.csv"
        utf8_name = (
            canon_fn
            if company_id == "corporate"
            else f"SoloLedger_{company_name}_기장원장_{year_month}.csv"
        )
        ascii_name = f"SoloLedger_ledger_{year_month}.csv"
    else:
        canon_fn = f"SoloLedger_경비제외_가지급금정산_{year_month}.csv"
        utf8_name = (
            canon_fn
            if company_id == "corporate"
            else f"SoloLedger_{company_name}_경비제외_{year_month}.csv"
        )
        ascii_name = f"SoloLedger_excluded_{year_month}.csv"

    data = _read_storage_or_local_bytes(f"exports/{canon_fn}", base_archive, active_storage)
    if data is None:
        raise LookupError(f"Tax pack {norm_type.upper()} not found for {year_month}.")
    return data, utf8_name, ascii_name, media_type
