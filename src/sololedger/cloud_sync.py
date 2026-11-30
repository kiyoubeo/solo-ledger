"""Phase 9 Serverless SQLite Snapshot Sync, PC-Cloud Bidirectional Sync & Scheduler Jobs."""

import base64
import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from sololedger import __version__
from sololedger.config import (
    COMPANY_IDS,
    company_scope,
    get_company_profile,
    normalize_company_id,
    settings,
)
from sololedger.db import get_connection, init_db
from sololedger.email_watcher import load_email_watcher_config, sync_imap_order_emails
from sololedger.storage_backend import StorageBackend, get_storage_backend

SQLITE_MAGIC_HEADER = b"SQLite format 3\x00"
LATEST_DB_OBJECT_KEY = "backups/sololedger_prod_latest.db"
RUNTIME_CONFIG_FILES = ("corp_card_policy.json", "email_watcher_config.json")


def export_consistent_sqlite_bytes(db_path: Optional[str] = None) -> bytes:
    """Create a consistent single-file SQLite hot backup in memory/temp and return raw bytes."""
    target_db = Path(db_path or settings.db_path)
    init_db(str(target_db))

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_file:
        tmp_snapshot_path = Path(tmp_file.name)

    try:
        src_conn = get_connection(str(target_db))
        dst_conn = sqlite3.connect(str(tmp_snapshot_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        return tmp_snapshot_path.read_bytes()
    finally:
        if tmp_snapshot_path.exists():
            tmp_snapshot_path.unlink()


def read_local_runtime_configs_dict(archive_dir: Optional[Path] = None) -> Dict[str, str]:
    """Read local runtime JSON config files as a filename -> raw JSON text dictionary."""
    base_dir = Path(archive_dir) if archive_dir is not None else settings.archive_dir
    configs: Dict[str, str] = {}
    for fname in RUNTIME_CONFIG_FILES:
        cfg_file = base_dir / fname
        if cfg_file.is_file():
            try:
                raw_text = cfg_file.read_text(encoding="utf-8")
                json.loads(raw_text)
                configs[fname] = raw_text
            except Exception:
                continue
    return configs


def get_local_ledger_fingerprint(
    db_path: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    company_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute version, transaction counts, totals, timestamps, and SHA-256 of active ledger."""
    active_cid = normalize_company_id(company_id) if company_id is not None else settings.active_company_id
    with company_scope(active_cid):
        profile = get_company_profile(active_cid)
        target_db = Path(db_path or settings.db_path)
        snapshot_bytes = export_consistent_sqlite_bytes(str(target_db))
        sha256_hex = hashlib.sha256(snapshot_bytes).hexdigest()

        conn = get_connection(str(target_db))
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT
                    COUNT(*) AS tx_count,
                    COALESCE(SUM(CASE WHEN reconcile_status != 'CANCELED' THEN 1 ELSE 0 END), 0)
                        AS non_canceled_tx_count,
                    COALESCE(SUM(CASE WHEN reconcile_status != 'CANCELED'
                        AND COALESCE(account_code, '') != '900' THEN 1 ELSE 0 END), 0)
                        AS active_tx_count,
                    COALESCE(SUM(CASE WHEN reconcile_status != 'CANCELED'
                        AND COALESCE(account_code, '') = '900' THEN 1 ELSE 0 END), 0)
                        AS excluded_tx_count,
                    COALESCE(SUM(CASE WHEN reconcile_status != 'CANCELED'
                        AND COALESCE(account_code, '') != '900' THEN total_amount ELSE 0 END), 0)
                        AS active_total_amount,
                    MIN(transacted_at) AS min_transacted_at,
                    MAX(transacted_at) AS max_transacted_at,
                    MAX(updated_at) AS max_updated_at
                FROM card_transactions
                """
            )
            row = dict(cur.fetchone())
            cur.execute("SELECT COUNT(*) FROM tax_classification_rules WHERE is_active = 1")
            active_rules = int(cur.fetchone()[0])
        finally:
            conn.close()

        base_dir = Path(archive_dir) if archive_dir is not None else settings.archive_dir
        return {
            "version": __version__,
            "company_id": active_cid,
            "company_name": profile["company_name"],
            "entity_label": profile["entity_label"],
            "cloud_mode": settings.cloud_mode,
            "runtime_role": settings.runtime_role,
            "pc_to_cloud_allowed": settings.allow_pc_to_cloud_push,
            "storage_backend": settings.storage_backend_type,
            "db_path": str(target_db),
            "tx_count": int(row["tx_count"] or 0),
            "non_canceled_tx_count": int(row["non_canceled_tx_count"] or 0),
            "active_tx_count": int(row["active_tx_count"] or 0),
            "excluded_tx_count": int(row["excluded_tx_count"] or 0),
            "active_total_amount": int(row["active_total_amount"] or 0),
            "active_tax_rules": active_rules,
            "min_transacted_at": row["min_transacted_at"],
            "max_transacted_at": row["max_transacted_at"],
            "max_updated_at": row["max_updated_at"],
            "size_bytes": len(snapshot_bytes),
            "sha256": sha256_hex,
            "present_configs": sorted(read_local_runtime_configs_dict(base_dir).keys()),
        }


def sync_runtime_configs_to_storage(
    archive_dir: Optional[Path] = None,
    storage: Optional[StorageBackend] = None,
) -> List[str]:
    """Upload runtime JSON configuration files (card policy, email watcher) to StorageBackend."""
    base_dir = Path(archive_dir) if archive_dir is not None else settings.archive_dir
    store = storage or get_storage_backend()
    synced: List[str] = []
    for fname in RUNTIME_CONFIG_FILES:
        local_cfg = base_dir / fname
        if local_cfg.is_file():
            store.put_bytes(
                f"configs/{fname}",
                local_cfg.read_bytes(),
                content_type="application/json",
            )
            synced.append(fname)
    return synced


def restore_runtime_configs_from_storage(
    archive_dir: Optional[Path] = None,
    storage: Optional[StorageBackend] = None,
    overwrite: bool = False,
) -> List[str]:
    """Restore runtime JSON configuration files from StorageBackend on ephemeral cold start."""
    base_dir = Path(archive_dir) if archive_dir is not None else settings.archive_dir
    store = storage or get_storage_backend()
    restored: List[str] = []
    for fname in RUNTIME_CONFIG_FILES:
        target_cfg = base_dir / fname
        if not overwrite and target_cfg.is_file() and target_cfg.stat().st_size > 0:
            continue
        remote_key = f"configs/{fname}"
        if store.exists(remote_key):
            raw = store.get_bytes(remote_key)
            target_cfg.parent.mkdir(parents=True, exist_ok=True)
            target_cfg.write_bytes(raw)
            restored.append(fname)
    return restored


def backup_sqlite_snapshot_to_storage(
    db_path: Optional[str] = None,
    storage: Optional[StorageBackend] = None,
    include_dated: bool = True,
    sync_configs: bool = True,
    archive_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create a consistent hot SQLite backup and upload it to StorageBackend."""
    target_db = Path(db_path or settings.db_path)
    store = storage or get_storage_backend()
    snapshot_bytes = export_consistent_sqlite_bytes(str(target_db))

    sha256_hex = hashlib.sha256(snapshot_bytes).hexdigest()
    latest_uri = store.put_bytes(
        LATEST_DB_OBJECT_KEY,
        snapshot_bytes,
        content_type="application/x-sqlite3",
    )
    dated_uri: Optional[str] = None
    if include_dated:
        date_tag = datetime.now().strftime("%Y%m%d")
        dated_uri = store.put_bytes(
            f"backups/sololedger_prod_{date_tag}.db",
            snapshot_bytes,
            content_type="application/x-sqlite3",
        )

    synced_configs: List[str] = []
    if sync_configs:
        synced_configs = sync_runtime_configs_to_storage(
            archive_dir=archive_dir,
            storage=store,
        )

    return {
        "status": "backed_up",
        "backend": store.backend_name,
        "latest_uri": latest_uri,
        "dated_uri": dated_uri,
        "size_bytes": len(snapshot_bytes),
        "sha256": sha256_hex,
        "synced_configs": synced_configs,
    }


def restore_sqlite_snapshot_from_storage(
    db_path: Optional[str] = None,
    storage: Optional[StorageBackend] = None,
    overwrite: bool = False,
    restore_configs: bool = True,
    archive_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Restore SQLite database snapshot from StorageBackend into target_db when needed."""
    store = storage or get_storage_backend()
    restored_configs: List[str] = []
    if restore_configs:
        try:
            restored_configs = restore_runtime_configs_from_storage(
                archive_dir=archive_dir,
                storage=store,
                overwrite=overwrite,
            )
        except Exception:
            restored_configs = []

    target_db = Path(db_path or settings.db_path)
    if not overwrite and target_db.exists() and target_db.stat().st_size > 0:
        return {
            "status": "skipped_existing",
            "db_path": str(target_db),
            "bytes_restored": 0,
            "restored_configs": restored_configs,
        }

    if not store.exists(LATEST_DB_OBJECT_KEY):
        return {
            "status": "no_remote_snapshot",
            "db_path": str(target_db),
            "bytes_restored": 0,
            "restored_configs": restored_configs,
        }

    data = store.get_bytes(LATEST_DB_OBJECT_KEY)
    if len(data) < 100 or data[:16] != SQLITE_MAGIC_HEADER:
        raise ValueError("Invalid or corrupted SQLite snapshot header.")

    target_db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=target_db.parent,
        prefix=".restore_",
        suffix=".db",
        delete=False,
    ) as tmp_file:
        tmp_restore_path = Path(tmp_file.name)
        tmp_file.write(data)

    try:
        os.replace(tmp_restore_path, target_db)
    except Exception:
        if tmp_restore_path.exists():
            tmp_restore_path.unlink()
        raise

    init_db(str(target_db))
    return {
        "status": "restored",
        "db_path": str(target_db),
        "bytes_restored": len(data),
        "restored_configs": restored_configs,
    }


def resolve_archived_receipt_bytes(
    original_file_path: Optional[str],
    archived_file_name: Optional[str],
    archive_dir: Optional[Path] = None,
    storage: Optional[StorageBackend] = None,
) -> Optional[bytes]:
    """Load archived receipt bytes from local disk or fall back to remote StorageBackend."""
    base_dir = Path(archive_dir) if archive_dir is not None else settings.archive_dir
    clean_arch = str(archived_file_name or "").strip()
    clean_orig = str(original_file_path or "").strip()

    local_candidates: List[Path] = []
    if clean_orig:
        local_candidates.append(Path(clean_orig))
    if clean_arch:
        local_candidates.append(base_dir / "normalized" / clean_arch)

    for candidate in local_candidates:
        if candidate.exists() and candidate.is_file():
            return candidate.read_bytes()

    if storage is not None or settings.storage_backend_type == "gcs":
        store = storage or get_storage_backend()
        remote_keys: List[str] = []
        if clean_arch:
            remote_keys.append(f"normalized/{clean_arch}")
        if clean_orig:
            orig_name = Path(clean_orig).name
            if orig_name:
                remote_keys.append(f"original/{orig_name}")

        for rkey in remote_keys:
            try:
                if store.exists(rkey):
                    raw = store.get_bytes(rkey)
                    if clean_arch:
                        cache_target = base_dir / "normalized" / clean_arch
                        cache_target.parent.mkdir(parents=True, exist_ok=True)
                        cache_target.write_bytes(raw)
                    return raw
            except Exception:
                continue

    return None


def run_cloud_email_sync_job(
    cursor: sqlite3.Cursor,
    lookback_days: int = 14,
    max_messages: int = 200,
    backup_after_sync: bool = True,
    db_path: Optional[str] = None,
    storage: Optional[StorageBackend] = None,
) -> Dict[str, Any]:
    """Execute one-shot IMAP order email sync (replacing while-True loop on Cloud Run)."""
    cfg = load_email_watcher_config()
    accounts = cfg.get("accounts") or []
    if accounts:
        sync_result = sync_imap_order_emails(
            cursor,
            max_messages=max_messages,
            lookback_days=lookback_days,
        )
        cursor.connection.commit()
    else:
        sync_result = {
            "status": "no_accounts_configured",
            "matched_count": 0,
            "created_count": 0,
        }

    result: Dict[str, Any] = {
        "status": "completed",
        "cloud_mode": settings.cloud_mode,
        "email_sync": sync_result,
    }
    if backup_after_sync and (
        storage is not None or settings.storage_backend_type == "gcs"
    ):
        result["snapshot_backup"] = backup_sqlite_snapshot_to_storage(
            db_path=db_path,
            storage=storage,
        )

    return result


def build_nas_pull_sync_command(
    gcs_bucket: str,
    gcs_prefix: str = "sololedger",
    local_nas_dir: Optional[str] = None,
) -> Dict[str, str]:
    """Build non-destructive Pull backup commands from Cloud Storage to local PC / NAS."""
    clean_bucket = (gcs_bucket or "").strip().removeprefix("gs://").strip("/")
    clean_prefix = (gcs_prefix or "").replace("\\", "/").strip().strip("/")
    dest = str(local_nas_dir or settings.nas_backup_dir)

    gs_uri = f"gs://{clean_bucket}/{clean_prefix}" if clean_prefix else f"gs://{clean_bucket}"
    rclone_src = f"gcs:{clean_bucket}/{clean_prefix}" if clean_prefix else f"gcs:{clean_bucket}"

    return {
        "source_uri": gs_uri,
        "destination_dir": dest,
        "gcloud_rsync": f'gcloud storage rsync "{gs_uri}" "{dest}" --recursive',
        "rclone_copy": f'rclone copy "{rclone_src}" "{dest}" --update',
    }


def apply_sqlite_snapshot_bytes(
    snapshot_bytes: bytes,
    expected_sha256: Optional[str] = None,
    configs: Optional[Dict[str, str]] = None,
    db_path: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    storage: Optional[StorageBackend] = None,
    persist_to_storage: bool = True,
    create_safety_backup: bool = True,
) -> Dict[str, Any]:
    """Validate and atomically apply a SQLite snapshot (plus runtime configs) to target_db."""
    if not snapshot_bytes or len(snapshot_bytes) < 100 or snapshot_bytes[:16] != SQLITE_MAGIC_HEADER:
        raise ValueError("Invalid or corrupted SQLite snapshot header.")

    actual_sha256 = hashlib.sha256(snapshot_bytes).hexdigest()
    if expected_sha256 and expected_sha256.strip().lower() != actual_sha256.lower():
        raise ValueError(
            f"SQLite snapshot SHA-256 mismatch (expected={expected_sha256}, actual={actual_sha256})."
        )

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_file:
        tmp_src_path = Path(tmp_file.name)
        tmp_file.write(snapshot_bytes)

    try:
        chk_conn = sqlite3.connect(str(tmp_src_path))
        try:
            chk_cur = chk_conn.cursor()
            integrity = str(chk_cur.execute("PRAGMA integrity_check").fetchone()[0]).strip().lower()
            if integrity != "ok":
                raise ValueError(f"SQLite snapshot failed integrity_check: {integrity}")
            tables = {
                r[0]
                for r in chk_cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "card_transactions" not in tables:
                raise ValueError("SQLite snapshot is missing required table 'card_transactions'.")
        finally:
            chk_conn.close()

        target_db = Path(db_path or settings.db_path)
        base_dir = Path(archive_dir) if archive_dir is not None else settings.archive_dir
        target_db.parent.mkdir(parents=True, exist_ok=True)

        safety_backup_path: Optional[str] = None
        if create_safety_backup and target_db.exists() and target_db.stat().st_size > 0:
            backups_dir = base_dir / "backups"
            backups_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            bkp_file = backups_dir / f"pre_sync_{stamp}.db"
            old_conn = sqlite3.connect(str(target_db), timeout=15.0)
            bkp_conn = sqlite3.connect(str(bkp_file))
            try:
                old_conn.backup(bkp_conn)
            finally:
                bkp_conn.close()
                old_conn.close()
            safety_backup_path = str(bkp_file)

        src_conn = sqlite3.connect(str(tmp_src_path))
        dst_conn = sqlite3.connect(str(target_db), timeout=15.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
    finally:
        if tmp_src_path.exists():
            tmp_src_path.unlink()

    init_db(str(target_db))

    applied_configs: List[str] = []
    if configs:
        base_dir.mkdir(parents=True, exist_ok=True)
        for fname in RUNTIME_CONFIG_FILES:
            raw_json = configs.get(fname)
            if raw_json and isinstance(raw_json, str):
                json.loads(raw_json)
                (base_dir / fname).write_text(raw_json, encoding="utf-8")
                applied_configs.append(fname)

    storage_backup: Optional[Dict[str, Any]] = None
    if persist_to_storage and (storage is not None or settings.storage_backend_type == "gcs"):
        storage_backup = backup_sqlite_snapshot_to_storage(
            db_path=str(target_db),
            storage=storage,
            include_dated=True,
            sync_configs=True,
            archive_dir=base_dir,
        )

    fp = get_local_ledger_fingerprint(db_path=str(target_db), archive_dir=base_dir)
    return {
        "status": "applied",
        "safety_backup_path": safety_backup_path,
        "applied_configs": applied_configs,
        "storage_backup": storage_backup,
        "fingerprint": fp,
    }


def validate_cloud_base_url(raw_url: Optional[str] = None) -> str:
    """Resolve and validate Cloud Run base URL with SSRF protection in production."""
    configured = settings.cloud_url
    candidate = (raw_url or configured or "").strip().rstrip("/")
    if not candidate:
        raise ValueError("SOLOLEDGER_CLOUD_URL이 설정되지 않았습니다.")

    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"유효하지 않은 클라우드 URL 형식입니다: {candidate}")

    if settings.is_production and configured and raw_url:
        cfg_parsed = urlparse(configured)
        if parsed.scheme != cfg_parsed.scheme or parsed.netloc.lower() != cfg_parsed.netloc.lower():
            raise ValueError(
                "프로덕션 환경에서는 설정된 SOLOLEDGER_CLOUD_URL 이외의 호스트를 지정할 수 없습니다."
            )
    return candidate


def get_cloud_sync_status(
    cloud_url: Optional[str] = None,
    api_key: Optional[str] = None,
    db_path: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    company_id: Optional[str] = None,
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, Any]:
    """Compare local PC debug ledger & app version against live Cloud Run main instance."""
    active_cid = normalize_company_id(company_id) if company_id is not None else settings.active_company_id
    profile = get_company_profile(active_cid)
    local_fp = get_local_ledger_fingerprint(
        db_path=db_path,
        archive_dir=archive_dir,
        company_id=active_cid,
    )
    policy_meta = {
        "company_id": active_cid,
        "company_name": profile["company_name"],
        "entity_label": profile["entity_label"],
        "runtime_role": settings.runtime_role,
        "sync_policy": "ONE_WAY_CLOUD_TO_PC",
        "pc_to_cloud_allowed": False,
        "allow_pc_to_cloud_push": False,
        "cloud_to_pc_allowed": not settings.cloud_mode,
    }
    if settings.cloud_mode and not cloud_url:
        return {
            "mode": "cloud_instance",
            **policy_meta,
            "configured": True,
            "reachable": True,
            "in_sync": True,
            "version_match": True,
            "tx_count_match": True,
            "amount_match": True,
            "sha256_match": True,
            "diff_reasons": [],
            "local": local_fp,
            "cloud": local_fp,
            "cloud_url": settings.cloud_url or None,
        }

    target_url = (cloud_url or settings.cloud_url or "").strip().rstrip("/")
    if not target_url:
        return {
            "mode": "pc_local",
            **policy_meta,
            "configured": False,
            "reachable": False,
            "in_sync": False,
            "version_match": False,
            "tx_count_match": False,
            "amount_match": False,
            "sha256_match": False,
            "diff_reasons": ["클라우드 URL(SOLOLEDGER_CLOUD_URL) 미설정"],
            "local": local_fp,
            "cloud": None,
            "cloud_url": None,
        }

    validated_url = validate_cloud_base_url(target_url)
    auth_key = api_key if api_key is not None else settings.api_key
    headers: Dict[str, str] = {"X-SoloLedger-Company": active_cid}
    if auth_key:
        headers["X-API-Key"] = auth_key

    remote_fp: Optional[Dict[str, Any]] = None
    legacy_fallback = False
    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            resp = client.get(
                f"{validated_url}/api/v1/cloud/sync/fingerprint",
                params={"company": active_cid},
                headers=headers,
            )
            if resp.status_code == 200:
                remote_fp = resp.json()
            elif resp.status_code == 404:
                legacy_fallback = True
                h_resp = client.get(f"{validated_url}/health", headers=headers)
                h_resp.raise_for_status()
                h_data = h_resp.json()
                s_resp = client.get(
                    f"{validated_url}/api/v1/dashboard/summary",
                    params={"company": active_cid},
                    headers=headers,
                )
                s_resp.raise_for_status()
                s_data = s_resp.json()
                periods = s_data.get("monthly_periods") or []
                non_canceled_cnt = sum(int(p.get("tx_count") or 0) for p in periods)
                remote_fp = {
                    "version": str(h_data.get("version") or "unknown"),
                    "company_id": active_cid,
                    "company_name": profile["company_name"],
                    "cloud_mode": True,
                    "runtime_role": "cloud_main",
                    "storage_backend": "gcs",
                    "tx_count": non_canceled_cnt,
                    "non_canceled_tx_count": non_canceled_cnt,
                    "active_tx_count": None,
                    "excluded_tx_count": None,
                    "active_total_amount": None,
                    "active_tax_rules": h_data.get("active_tax_rules"),
                    "max_transacted_at": None,
                    "max_updated_at": None,
                    "sha256": None,
                    "legacy_api": True,
                }
            else:
                resp.raise_for_status()
    except Exception as exc:
        return {
            "mode": "pc_local",
            **policy_meta,
            "configured": True,
            "reachable": False,
            "in_sync": False,
            "version_match": False,
            "tx_count_match": False,
            "amount_match": False,
            "sha256_match": False,
            "diff_reasons": [f"클라우드 연결 실패: {exc}"],
            "local": local_fp,
            "cloud": None,
            "cloud_url": validated_url,
        }

    assert remote_fp is not None
    version_match = str(local_fp.get("version")) == str(remote_fp.get("version"))
    if legacy_fallback:
        tx_count_match = int(local_fp["non_canceled_tx_count"]) == int(
            remote_fp.get("non_canceled_tx_count") or 0
        )
        amount_match = False
        sha256_match = False
    else:
        tx_count_match = int(local_fp["tx_count"]) == int(remote_fp.get("tx_count") or 0)
        amount_match = int(local_fp["active_total_amount"]) == int(
            remote_fp.get("active_total_amount") or 0
        )
        sha256_match = bool(local_fp.get("sha256")) and (
            local_fp.get("sha256") == remote_fp.get("sha256")
        )

    diff_reasons: List[str] = []
    if not version_match:
        diff_reasons.append(
            f"프로그램 버전 불일치 (PC 디버깅 v{local_fp['version']} vs "
            f"클라우드 본프로그램 v{remote_fp.get('version')})"
        )
    if not tx_count_match:
        c_cnt = remote_fp.get("tx_count")
        diff_reasons.append(
            f"[{profile['company_name']}] 원장 전표 건수 차이 "
            f"(PC {local_fp['tx_count']:,}건 vs 클라우드 {int(c_cnt or 0):,}건)"
        )
    elif not legacy_fallback and not amount_match:
        diff_reasons.append(
            f"[{profile['company_name']}] 경비 합계 차이 (PC {local_fp['active_total_amount']:,}원 vs "
            f"클라우드 {int(remote_fp.get('active_total_amount') or 0):,}원)"
        )
    elif (
        not legacy_fallback
        and not sha256_match
        and local_fp.get("max_updated_at") != remote_fp.get("max_updated_at")
    ):
        diff_reasons.append(f"[{profile['company_name']}] 전표 분류·적요 수정 시각 차이 감지")

    in_sync = bool(
        version_match
        and tx_count_match
        and (not legacy_fallback)
        and amount_match
        and (
            sha256_match
            or local_fp.get("max_updated_at") == remote_fp.get("max_updated_at")
        )
    )
    return {
        "mode": "pc_local",
        **policy_meta,
        "configured": True,
        "reachable": True,
        "in_sync": in_sync,
        "version_match": version_match,
        "tx_count_match": tx_count_match,
        "amount_match": amount_match,
        "sha256_match": sha256_match,
        "legacy_cloud_api": legacy_fallback,
        "diff_reasons": diff_reasons,
        "local": local_fp,
        "cloud": remote_fp,
        "cloud_url": validated_url,
    }


def push_local_snapshot_to_cloud(
    cloud_url: Optional[str] = None,
    api_key: Optional[str] = None,
    sync_configs: bool = True,
    db_path: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, Any]:
    """Blocked by policy: Cloud is the main production hub and never accepts PC data sync."""
    raise PermissionError(
        "클라우드 본프로그램 보호 정책에 의해 PC 데이터를 클라우드로 동기화(덮어쓰기)할 수 없습니다. "
        "PC 디버깅 버전에서는 클라우드 데이터를 가져오는(Cloud → PC) 단방향 동기화만 허용됩니다."
    )


def _pull_single_company_from_cloud(
    validated_url: str,
    auth_key: str,
    company_id: str,
    sync_configs: bool = True,
    db_path: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, Any]:
    """Pull a single company's SQLite snapshot from Cloud Run and apply locally after safety backup."""
    cid = normalize_company_id(company_id)
    profile = get_company_profile(cid)
    headers: Dict[str, str] = {"X-SoloLedger-Company": cid}
    if auth_key:
        headers["X-API-Key"] = auth_key

    with httpx.Client(timeout=45.0, transport=transport) as client:
        resp = client.get(
            f"{validated_url}/api/v1/cloud/sync/export-snapshot",
            params={"company": cid, "include_configs": str(bool(sync_configs)).lower()},
            headers=headers,
        )
        if resp.status_code == 404:
            raise RuntimeError(
                "클라우드 서버가 구버전(v1.5.0 이하)이어서 스냅샷 내보내기 API가 없습니다. "
                "먼저 scripts/deploy_cloudrun.ps1로 클라우드 버전을 최신화해 주세요."
            )
        resp.raise_for_status()
        data = resp.json()

    raw_b64 = str(data.get("sqlite_base64") or "")
    snapshot_bytes = base64.b64decode(raw_b64)
    expected_sha = data.get("sha256")
    remote_configs = (data.get("configs") or {}) if sync_configs else None

    with company_scope(cid):
        applied = apply_sqlite_snapshot_bytes(
            snapshot_bytes=snapshot_bytes,
            expected_sha256=expected_sha,
            configs=remote_configs,
            db_path=db_path,
            archive_dir=archive_dir,
            persist_to_storage=False,
            create_safety_backup=True,
        )
    return {
        "company_id": cid,
        "company_name": profile["company_name"],
        "cloud_version": data.get("version"),
        "bytes_received": len(snapshot_bytes),
        "local_result": applied,
    }


def pull_cloud_snapshot_to_local(
    cloud_url: Optional[str] = None,
    api_key: Optional[str] = None,
    sync_configs: bool = True,
    company_scope_mode: str = "current",
    db_path: Optional[str] = None,
    archive_dir: Optional[Path] = None,
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, Any]:
    """Pull consistent SQLite snapshot(s) from live Cloud Run service into local PC debug storage."""
    if settings.cloud_mode and db_path is None:
        raise PermissionError(
            "클라우드 본프로그램에서는 원장 덮어쓰기 동기화(Pull)를 실행할 수 없습니다. "
            "PC 디버깅 버전에서만 클라우드 데이터를 가져올 수 있습니다."
        )

    scope_clean = (company_scope_mode or "current").strip().lower()
    if scope_clean not in ("current", "all", "corporate", "personal", "디자인도하다", "이스케이프디"):
        raise ValueError(
            f"지원하지 않는 동기화 범위입니다: '{company_scope_mode}' "
            "(허용값: current, all, corporate, personal)"
        )

    validated_url = validate_cloud_base_url(cloud_url)
    auth_key = api_key if api_key is not None else settings.api_key
    active_cid = settings.active_company_id

    if scope_clean == "all":
        target_cids = list(COMPANY_IDS)
    elif scope_clean == "current":
        target_cids = [active_cid]
    else:
        target_cids = [normalize_company_id(scope_clean)]

    per_company_results: List[Dict[str, Any]] = []
    total_bytes = 0
    for cid in target_cids:
        item_res = _pull_single_company_from_cloud(
            validated_url=validated_url,
            auth_key=auth_key,
            company_id=cid,
            sync_configs=sync_configs,
            db_path=db_path if len(target_cids) == 1 else None,
            archive_dir=archive_dir if len(target_cids) == 1 else None,
            transport=transport,
        )
        total_bytes += int(item_res["bytes_received"])
        per_company_results.append(item_res)

    primary = next(
        (r for r in per_company_results if r["company_id"] == active_cid),
        per_company_results[0],
    )
    return {
        "status": "pulled_from_cloud",
        "sync_policy": "ONE_WAY_CLOUD_TO_PC",
        "company_scope": "all" if scope_clean == "all" else primary["company_id"],
        "cloud_url": validated_url,
        "cloud_version": primary.get("cloud_version"),
        "bytes_received": total_bytes,
        "local_result": primary["local_result"],
        "synced_companies": per_company_results,
    }


def restore_all_companies_from_storage() -> Dict[str, Any]:
    """Restore both corporate ('디자인도하다') and personal ('이스케이프디') snapshots on Cloud cold start."""
    outcomes: Dict[str, Any] = {}
    for cid in COMPANY_IDS:
        with company_scope(cid):
            try:
                outcomes[cid] = restore_sqlite_snapshot_from_storage()
            except Exception as exc:
                outcomes[cid] = {"status": "error", "error": str(exc)}
    return outcomes


def backup_all_companies_to_storage(include_dated: bool = True) -> Dict[str, Any]:
    """Back up both corporate ('디자인도하다') and personal ('이스케이프디') snapshots to StorageBackend."""
    outcomes: Dict[str, Any] = {}
    for cid in COMPANY_IDS:
        with company_scope(cid):
            outcomes[cid] = backup_sqlite_snapshot_to_storage(include_dated=include_dated)
    return outcomes
