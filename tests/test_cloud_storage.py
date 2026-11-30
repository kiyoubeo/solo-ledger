"""Unit and integration tests for Phase 9 Storage Abstraction, Cloud Sync, and Scheduler Jobs."""

import shutil
import zipfile
from typing import Dict
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from sololedger.api import app
from sololedger.archiver import DuplicateReceiptError
from sololedger.cloud_sync import (
    LATEST_DB_OBJECT_KEY,
    apply_sqlite_snapshot_bytes,
    backup_sqlite_snapshot_to_storage,
    build_nas_pull_sync_command,
    get_cloud_sync_status,
    pull_cloud_snapshot_to_local,
    push_local_snapshot_to_cloud,
    resolve_archived_receipt_bytes,
    restore_sqlite_snapshot_from_storage,
)
from sololedger.db import get_connection, init_db
from sololedger.exporters import generate_tax_accountant_pack
from sololedger.models import OcrExtractionResult, OcrLineItem
from sololedger.ocr_engine import process_and_link_receipt
from sololedger.storage_backend import GcsStorageBackend, LocalStorageBackend


def _build_mock_gcs_transport(objects: Dict[str, bytes], expected_bucket: str = "test-bucket"):
    """Build an in-memory httpx.MockTransport emulating Metadata Server + GCS JSON API."""

    def _handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        raw_path_no_q = request.url.raw_path.decode("ascii").split("?", 1)[0]
        decoded_path = unquote(raw_path_no_q)
        query_params = parse_qs(request.url.query.decode("utf-8"))

        if host == "metadata.google.internal":
            if request.headers.get("metadata-flavor") != "Google":
                return httpx.Response(403, json={"error": "Missing Metadata-Flavor header"})
            return httpx.Response(200, json={"access_token": "mock-meta-token", "expires_in": 3600})

        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or not auth[7:].strip():
            return httpx.Response(401, json={"error": "Unauthorized"})

        upload_prefix = f"/upload/storage/v1/b/{expected_bucket}/o"
        api_prefix = f"/storage/v1/b/{expected_bucket}/o"

        if request.method == "POST" and decoded_path == upload_prefix:
            obj_name = query_params.get("name", [""])[0]
            if not obj_name:
                return httpx.Response(400, json={"error": "Missing object name"})
            objects[obj_name] = request.content
            return httpx.Response(200, json={"name": obj_name, "bucket": expected_bucket})

        if request.method == "GET" and decoded_path == api_prefix:
            prefix = query_params.get("prefix", [""])[0]
            matched = [
                {"name": k, "size": str(len(v))}
                for k, v in sorted(objects.items())
                if not prefix or k.startswith(prefix)
            ]
            return httpx.Response(200, json={"items": matched})

        if request.method == "GET" and decoded_path.startswith(api_prefix + "/"):
            obj_name = decoded_path[len(api_prefix) + 1 :]
            if obj_name not in objects:
                return httpx.Response(404, json={"error": "Not found"})
            if query_params.get("alt", [""])[0] == "media":
                return httpx.Response(200, content=objects[obj_name])
            return httpx.Response(
                200, json={"name": obj_name, "size": str(len(objects[obj_name]))}
            )

        return httpx.Response(404, json={"error": f"Unhandled mock route: {decoded_path}"})

    return httpx.MockTransport(_handler)


def test_local_and_mock_gcs_storage_backends(tmp_path):
    local_dir = tmp_path / "local_archive"
    local_store = LocalStorageBackend(archive_dir=local_dir)

    path_str = local_store.put_bytes("normalized/sample.jpg", b"local-image-bytes", "image/jpeg")
    assert "sample.jpg" in path_str
    assert local_store.exists("normalized/sample.jpg") is True
    assert local_store.get_bytes("normalized/sample.jpg") == b"local-image-bytes"
    assert local_store.list_keys("normalized") == ["normalized/sample.jpg"]
    assert local_store.build_download_url("normalized/sample.jpg") == "/archive/normalized/sample.jpg"

    with pytest.raises(ValueError):
        local_store.put_bytes("../escape.txt", b"bad")

    gcs_objects: Dict[str, bytes] = {}
    gcs_store = GcsStorageBackend(
        bucket="test-bucket",
        prefix="sololedger",
        local_cache_dir=tmp_path / "gcs_cache",
        write_through_local=False,
        transport=_build_mock_gcs_transport(gcs_objects),
    )

    uri = gcs_store.put_bytes("normalized/receipt_1.jpg", b"gcs-jpeg-bytes", "image/jpeg")
    assert uri == "gs://test-bucket/sololedger/normalized/receipt_1.jpg"
    assert gcs_store.exists("normalized/receipt_1.jpg") is True
    assert gcs_store.exists("normalized/missing.jpg") is False
    assert gcs_store.get_bytes("normalized/receipt_1.jpg") == b"gcs-jpeg-bytes"
    assert gcs_store.list_keys("normalized") == ["normalized/receipt_1.jpg"]

    signed_url = gcs_store.build_download_url("normalized/receipt_1.jpg", expires_in_sec=600)
    assert signed_url.startswith(
        "https://storage.googleapis.com/test-bucket/sololedger/normalized/receipt_1.jpg?"
    )
    assert "expires=" in signed_url and "sig=" in signed_url

    with pytest.raises(FileNotFoundError):
        gcs_store.get_bytes("normalized/does_not_exist.jpg")


@pytest.mark.asyncio
async def test_gcs_receipt_upload_dedup_and_ephemeral_tax_pack_zip(db_conn, tmp_path):
    cur = db_conn.cursor()
    archive_dir = tmp_path / "ephemeral_archive"
    gcs_objects: Dict[str, bytes] = {}
    gcs_store = GcsStorageBackend(
        bucket="test-bucket",
        prefix="sololedger",
        access_token="explicit-test-token",
        local_cache_dir=archive_dir,
        write_through_local=True,
        transport=_build_mock_gcs_transport(gcs_objects),
    )

    receipt_bytes = b"\xff\xd8\xff\xe0MOCK-RECEIPT-CONTENT-FOR-GCS"
    ocr_res = OcrExtractionResult(
        biz_reg_no="1208147521",
        merchant_name="쿠팡",
        approval_no="44556677",
        transacted_at="2026-10-15 11:20:00",
        total_amount=45_000,
        supply_value=40_909,
        vat_amount=4_091,
        line_items=[OcrLineItem(item="모니터암", qty=1, price=45_000)],
        confidence=0.98,
    )

    outcome = await process_and_link_receipt(
        cur,
        file_bytes=receipt_bytes,
        original_file_name="coupang_order.jpg",
        source_channel="WEB_UPLOAD",
        ocr_override=ocr_res,
        archive_dir=archive_dir,
        storage=gcs_store,
    )
    db_conn.commit()

    arch_name = outcome["archived_file_name"]
    assert f"sololedger/normalized/{arch_name}" in gcs_objects
    assert "sololedger/original/coupang_order.jpg" in gcs_objects

    # Duplicate upload with identical SHA-256 must be blocked
    with pytest.raises(DuplicateReceiptError):
        await process_and_link_receipt(
            cur,
            file_bytes=receipt_bytes,
            original_file_name="coupang_order_dup.jpg",
            ocr_override=ocr_res,
            archive_dir=archive_dir,
            storage=gcs_store,
        )

    # Simulate ephemeral Cloud Run container restart wiping local /tmp/archive/normalized
    shutil.rmtree(archive_dir / "normalized")
    assert not (archive_dir / "normalized" / arch_name).exists()

    pack = generate_tax_accountant_pack(
        cur,
        year_month="202610",
        archive_dir=archive_dir,
        storage=gcs_store,
    )
    db_conn.commit()

    assert pack["exported_count"] == 1
    assert pack["bundled_receipts_count"] == 1
    assert pack["remote_zip_uri"] == "gs://test-bucket/sololedger/exports/SoloLedger_세무증빙_202610.zip"
    assert pack["remote_csv_uri"] == "gs://test-bucket/sololedger/exports/SoloLedger_기장원장_202610.csv"

    with zipfile.ZipFile(pack["zip_file_path"], "r") as zf:
        names = zf.namelist()
        assert f"receipts/{arch_name}" in names
        assert zf.read(f"receipts/{arch_name}") == receipt_bytes


def test_sqlite_snapshot_backup_restore_and_corrupt_guard(test_db_path, tmp_path):
    conn = get_connection(test_db_path)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount,
            account_code, account_name, vat_deduction_type
        ) VALUES ('3081', '2026-10-20 09:00:00', 'GS칼텍스', 55000, 50000, 5000, '822', '차량유지비', 'NON_DEDUCTIBLE')
        """
    )
    conn.commit()
    conn.close()

    gcs_objects: Dict[str, bytes] = {}
    gcs_store = GcsStorageBackend(
        bucket="test-bucket",
        prefix="sololedger",
        access_token="snap-token",
        write_through_local=False,
        transport=_build_mock_gcs_transport(gcs_objects),
    )

    backup_info = backup_sqlite_snapshot_to_storage(db_path=test_db_path, storage=gcs_store)
    assert backup_info["status"] == "backed_up"
    assert backup_info["backend"] == "gcs"
    assert backup_info["size_bytes"] > 0
    assert f"sololedger/{LATEST_DB_OBJECT_KEY}" in gcs_objects

    # Delete local DB and restore into a brand new location
    restored_db_path = tmp_path / "cold_start" / "restored.db"
    restore_info = restore_sqlite_snapshot_from_storage(
        db_path=str(restored_db_path),
        storage=gcs_store,
    )
    assert restore_info["status"] == "restored"
    assert restore_info["bytes_restored"] == backup_info["size_bytes"]

    r_conn = get_connection(str(restored_db_path))
    r_cur = r_conn.cursor()
    r_cur.execute("SELECT raw_merchant_name, total_amount FROM card_transactions")
    rows = r_cur.fetchall()
    r_conn.close()
    assert len(rows) == 1
    assert rows[0]["raw_merchant_name"] == "GS칼텍스"
    assert rows[0]["total_amount"] == 55_000

    # Existing non-empty DB skips restore when overwrite=False
    skip_info = restore_sqlite_snapshot_from_storage(
        db_path=str(restored_db_path),
        storage=gcs_store,
        overwrite=False,
    )
    assert skip_info["status"] == "skipped_existing"

    # Corrupt non-SQLite snapshot payload must be rejected
    gcs_objects[f"sololedger/{LATEST_DB_OBJECT_KEY}"] = b"NOT_A_VALID_SQLITE_HEADER" * 10
    with pytest.raises(ValueError, match="Invalid or corrupted SQLite snapshot header"):
        restore_sqlite_snapshot_from_storage(
            db_path=str(restored_db_path),
            storage=gcs_store,
            overwrite=True,
        )


def test_cloud_mode_lifespan_and_scheduler_job_endpoints(tmp_path, monkeypatch):
    db_file = tmp_path / "cloud_mode.db"
    archive_dir = tmp_path / "cloud_archive"
    monkeypatch.setenv("SOLOLEDGER_DB_PATH", str(db_file))
    monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("SOLOLEDGER_API_KEY", "test-secret-key")
    monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")
    monkeypatch.setenv("SOLOLEDGER_STORAGE_BACKEND", "local")
    monkeypatch.setenv("SOLOLEDGER_SCHEDULER_SECRET", "my-sched-secret")
    init_db(str(db_file))

    with TestClient(app) as c:
        assert app.state.email_watcher_active is False

        # Unauthorized requests rejected
        assert c.post("/api/v1/cloud/jobs/email-sync").status_code == 401
        assert (
            c.post(
                "/api/v1/cloud/jobs/snapshot-backup",
                headers={"X-CloudScheduler-Secret": "wrong-secret"},
            ).status_code
            == 401
        )

        # Authorized via X-CloudScheduler-Secret
        r_email = c.post(
            "/api/v1/cloud/jobs/email-sync",
            json={"lookback_days": 7, "max_messages": 50, "backup_after_sync": True},
            headers={"X-CloudScheduler-Secret": "my-sched-secret"},
        )
        assert r_email.status_code == 200
        email_body = r_email.json()
        assert email_body["status"] == "completed"
        assert email_body["cloud_mode"] is True
        assert email_body["email_sync"]["status"] == "no_accounts_configured"

        # Authorized via X-API-Key
        r_snap = c.post(
            "/api/v1/cloud/jobs/snapshot-backup",
            json={"verify_archive_keys": True},
            headers={"X-API-Key": "test-secret-key"},
        )
        assert r_snap.status_code == 200
        snap_body = r_snap.json()
        assert snap_body["status"] == "backed_up"
        assert snap_body["backend"] == "local"
        assert snap_body["archive_keys_count"] >= 2

    cmds = build_nas_pull_sync_command(
        gcs_bucket="sololedger-prod-bucket",
        gcs_prefix="sololedger",
        local_nas_dir=r"Z:\HDD1\Data\SoloLedger",
    )
    assert cmds["source_uri"] == "gs://sololedger-prod-bucket/sololedger"
    assert "--delete" not in cmds["gcloud_rsync"]
    assert "rclone copy" in cmds["rclone_copy"]


def test_runtime_configs_and_cold_start_receipt_and_apk_fallback(tmp_path, monkeypatch):
    db_file = tmp_path / "cold_start.db"
    src_archive = tmp_path / "src_archive"
    src_archive.mkdir(parents=True, exist_ok=True)
    (src_archive / "corp_card_policy.json").write_text(
        '{"corp_only_mode": true, "allowed_cards": {"3081": "우리법인"}}',
        encoding="utf-8",
    )
    (src_archive / "email_watcher_config.json").write_text(
        '{"auto_poll_enabled": false, "accounts": []}',
        encoding="utf-8",
    )
    init_db(str(db_file))

    gcs_objects: Dict[str, bytes] = {}
    gcs_store = GcsStorageBackend(
        bucket="test-bucket",
        prefix="sololedger",
        access_token="cfg-token",
        write_through_local=False,
        transport=_build_mock_gcs_transport(gcs_objects),
    )

    snap = backup_sqlite_snapshot_to_storage(
        db_path=str(db_file),
        storage=gcs_store,
        include_dated=False,
        archive_dir=src_archive,
    )
    assert snap["dated_uri"] is None
    assert set(snap["synced_configs"]) == {"corp_card_policy.json", "email_watcher_config.json"}
    assert "sololedger/configs/corp_card_policy.json" in gcs_objects

    cold_db = tmp_path / "ephemeral" / "sololedger_prod.db"
    cold_archive = tmp_path / "ephemeral" / "archive"
    restored = restore_sqlite_snapshot_from_storage(
        db_path=str(cold_db),
        storage=gcs_store,
        archive_dir=cold_archive,
    )
    assert restored["status"] == "restored"
    assert set(restored["restored_configs"]) == {
        "corp_card_policy.json",
        "email_watcher_config.json",
    }
    assert (cold_archive / "corp_card_policy.json").is_file()

    # Upload a PNG receipt and APK only into remote GCS, then verify cold-start serving
    png_bytes = b"\x89PNG\r\n\x1a\nMOCK_PNG_PAYLOAD"
    apk_bytes = b"PK\x03\x04MOCK_ANDROID_APK"
    gcs_store.put_bytes("normalized/20261129_test_slip.png", png_bytes, "image/png")
    gcs_store.put_bytes("mobile/SoloLedger-mobile.apk", apk_bytes, "application/octet-stream")

    resolved = resolve_archived_receipt_bytes(
        original_file_path="/nonexistent/orig.png",
        archived_file_name="20261129_test_slip.png",
        archive_dir=cold_archive,
        storage=gcs_store,
    )
    assert resolved == png_bytes
    assert (cold_archive / "normalized" / "20261129_test_slip.png").read_bytes() == png_bytes

    # Wipe local cache again and verify FastAPI endpoints fetch from GCS seamlessly
    shutil.rmtree(cold_archive / "normalized")
    conn = get_connection(str(cold_db))
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount,
            account_code, account_name, vat_deduction_type
        ) VALUES ('3081', '2026-11-29 10:00:00', '스타벅스', 5500, 5000, 500, '811', '복리후생비', 'DEDUCTIBLE')
        """
    )
    tx_id = int(cur.lastrowid)
    cur.execute(
        """
        INSERT INTO receipt_ocr_metadata (
            tx_id, file_hash_sha256, original_file_path, archived_file_name, source_channel
        ) VALUES (?, ?, ?, ?, 'WEB_UPLOAD')
        """,
        (tx_id, "a" * 64, "/missing/orig.png", "20261129_test_slip.png"),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("SOLOLEDGER_DB_PATH", str(cold_db))
    monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", str(cold_archive))
    monkeypatch.setenv("SOLOLEDGER_API_KEY", "cloud-key")
    monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")
    monkeypatch.setenv("SOLOLEDGER_STORAGE_BACKEND", "gcs")
    monkeypatch.setenv("SOLOLEDGER_GCS_BUCKET", "test-bucket")
    monkeypatch.setattr("sololedger.cloud_sync.get_storage_backend", lambda: gcs_store)
    monkeypatch.setattr("sololedger.api.get_storage_backend", lambda: gcs_store)
    monkeypatch.setattr("sololedger.api.PROJECT_ROOT", tmp_path / "empty_project_root")

    with TestClient(app) as client:
        r_meta = client.get(
            f"/api/v1/transactions/{tx_id}/receipt",
            headers={"X-API-Key": "cloud-key"},
        )
        assert r_meta.status_code == 200
        meta_json = r_meta.json()
        assert meta_json["has_receipt_file"] is True
        assert meta_json["is_renderable_image"] is True

        r_file = client.get(
            f"/api/v1/transactions/{tx_id}/receipt-file",
            headers={"X-API-Key": "cloud-key"},
        )
        assert r_file.status_code == 200
        assert r_file.content == png_bytes
        assert r_file.headers["content-type"] == "image/png"

        r_apk = client.get("/download/apk", headers={"X-API-Key": "cloud-key"})
        assert r_apk.status_code == 200
        assert r_apk.content == apk_bytes

        # Mutating webhook request must auto-persist updated SQLite snapshot to GCS
        gcs_objects.pop(f"sololedger/{LATEST_DB_OBJECT_KEY}", None)
        r_sms = client.post(
            "/api/v1/webhooks/sms",
            json={
                "raw_message": "[Web발신]\n우리(3081)승인\n11,000원 일시불\n11/29 12:00\n김밥천국",
                "sender": "15889955",
            },
            headers={"X-API-Key": "cloud-key"},
        )
        assert r_sms.status_code == 200
        assert f"sololedger/{LATEST_DB_OBJECT_KEY}" in gcs_objects


def test_pc_cloud_bidirectional_sync_and_legacy_fallback(tmp_path, monkeypatch):
    pc_db = tmp_path / "pc_prod.db"
    pc_archive = tmp_path / "pc_archive"
    pc_archive.mkdir(parents=True, exist_ok=True)
    (pc_archive / "corp_card_policy.json").write_text(
        '{"corp_only_mode": true, "registered_corp_cards": [{"card_last4": "3081"}]}',
        encoding="utf-8",
    )
    init_db(str(pc_db))
    pconn = get_connection(str(pc_db))
    pcur = pconn.cursor()
    pcur.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount,
            account_code, account_name, vat_deduction_type
        ) VALUES
        (
            '3081', '2026-11-28 09:00:00', '카카오모빌리티 택시',
            14300, 13000, 1300, '812', '여비교통비', 'NON_DEDUCTIBLE'
        ),
        (
            '3081', '2026-11-29 11:00:00', '스타벅스 강남점',
            6600, 6000, 600, '811', '복리후생비', 'DEDUCTIBLE'
        )
        """
    )
    pconn.commit()
    pconn.close()

    # 1. Legacy v1.5.0 Cloud Run fallback (404 on /fingerprint -> falls back to /health + /summary)
    def _legacy_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/cloud/sync/fingerprint":
            return httpx.Response(404, json={"detail": "Not Found"})
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "version": "1.5.0", "active_tax_rules": 4})
        if path == "/api/v1/dashboard/summary":
            return httpx.Response(200, json={"monthly_periods": [{"ym": "202611", "tx_count": 1}]})
        return httpx.Response(404)

    legacy_status = get_cloud_sync_status(
        cloud_url="https://mock-cloud.run.app",
        api_key="sync-key",
        db_path=str(pc_db),
        archive_dir=pc_archive,
        transport=httpx.MockTransport(_legacy_handler),
    )
    assert legacy_status["reachable"] is True
    assert legacy_status["legacy_cloud_api"] is True
    assert legacy_status["version_match"] is False
    assert legacy_status["tx_count_match"] is False
    assert legacy_status["in_sync"] is False
    assert len(legacy_status["diff_reasons"]) >= 2

    # 2. Modern Cloud Run instance backed by mock GCS + FastAPI TestClient bridge
    cloud_db = tmp_path / "cloud_tmp" / "sololedger_prod.db"
    cloud_db.parent.mkdir(parents=True, exist_ok=True)
    cloud_archive = tmp_path / "cloud_tmp" / "archive"
    init_db(str(cloud_db))

    gcs_objects: Dict[str, bytes] = {}
    gcs_store = GcsStorageBackend(
        bucket="sync-bucket",
        prefix="sololedger",
        access_token="sync-gcs-token",
        write_through_local=False,
        transport=_build_mock_gcs_transport(gcs_objects, expected_bucket="sync-bucket"),
    )

    monkeypatch.setenv("SOLOLEDGER_DB_PATH", str(cloud_db))
    monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", str(cloud_archive))
    monkeypatch.setenv("SOLOLEDGER_API_KEY", "sync-key")
    monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")
    monkeypatch.setenv("SOLOLEDGER_STORAGE_BACKEND", "gcs")
    monkeypatch.setenv("SOLOLEDGER_GCS_BUCKET", "sync-bucket")
    monkeypatch.setattr("sololedger.cloud_sync.get_storage_backend", lambda: gcs_store)
    monkeypatch.setattr("sololedger.api.get_storage_backend", lambda: gcs_store)

    with TestClient(app) as cloud_client:
        # Auth & one-way policy guards on cloud sync endpoints (PC -> Cloud push MUST be blocked with 403)
        assert cloud_client.get("/api/v1/cloud/sync/fingerprint").status_code == 401
        blocked_apply = cloud_client.post(
            "/api/v1/cloud/sync/apply-snapshot",
            json={"sqlite_base64": "bm90LWEtc3FsaXRlLWRiLWF0LWFsbA=="},
            headers={"X-API-Key": "sync-key"},
        )
        assert blocked_apply.status_code == 403
        blocked_push_ep = cloud_client.post(
            "/api/v1/cloud/sync/push",
            json={"sync_configs": True},
            headers={"X-API-Key": "sync-key"},
        )
        assert blocked_push_ep.status_code == 403

        dash_res = cloud_client.get("/dashboard", headers={"X-API-Key": "sync-key"})
        assert dash_res.status_code == 200
        assert "cloud-sync-badge" in dash_res.text
        assert "cloud-sync-modal-backdrop" in dash_res.text

        def _bridge_handler(req: httpx.Request) -> httpx.Response:
            raw_resp = cloud_client.request(
                method=req.method,
                url=str(req.url.raw_path, "ascii"),
                content=req.content,
                headers=dict(req.headers),
            )
            return httpx.Response(
                status_code=raw_resp.status_code,
                headers=dict(raw_resp.headers),
                content=raw_resp.content,
            )

        bridge_transport = httpx.MockTransport(_bridge_handler)

        # Before sync: version matches, tx_count differs (PC 2 vs Cloud 0)
        monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "false")
        pre_status = get_cloud_sync_status(
            cloud_url="https://live-cloud.run.app",
            api_key="sync-key",
            db_path=str(pc_db),
            archive_dir=pc_archive,
            transport=bridge_transport,
        )
        assert pre_status["version_match"] is True
        assert pre_status["tx_count_match"] is False
        assert pre_status["in_sync"] is False
        assert pre_status["allow_pc_to_cloud_push"] is False

        # Direct push_local_snapshot_to_cloud call is also blocked by one-way policy
        with pytest.raises(PermissionError):
            push_local_snapshot_to_cloud(
                cloud_url="https://live-cloud.run.app",
                api_key="sync-key",
                db_path=str(pc_db),
                archive_dir=pc_archive,
                transport=bridge_transport,
            )

        # Add 3 authoritative transactions + config on Cloud, then Pull Cloud -> PC (verifying safety backup)
        (cloud_archive / "corp_card_policy.json").parent.mkdir(parents=True, exist_ok=True)
        (cloud_archive / "corp_card_policy.json").write_text(
            '{"corp_only_mode": true, "registered_corp_cards": [{"card_last4": "3081"}]}',
            encoding="utf-8",
        )
        cconn = get_connection(str(cloud_db))
        cconn.execute(
            """
            INSERT INTO card_transactions (
                card_last4, transacted_at, raw_merchant_name,
                total_amount, supply_value, vat_amount,
                account_code, account_name, vat_deduction_type
            ) VALUES
            (
                '3081', '2026-11-28 09:00:00', '카카오모빌리티 택시',
                14300, 13000, 1300, '812', '여비교통비', 'NON_DEDUCTIBLE'
            ),
            (
                '3081', '2026-11-29 11:00:00', '스타벅스 강남점',
                6600, 6000, 600, '811', '복리후생비', 'DEDUCTIBLE'
            ),
            (
                '3081', '2026-11-29 14:30:00', '쿠팡 로켓배송',
                33000, 30000, 3000, '830', '소모품비', 'DEDUCTIBLE'
            )
            """
        )
        cconn.commit()
        cconn.close()

        monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")
        bkp_res = cloud_client.post(
            "/api/v1/cloud/jobs/snapshot-backup",
            json={"verify_archive_keys": False},
            headers={"X-API-Key": "sync-key"},
        )
        assert bkp_res.status_code == 200
        assert f"sololedger/{LATEST_DB_OBJECT_KEY}" in gcs_objects

        def _cloud_scoped_bridge(req: httpx.Request) -> httpx.Response:
            monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")
            try:
                raw_resp = cloud_client.request(
                    method=req.method,
                    url=str(req.url.raw_path, "ascii"),
                    content=req.content,
                    headers=dict(req.headers),
                )
            finally:
                monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "false")
            return httpx.Response(
                status_code=raw_resp.status_code,
                headers=dict(raw_resp.headers),
                content=raw_resp.content,
            )

        cloud_bridge = httpx.MockTransport(_cloud_scoped_bridge)
        monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "false")
        pull_res = pull_cloud_snapshot_to_local(
            cloud_url="https://live-cloud.run.app",
            api_key="sync-key",
            db_path=str(pc_db),
            archive_dir=pc_archive,
            company_scope_mode="corporate",
            transport=cloud_bridge,
        )
        assert pull_res["status"] == "pulled_from_cloud"
        safety_bkp = pull_res["local_result"]["safety_backup_path"]
        assert safety_bkp and "pre_sync_" in safety_bkp
        assert pull_res["local_result"]["fingerprint"]["tx_count"] == 3

        post_status = get_cloud_sync_status(
            cloud_url="https://live-cloud.run.app",
            api_key="sync-key",
            db_path=str(pc_db),
            archive_dir=pc_archive,
            transport=cloud_bridge,
        )
        assert post_status["in_sync"] is True
        assert post_status["tx_count_match"] is True
        assert post_status["amount_match"] is True

        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            apply_sqlite_snapshot_bytes(
                snapshot_bytes=gcs_objects[f"sololedger/{LATEST_DB_OBJECT_KEY}"],
                expected_sha256="0" * 64,
                db_path=str(pc_db),
                archive_dir=pc_archive,
                persist_to_storage=False,
            )

