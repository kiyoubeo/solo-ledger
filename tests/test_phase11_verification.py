"""Phase 11 (v1.6.0) Exhaustive Verification, Option Matrix & Non-Regression Test Suite.

Covers:
1. Tax accountant ZIP + CSV + Excluded CSV separate downloads & historical re-downloads
   (multi-run history, UTF-8 BOM, ZIP archive integrity, legacy & GCS cold-start recovery).
2. Cloud Main ('cloud_main') vs PC Debug ('pc_debug') runtime roles and strict One-Way Sync
   (Cloud -> PC allowed across all scopes with safety backup; PC -> Cloud blocked with 403).
3. Dual business entity management on separate pages:
   - Corporate ('디자인도하다'): /dashboard/corporate, /corporate, default /dashboard
   - Personal ('이스케이프디'): /dashboard/personal, /personal, ?company=personal
   with 100% database, archive, card policy, vehicle limit, and export history isolation.
4. Universal in-progress ('⏳') and completion ('✅'/'❌') feedback across all dashboard actions,
   verified both via HTML/JS contract inspection and live Headless Chromium CDP execution.
5. Exhaustive @pytest.mark.parametrize option testing across every multi-choice parameter
   and automated verification of docs/FEATURE_VERIFICATION_PLAN.md checklist rules.
"""

from __future__ import annotations

import io
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Dict

import httpx
import pytest
from fastapi.testclient import TestClient

from sololedger import __version__
from sololedger.api import app
from sololedger.cloud_sync import (
    pull_cloud_snapshot_to_local,
    push_local_snapshot_to_cloud,
)
from sololedger.config import settings
from sololedger.dashboard import ACCOUNT_CODE_CATALOG
from sololedger.db import get_connection, init_db
from sololedger.desktop_app import (
    EmbeddedServerController,
    build_desktop_start_url,
    find_free_port,
    run_desktop_app,
)
from sololedger.plan_verifier import verify_feature_verification_checklist, verify_plan_traceability
from sololedger.storage_backend import GcsStorageBackend

API_HEADERS = {"X-API-Key": "test-secret-key"}


def _build_mock_gcs_transport(
    objects: Dict[str, bytes],
    expected_bucket: str = "phase11-bucket",
) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path == f"/upload/storage/v1/b/{expected_bucket}/o" and request.method == "POST":
            name = params.get("name", "")
            objects[name] = request.content
            return httpx.Response(
                200,
                json={"bucket": expected_bucket, "name": name, "size": str(len(request.content))},
            )
        prefix_meta = f"/storage/v1/b/{expected_bucket}/o/"
        if path.startswith(prefix_meta) and request.method == "GET":
            from urllib.parse import unquote

            obj_name = unquote(path[len(prefix_meta) :])
            if obj_name not in objects:
                return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})
            if params.get("alt") == "media":
                return httpx.Response(200, content=objects[obj_name])
            return httpx.Response(200, json={"name": obj_name, "size": str(len(objects[obj_name]))})
        if path == f"/storage/v1/b/{expected_bucket}/o" and request.method == "GET":
            pref = params.get("prefix", "")
            matched = [{"name": k} for k in sorted(objects.keys()) if k.startswith(pref)]
            return httpx.Response(200, json={"items": matched})
        return httpx.Response(404, json={"detail": path})

    return httpx.MockTransport(_handler)


def _seed_company_tx(
    client: TestClient,
    company_id: str,
    card_last4: str,
    transacted_at: str,
    merchant: str,
    amount: int,
    account_code: str = "830",
    memo: str = "사무용품 구매",
) -> int:
    csv_text = (
        "거래일시,카드번호,승인번호,가맹점명,사업자등록번호,공급가액,부가세,합계금액\n"
        f"{transacted_at},{card_last4},AP{abs(hash((company_id, transacted_at, merchant))) % 900000 + 100000},"
        f"{merchant},1208800767,{round(amount / 1.1)},{amount - round(amount / 1.1)},{amount}\n"
    )
    import base64

    headers = {**API_HEADERS, "X-SoloLedger-Company": company_id}
    r_ing = client.post(
        "/api/v1/scraper/ingest",
        json={
            "portal": "HOMETAX",
            "content_b64": base64.b64encode(csv_text.encode("utf-8-sig")).decode("ascii"),
            "auto_generate_slips": True,
        },
        headers=headers,
    )
    assert r_ing.status_code == 200, r_ing.text
    r_list = client.get("/api/v1/transactions", headers=headers)
    assert r_list.status_code == 200
    items = r_list.json()["items"]
    tx_id = next(int(it["tx_id"]) for it in items if it["raw_merchant_name"] == merchant)
    r_patch = client.patch(
        f"/api/v1/transactions/{tx_id}",
        json={"account_code": account_code, "counterparty_info": memo},
        headers=headers,
    )
    assert r_patch.status_code == 200
    return tx_id


def test_tax_pack_separate_downloads_and_history_redownload() -> None:
    """Verify separate ZIP/CSV/Excluded-CSV downloads and historical re-download across multiple runs."""
    with TestClient(app) as client:
        # Run #1 for 202611: 1 active expense + 1 excluded personal row (900)
        _seed_company_tx(
            client,
            company_id="corporate",
            card_last4="3081",
            transacted_at="2026-11-05 11:10:00",
            merchant="알파문구 강남점",
            amount=33000,
            account_code="830",
            memo="복사용지 외",
        )
        _seed_company_tx(
            client,
            company_id="corporate",
            card_last4="3081",
            transacted_at="2026-11-06 19:20:00",
            merchant="이마트 가사지출",
            amount=55000,
            account_code="900",
            memo="개인 생필품",
        )

        gen1 = client.post(
            "/api/v1/exports/tax-pack",
            json={"year_month": "202611", "force_reexport": True, "run_pre_audit": True},
            headers=API_HEADERS,
        )
        assert gen1.status_code == 200, gen1.text
        d1 = gen1.json()
        assert d1["export_id"] >= 1
        assert d1["company_id"] == "corporate"
        assert d1["company_name"] == "디자인도하다"
        assert d1["exported_count"] == 1
        assert d1["excluded_count"] == 1
        assert d1["total_amount"] == 33000
        urls1 = d1["download_urls"]
        assert urls1["zip"] and urls1["csv"] and urls1["excluded_csv"]

        # Verify separate canonical downloads right after Run #1
        dl_zip_latest = client.get("/api/v1/exports/tax-pack/202611/download?auto_generate=false", headers=API_HEADERS)
        assert dl_zip_latest.status_code == 200
        with zipfile.ZipFile(io.BytesIO(dl_zip_latest.content), "r") as zf:
            names = zf.namelist()
            assert "SoloLedger_기장원장_202611.csv" in names
            assert "SoloLedger_경비제외_가지급금정산_202611.csv" in names

        dl_csv_latest = client.get("/api/v1/exports/tax-pack/202611/csv?auto_generate=false", headers=API_HEADERS)
        assert dl_csv_latest.status_code == 200
        assert dl_csv_latest.content.startswith(b"\xef\xbb\xbf")
        csv1_text = dl_csv_latest.content.decode("utf-8-sig")
        assert "알파문구 강남점" in csv1_text
        assert "이마트 가사지출" not in csv1_text

        dl_excl_latest = client.get("/api/v1/exports/tax-pack/202611/excluded-csv", headers=API_HEADERS)
        assert dl_excl_latest.status_code == 200
        assert dl_excl_latest.content.startswith(b"\xef\xbb\xbf")
        assert "이마트 가사지출" in dl_excl_latest.content.decode("utf-8-sig")

        # Add a second expense in 202611 and generate Run #2 (which overwrites canonical 202611 files)
        _seed_company_tx(
            client,
            company_id="corporate",
            card_last4="3081",
            transacted_at="2026-11-18 14:00:00",
            merchant="교보문고 광화문점",
            amount=22000,
            account_code="826",
            memo="디자인 전문서적",
        )
        gen2 = client.post(
            "/api/v1/exports/tax-pack",
            json={"year_month": "202611", "force_reexport": True, "run_pre_audit": True},
            headers=API_HEADERS,
        )
        assert gen2.status_code == 200
        d2 = gen2.json()
        assert d2["export_id"] > d1["export_id"]
        assert d2["exported_count"] == 2
        assert d2["total_amount"] == 55000

        # Query full history and verify BOTH Run #1 and Run #2 are preserved and separately downloadable!
        hist_res = client.get("/api/v1/exports/tax-pack/history", headers=API_HEADERS)
        assert hist_res.status_code == 200
        hist = hist_res.json()
        assert hist["company_name"] == "디자인도하다"
        assert hist["total_count"] == 2
        assert [it["export_id"] for it in hist["items"]] == [d2["export_id"], d1["export_id"]]

        # Re-download historical Run #1 CSV & ZIP -> must still reflect Run #1 (1 row: 33,000원, WITHOUT 교보문고!)
        hist1_csv = client.get(urls1["csv"], headers=API_HEADERS)
        assert hist1_csv.status_code == 200
        hist1_csv_txt = hist1_csv.content.decode("utf-8-sig")
        assert "알파문구 강남점" in hist1_csv_txt
        assert "교보문고 광화문점" not in hist1_csv_txt

        hist1_zip = client.get(urls1["zip"], headers=API_HEADERS)
        assert hist1_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(hist1_zip.content), "r") as zf1:
            inner_csv1 = zf1.read("SoloLedger_기장원장_202611.csv").decode("utf-8-sig")
            assert "교보문고 광화문점" not in inner_csv1

        hist1_excl = client.get(urls1["excluded_csv"], headers=API_HEADERS)
        assert hist1_excl.status_code == 200
        assert "이마트 가사지출" in hist1_excl.content.decode("utf-8-sig")

        # Re-download Run #2 CSV -> must reflect Run #2 (both 알파문구 and 교보문고)
        hist2_csv = client.get(d2["download_urls"]["csv"], headers=API_HEADERS)
        assert hist2_csv.status_code == 200
        hist2_csv_txt = hist2_csv.content.decode("utf-8-sig")
        assert "알파문구 강남점" in hist2_csv_txt
        assert "교보문고 광화문점" in hist2_csv_txt


def test_legacy_and_gcs_cold_start_export_history_recovery(tmp_path: Path, monkeypatch) -> None:
    """Verify legacy exports/ files and GCS-backed history snapshots survive local disk cold-starts."""
    gcs_objects: Dict[str, bytes] = {}
    gcs_store = GcsStorageBackend(
        bucket="phase11-bucket",
        prefix="sololedger",
        access_token="tok",
        write_through_local=False,
        transport=_build_mock_gcs_transport(gcs_objects, expected_bucket="phase11-bucket"),
    )
    monkeypatch.setenv("SOLOLEDGER_STORAGE_BACKEND", "gcs")
    monkeypatch.setenv("SOLOLEDGER_GCS_BUCKET", "phase11-bucket")
    monkeypatch.setattr("sololedger.archiver.get_storage_backend", lambda *a, **kw: gcs_store)
    monkeypatch.setattr("sololedger.exporters.get_storage_backend", lambda *a, **kw: gcs_store)
    monkeypatch.setattr("sololedger.api.get_storage_backend", lambda *a, **kw: gcs_store)
    monkeypatch.setattr("sololedger.cloud_sync.get_storage_backend", lambda *a, **kw: gcs_store)

    # Pre-seed a legacy 202609 export directly into GCS (no DB row in tax_export_history)
    legacy_csv = "\ufeff전표번호,가맹점\n1,레거시문구점\n".encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("SoloLedger_기장원장_202609.csv", legacy_csv)
    gcs_objects["sololedger/exports/SoloLedger_기장원장_202609.csv"] = legacy_csv
    gcs_objects["sololedger/exports/SoloLedger_세무증빙_202609.zip"] = buf.getvalue()

    with TestClient(app) as client:
        _seed_company_tx(
            client,
            company_id="corporate",
            card_last4="5522",
            transacted_at="2026-10-12 10:00:00",
            merchant="클라우드사무기기",
            amount=44000,
            account_code="830",
        )
        gen = client.post(
            "/api/v1/exports/tax-pack",
            json={"year_month": "202610", "force_reexport": True, "run_pre_audit": False},
            headers=API_HEADERS,
        )
        assert gen.status_code == 200
        exp_id = gen.json()["export_id"]

        # Simulate Cloud Run ephemeral container restart: wipe local archive/exports directory!
        local_exports = settings.archive_dir / "exports"
        if local_exports.exists():
            import shutil

            shutil.rmtree(local_exports)

        # History endpoint must list BOTH 202610 (DB + GCS) and 202609 (legacy GCS discovery)
        hist = client.get("/api/v1/exports/tax-pack/history", headers=API_HEADERS)
        assert hist.status_code == 200
        yms = [it["year_month"] for it in hist.json()["items"]]
        assert "202610" in yms
        assert "202609" in yms
        legacy_entry = next(it for it in hist.json()["items"] if it["year_month"] == "202609")
        assert legacy_entry["is_legacy"] is True

        # Re-downloading 202610 by export_id fetches transparently from GCS despite local wipe
        r_hist_csv = client.get(
            f"/api/v1/exports/tax-pack/history/{exp_id}/download?file_type=csv",
            headers=API_HEADERS,
        )
        assert r_hist_csv.status_code == 200
        assert "클라우드사무기기" in r_hist_csv.content.decode("utf-8-sig")

        # Re-downloading legacy 202609 CSV also recovers from GCS
        r_leg_csv = client.get(
            "/api/v1/exports/tax-pack/202609/csv?auto_generate=false",
            headers=API_HEADERS,
        )
        assert r_leg_csv.status_code == 200
        assert "레거시문구점" in r_leg_csv.content.decode("utf-8-sig")


def test_runtime_role_cloud_main_vs_pc_debug_modes(tmp_path: Path, monkeypatch) -> None:
    """Verify SOLOLEDGER_CLOUD_MODE switches cleanly between cloud_main and pc_debug roles."""
    # 1. PC Debug mode (default)
    monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "false")
    assert settings.runtime_role == "pc_debug"
    assert settings.allow_pc_to_cloud_push is False

    with TestClient(app) as pc_client:
        h_pc = pc_client.get("/health").json()
        assert h_pc["runtime_role"] == "pc_debug"
        assert h_pc["allow_pc_to_cloud_push"] is False
        dash_pc = pc_client.get("/dashboard").text
        assert "PC 디버깅 모드" in dash_pc
        assert "IS_CLOUD_MAIN_MODE = false" in dash_pc

    check_summary = run_desktop_app(
        host="127.0.0.1",
        port=find_free_port("127.0.0.1"),
        check_only=True,
        check_output=tmp_path / "pc_debug_check.json",
    )
    assert check_summary["status"] == "ok"
    assert check_summary["runtime_role"] == "pc_debug"
    assert "PC 디버깅 모드" in check_summary["window_title"]

    # 2. Cloud Main mode
    monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")
    assert settings.runtime_role == "cloud_main"
    assert settings.allow_pc_to_cloud_push is False

    with TestClient(app) as cloud_client:
        h_cld = cloud_client.get("/health").json()
        assert h_cld["runtime_role"] == "cloud_main"
        assert h_cld["allow_pc_to_cloud_push"] is False
        dash_cld = cloud_client.get("/dashboard").text
        assert "클라우드 본프로그램" in dash_cld
        assert "IS_CLOUD_MAIN_MODE = true" in dash_cld


@pytest.mark.parametrize("company_scope_opt", ["corporate", "personal", "all", "current"])
@pytest.mark.parametrize("sync_configs_opt", [True, False])
def test_cloud_blocks_pc_data_push_and_allows_pc_pull_all_scopes(
    tmp_path: Path,
    monkeypatch,
    company_scope_opt: str,
    sync_configs_opt: bool,
) -> None:
    """Verify Cloud rejects PC push (403) and PC pulls Cloud data across every scope & config option."""
    cloud_root = tmp_path / "cloud_env"
    cloud_root.mkdir(parents=True, exist_ok=True)
    cloud_corp_db = cloud_root / "sololedger_prod.db"
    cloud_pers_db = cloud_root / "sololedger_personal.db"
    cloud_corp_arch = cloud_root / "archive"
    cloud_pers_arch = cloud_root / "archive_personal"
    cloud_corp_arch.mkdir(parents=True, exist_ok=True)
    cloud_pers_arch.mkdir(parents=True, exist_ok=True)

    init_db(str(cloud_corp_db))
    init_db(str(cloud_pers_db))

    c_conn = get_connection(str(cloud_corp_db))
    c_conn.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount,
            account_code, account_name, vat_deduction_type
        ) VALUES (
            '1111', '2026-11-10 10:00:00', '디자인도하다클라우드전표',
            55000, 50000, 5000, '830', '소모품비', 'DEDUCTIBLE'
        )
        """
    )
    c_conn.commit()
    c_conn.close()
    (cloud_corp_arch / "corp_card_policy.json").write_text(
        '{"corp_only_mode": true, "registered_corp_cards": [{"card_last4": "1111"}]}',
        encoding="utf-8",
    )

    p_conn = get_connection(str(cloud_pers_db))
    p_conn.execute(
        """
        INSERT INTO card_transactions (
            card_last4, transacted_at, raw_merchant_name,
            total_amount, supply_value, vat_amount,
            account_code, account_name, vat_deduction_type
        ) VALUES (
            '2222', '2026-11-11 15:00:00', '이스케이프디클라우드전표',
            77000, 70000, 7000, '501', '원재료비', 'DEDUCTIBLE'
        )
        """
    )
    p_conn.commit()
    p_conn.close()
    (cloud_pers_arch / "corp_card_policy.json").write_text(
        '{"corp_only_mode": true, "registered_corp_cards": [{"card_last4": "2222"}]}',
        encoding="utf-8",
    )

    # PC debug workspace (starts empty)
    pc_root = tmp_path / "pc_env"
    pc_root.mkdir(parents=True, exist_ok=True)
    pc_corp_db = pc_root / "sololedger_prod.db"
    pc_pers_db = pc_root / "sololedger_personal.db"
    pc_corp_arch = pc_root / "archive"
    init_db(str(pc_corp_db))
    init_db(str(pc_pers_db))

    with TestClient(app) as bridge_app_client:
        # 1. Verify Cloud mode strictly blocks apply-snapshot, push, and pull on Cloud!
        monkeypatch.setenv("SOLOLEDGER_DB_PATH", str(cloud_corp_db))
        monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", str(cloud_corp_arch))
        monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")

        r_apply_blocked = bridge_app_client.post(
            "/api/v1/cloud/sync/apply-snapshot",
            json={"sqlite_base64": "U1FMaXRlIGZvcm1hdCAzAA=="},
            headers=API_HEADERS,
        )
        assert r_apply_blocked.status_code == 403

        r_push_blocked = bridge_app_client.post(
            "/api/v1/cloud/sync/push",
            json={"sync_configs": True},
            headers=API_HEADERS,
        )
        assert r_push_blocked.status_code == 403

        r_cloud_pull_blocked = bridge_app_client.post(
            "/api/v1/cloud/sync/pull",
            json={"sync_configs": sync_configs_opt, "company_scope": company_scope_opt},
            headers=API_HEADERS,
        )
        assert r_cloud_pull_blocked.status_code == 403

        # 2. Bridge httpx requests from PC client -> Cloud instance
        def _pc_to_cloud_bridge(req: httpx.Request) -> httpx.Response:
            prev_db = str(pc_corp_db)
            prev_arch = str(pc_corp_arch)
            monkeypatch.setenv("SOLOLEDGER_DB_PATH", str(cloud_corp_db))
            monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", str(cloud_corp_arch))
            monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "true")
            try:
                raw_resp = bridge_app_client.request(
                    method=req.method,
                    url=str(req.url.raw_path, "ascii"),
                    content=req.content,
                    headers=dict(req.headers),
                )
            finally:
                monkeypatch.setenv("SOLOLEDGER_DB_PATH", prev_db)
                monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", prev_arch)
                monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "false")
            return httpx.Response(
                status_code=raw_resp.status_code,
                headers=dict(raw_resp.headers),
                content=raw_resp.content,
            )

        monkeypatch.setenv("SOLOLEDGER_DB_PATH", str(pc_corp_db))
        monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", str(pc_corp_arch))
        monkeypatch.setenv("SOLOLEDGER_CLOUD_MODE", "false")
        monkeypatch.setenv("SOLOLEDGER_CLOUD_URL", "https://cloud-main.example.run.app")

        # PC -> Cloud push via API and function must ALSO be rejected
        assert (
            bridge_app_client.post(
                "/api/v1/cloud/sync/push",
                json={"sync_configs": sync_configs_opt, "company_scope": company_scope_opt},
                headers=API_HEADERS,
            ).status_code
            == 403
        )
        with pytest.raises(PermissionError):
            push_local_snapshot_to_cloud(cloud_url="https://cloud-main.example.run.app", api_key="test-secret-key")

        # Execute Cloud -> PC pull via FastAPI endpoint /api/v1/cloud/sync/pull with mocked bridge transport
        monkeypatch.setattr(
            "sololedger.api.pull_cloud_snapshot_to_local",
            lambda **kw: pull_cloud_snapshot_to_local(**kw, transport=httpx.MockTransport(_pc_to_cloud_bridge)),
        )

        r_pull = bridge_app_client.post(
            "/api/v1/cloud/sync/pull",
            json={"sync_configs": sync_configs_opt, "company_scope": company_scope_opt},
            headers={**API_HEADERS, "X-SoloLedger-Company": "corporate"},
        )
        assert r_pull.status_code == 200, r_pull.text
        pdata = r_pull.json()
        assert pdata["status"] == "pulled_from_cloud"
        synced_ids = [c["company_id"] for c in pdata["synced_companies"]]

        if company_scope_opt in ("corporate", "current"):
            assert synced_ids == ["corporate"]
        elif company_scope_opt == "personal":
            assert synced_ids == ["personal"]
        else:
            assert synced_ids == ["corporate", "personal"]

        if "corporate" in synced_ids:
            chk_c = get_connection(str(pc_corp_db))
            cnt_c = chk_c.execute("SELECT COUNT(*) FROM card_transactions").fetchone()[0]
            chk_c.close()
            assert cnt_c == 1
            assert (pc_corp_arch / "corp_card_policy.json").exists() is sync_configs_opt

        if "personal" in synced_ids:
            chk_p = get_connection(str(pc_pers_db))
            cnt_p = chk_p.execute("SELECT COUNT(*) FROM card_transactions").fetchone()[0]
            chk_p.close()
            assert cnt_p == 1
            assert (pc_root / "archive_personal" / "corp_card_policy.json").exists() is sync_configs_opt


def test_company_pages_and_complete_data_isolation() -> None:
    """Verify separate pages, entity terminology, and 100% isolation between '디자인도하다' and '이스케이프디'."""
    with TestClient(app) as client:
        # 1. Seed completely distinct data, card policies, vehicle costs, and exports per company
        _seed_company_tx(
            client,
            company_id="corporate",
            card_last4="9001",
            transacted_at="2026-11-12 10:30:00",
            merchant="디자인도하다전용인쇄소",
            amount=110000,
            account_code="826",
            memo="법인 카탈로그 인쇄",
        )
        _seed_company_tx(
            client,
            company_id="personal",
            card_last4="7002",
            transacted_at="2026-11-13 16:45:00",
            merchant="이스케이프디전용목재소",
            amount=220000,
            account_code="501",
            memo="방탈출 세트 원재료",
        )

        # Register distinct cards per company
        client.post(
            "/api/v1/system/corp-card-policy",
            json={"issuer": "WOORI", "card_last4": "9001", "label": "디자인도하다우리(9001)"},
            headers={**API_HEADERS, "X-SoloLedger-Company": "corporate"},
        )
        client.post(
            "/api/v1/system/corp-card-policy",
            json={"issuer": "KB", "card_last4": "7002", "label": "이스케이프디국민(7002)"},
            headers={**API_HEADERS, "X-SoloLedger-Company": "personal"},
        )

        # Generate tax packs separately
        client.post(
            "/api/v1/exports/tax-pack",
            json={"year_month": "202611", "force_reexport": True},
            headers={**API_HEADERS, "X-SoloLedger-Company": "corporate"},
        )
        client.post(
            "/api/v1/exports/tax-pack",
            json={"year_month": "202611", "force_reexport": True},
            headers={**API_HEADERS, "X-SoloLedger-Company": "personal"},
        )

        # 2. Verify dedicated pages & short aliases
        assert client.get("/", follow_redirects=False).headers["location"] == "/dashboard"
        assert "디자인도하다" in client.get("/corporate").text
        assert "이스케이프디" in client.get("/personal").text

        corp_html = client.get("/dashboard/corporate").text
        pers_html = client.get("/dashboard/personal").text

        # Corporate page ('디자인도하다') checks
        assert "디자인도하다" in corp_html
        assert "ACTIVE_COMPANY_ID = 'corporate'" in corp_html
        assert "DASHBOARD_BASE_PATH = '/dashboard/corporate'" in corp_html
        assert "법인 인정 경비" in corp_html
        assert "가지급금/사적사용" in corp_html
        assert "디자인도하다전용인쇄소" in corp_html
        assert "이스케이프디전용목재소" not in corp_html

        # Personal page ('이스케이프디') checks
        assert "이스케이프디" in pers_html
        assert "ACTIVE_COMPANY_ID = 'personal'" in pers_html
        assert "DASHBOARD_BASE_PATH = '/dashboard/personal'" in pers_html
        assert "사업용카드 등록·설정" in pers_html
        assert "개인사업 필요경비" in pers_html
        assert "가사경비/인출금" in pers_html
        assert "이스케이프디전용목재소" in pers_html
        assert "디자인도하다전용인쇄소" not in pers_html

        # 3. Verify API-level data isolation across transactions, card policies, and export histories
        corp_txs = client.get(
            "/api/v1/transactions",
            headers={**API_HEADERS, "X-SoloLedger-Company": "corporate"},
        ).json()
        pers_txs = client.get(
            "/api/v1/transactions",
            headers={**API_HEADERS, "X-SoloLedger-Company": "personal"},
        ).json()
        assert [t["raw_merchant_name"] for t in corp_txs["items"]] == ["디자인도하다전용인쇄소"]
        assert [t["raw_merchant_name"] for t in pers_txs["items"]] == ["이스케이프디전용목재소"]

        corp_pol = client.get(
            "/api/v1/system/corp-card-policy",
            headers={**API_HEADERS, "X-SoloLedger-Company": "corporate"},
        ).json()
        pers_pol = client.get(
            "/api/v1/system/corp-card-policy",
            headers={**API_HEADERS, "X-SoloLedger-Company": "personal"},
        ).json()
        assert [c["card_last4"] for c in corp_pol["registered_corp_cards"]] == ["9001"]
        assert [c["card_last4"] for c in pers_pol["registered_corp_cards"]] == ["7002"]

        corp_hist = client.get("/api/v1/exports/tax-pack/history?company=corporate", headers=API_HEADERS).json()
        pers_hist = client.get("/api/v1/exports/tax-pack/history?company=personal", headers=API_HEADERS).json()
        assert corp_hist["company_name"] == "디자인도하다"
        assert corp_hist["items"][0]["total_amount"] == 110000
        assert pers_hist["company_name"] == "이스케이프디"
        assert pers_hist["items"][0]["total_amount"] == 220000

        # 4. Verify GET /api/v1/companies directory metadata & totals
        comp_res = client.get("/api/v1/companies", headers=API_HEADERS)
        assert comp_res.status_code == 200
        comp_map = {c["company_id"]: c for c in comp_res.json()["companies"]}
        assert set(comp_map.keys()) == {"corporate", "personal"}
        assert comp_map["corporate"]["company_name"] == "디자인도하다"
        assert comp_map["corporate"]["dashboard_path"] == "/dashboard/corporate"
        assert comp_map["corporate"]["active_total_amount"] == 110000
        assert comp_map["personal"]["company_name"] == "이스케이프디"
        assert comp_map["personal"]["dashboard_path"] == "/dashboard/personal"
        assert comp_map["personal"]["active_total_amount"] == 220000


def test_all_dashboard_actions_expose_progress_and_completion_feedback() -> None:
    """Verify every executable dashboard feature exposes progress & completion feedback with zero leaks."""
    with TestClient(app) as client:
        for path in ("/dashboard", "/dashboard/corporate", "/dashboard/personal"):
            resp = client.get(path)
            assert resp.status_code == 200
            html_text = resp.text
            assert "{{" not in html_text
            assert "}}" not in html_text
            assert f"SoloLedger 경비·세무증빙 대시보드 (v{__version__})" in html_text
            assert html_text.count('class="section-sticky-bar"') == 4

        html_text = client.get("/dashboard/corporate").text
        for required_symbol in (
            'id="company-switcher-bar"',
            'id="tab-company-corporate"',
            'id="tab-company-personal"',
            'id="tax-export-modal-backdrop"',
            'id="tax-export-history-tbody"',
            'id="tax-export-latest-downloads"',
            'id="cloud-pull-scope"',
            'id="badge-cloud-push-blocked"',
            'id="upload-extra-actions"',
            'id="btn-auto-process-cancellations"',
            'id="cancel-fallback-policy-select"',
            'id="btn-pending-auto-cancel"',
            "async function runTrackedAction(",
            "function switchCompanyPage(",
            "function openTaxExportModal(",
            "async function executeTaxPackGeneration(",
            "async function loadTaxExportHistory(",
            "async function downloadTaxExportFile(",
            "async function pullLedgerFromCloud(",
            "async function autoProcessCanceledTransactions(",
        ):
            assert required_symbol in html_text, f"Missing dashboard UI/JS contract: {required_symbol}"

        # Ensure all previously silent mutating functions invoke runTrackedAction for progress + completion modal
        for tracked_fn in (
            "saveStatementForActiveTx",
            "saveAccountListTx",
            "saveTxMemo",
            "excludeTxPersonal",
            "bulkApplySelectedPending",
            "bulkExcludeSelectedPending",
            "bulkDeleteSelectedPending",
            "deleteSingleTx",
            "importPhoneSms",
            "reapplyRules",
            "autoProcessCanceledTransactions",
            "generateElectronicSlips",
            "backupToNas",
            "submitCoupangPaste",
            "downloadTaxExportFile",
            "executeTaxPackGeneration",
            "pullLedgerFromCloud",
        ):
            fn_pos = html_text.find(f"function {tracked_fn}(")
            assert fn_pos != -1, f"Missing JS function: {tracked_fn}"
            fn_window = html_text[fn_pos : fn_pos + 4500]
            assert "runTrackedAction(" in fn_window, (
                f"{tracked_fn} must display progress & completion via runTrackedAction"
            )


def test_headless_chromium_company_switch_progress_and_export_download(tmp_path: Path) -> None:
    """Verify Headless Chromium writes actual .csv & .zip files to disk when clicking download buttons."""
    from sololedger.scraper_service import _CdpWebSocket, _find_local_chromium_executable

    browser_exe = _find_local_chromium_executable()
    if not browser_exe:
        return

    server_port = find_free_port("127.0.0.1")
    cdp_port = find_free_port("127.0.0.1")
    profile_dir = tmp_path / "cdp_phase11_profile"
    download_dir = tmp_path / "browser_downloads"
    profile_dir.mkdir(parents=True, exist_ok=True)
    download_dir.mkdir(parents=True, exist_ok=True)

    # Seed 1 transaction into personal ('이스케이프디') before opening browser
    with TestClient(app) as seed_client:
        _seed_company_tx(
            seed_client,
            company_id="personal",
            card_last4="8844",
            transacted_at="2026-11-20 13:00:00",
            merchant="이스케이프디조명공방",
            amount=66000,
            account_code="830",
            memo="테마룸 조명 부품",
        )

    controller = EmbeddedServerController(bind_host="127.0.0.1", port=server_port)
    proc = None
    ws = None
    try:
        base_url = controller.start(timeout=10.0)
        pers_url = build_desktop_start_url(base_url, "/dashboard/personal")

        proc = subprocess.Popen(
            [
                browser_exe,
                "--headless=new",
                f"--remote-debugging-port={cdp_port}",
                "--remote-allow-origins=*",
                f"--user-data-dir={profile_dir}",
                "--window-size=1400,900",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
                pers_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        ws_url = ""
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                resp = httpx.get(f"http://127.0.0.1:{cdp_port}/json", timeout=1.0, trust_env=False)
                if resp.status_code == 200:
                    for tgt in resp.json():
                        if tgt.get("type") == "page" and tgt.get("webSocketDebuggerUrl"):
                            ws_url = tgt["webSocketDebuggerUrl"]
                            break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.15)
        assert ws_url, "Failed to attach CDP WebSocket"

        ws = _CdpWebSocket(ws_url, timeout=15.0)
        ws.call("Page.enable", msg_id=1)
        ws.call("Runtime.enable", msg_id=2)
        ws.call(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(download_dir), "eventsEnabled": True},
            msg_id=3,
        )

        ready = False
        for seq in range(10, 40):
            ev = ws.call(
                "Runtime.evaluate",
                {"expression": "typeof executeTaxPackGeneration === 'function'", "returnByValue": True},
                msg_id=seq,
            )
            if ev.get("result", {}).get("result", {}).get("value") is True:
                ready = True
                break
            time.sleep(0.15)
        assert ready

        # Verify personal company context & execute tax pack generation with gated in-flight check
        js_gate_tax_pack = """
        (() => {
          openTaxExportModal('202611');
          document.getElementById('tax-export-audit-chk').checked = false;
          const origFetch = window.fetch.bind(window);
          window.__releaseExportGate = null;
          const gate = new Promise((r) => { window.__releaseExportGate = r; });
          window.fetch = async function(url, opts) {
            if (String(url).includes('/api/v1/exports/tax-pack') && opts && opts.method === 'POST') {
              await gate;
            }
            return origFetch(url, opts);
          };
          window.__exportPromise = executeTaxPackGeneration();
          const bd = document.getElementById('upload-status-modal-backdrop');
          return {
            activeCompanyId: ACTIVE_COMPANY_ID,
            activeCompanyName: ACTIVE_COMPANY_NAME,
            inFlightState: uploadModalState,
            inFlightModalOpen: bd.classList.contains('open'),
            inFlightTitle: document.getElementById('upload-status-title').textContent.trim()
          };
        })()
        """
        inflight = ws.call(
            "Runtime.evaluate",
            {"expression": js_gate_tax_pack, "returnByValue": True},
            msg_id=50,
        )["result"]["result"]["value"]
        assert inflight["activeCompanyId"] == "personal"
        assert inflight["activeCompanyName"] == "이스케이프디"
        assert inflight["inFlightState"] == "loading"
        assert inflight["inFlightModalOpen"] is True
        assert "진행 중" in inflight["inFlightTitle"]

        js_complete_tax_pack = """
        (async () => {
          window.__releaseExportGate();
          await window.__exportPromise;
          return {
            doneState: uploadModalState,
            doneTitle: document.getElementById('upload-status-title').textContent.trim(),
            extraBtnsText: document.getElementById('upload-extra-actions').textContent.trim(),
            latestBoxText: document.getElementById('tax-export-latest-downloads').textContent.trim(),
            historyRowsText: document.getElementById('tax-export-history-tbody').textContent.trim()
          };
        })()
        """
        completed = ws.call(
            "Runtime.evaluate",
            {"expression": js_complete_tax_pack, "awaitPromise": True, "returnByValue": True},
            msg_id=60,
        )["result"]["result"]["value"]
        assert completed["doneState"] == "done"
        assert "완료" in completed["doneTitle"]
        assert "세무증빙 ZIP 따로 다운로드" in completed["extraBtnsText"]
        assert "기장원장 CSV 따로 다운로드" in completed["extraBtnsText"]
        assert "ZIP 받기" in completed["historyRowsText"]
        assert "CSV 받기" in completed["historyRowsText"]
        assert "이스케이프디" in completed["historyRowsText"]

        # 1. Click '기장원장 CSV 따로 다운로드' button RIGHT INSIDE the completion modal (#upload-extra-actions)
        js_click_csv_in_popup = """
        (() => {
          const csvBtn = Array.from(document.querySelectorAll('#upload-extra-actions button'))
            .find((b) => b.textContent.includes('기장원장 CSV'));
          if (!csvBtn) return false;
          csvBtn.click();
          return true;
        })()
        """
        clicked_csv = ws.call(
            "Runtime.evaluate",
            {"expression": js_click_csv_in_popup, "returnByValue": True},
            msg_id=70,
        )["result"]["result"]["value"]
        assert clicked_csv is True

        csv_files = []
        dl_deadline = time.monotonic() + 8.0
        while time.monotonic() < dl_deadline:
            csv_files = [
                f for f in download_dir.iterdir()
                if f.is_file() and f.suffix.lower() == ".csv" and not f.name.endswith(".crdownload")
            ]
            if csv_files:
                break
            time.sleep(0.15)
        assert len(csv_files) == 1, f"Expected downloaded CSV file on disk, found: {list(download_dir.iterdir())}"
        assert "이스케이프디조명공방" in csv_files[0].read_bytes().decode("utf-8-sig")

        # Wait until completion popup settles to 'done', dismiss it, and click 'ZIP 받기' from history table!
        for seq in range(80, 105):
            st = ws.call(
                "Runtime.evaluate",
                {"expression": "uploadModalState", "returnByValue": True},
                msg_id=seq,
            )["result"]["result"]["value"]
            if st == "done":
                break
            time.sleep(0.15)

        js_dismiss_and_click_history_zip = """
        (() => {
          confirmUploadStatusModal();
          const zipBtn = Array.from(document.querySelectorAll('#tax-export-history-tbody button'))
            .find((b) => b.textContent.includes('ZIP 받기'));
          if (!zipBtn) return false;
          zipBtn.click();
          return true;
        })()
        """
        clicked_zip = ws.call(
            "Runtime.evaluate",
            {"expression": js_dismiss_and_click_history_zip, "returnByValue": True},
            msg_id=110,
        )["result"]["result"]["value"]
        assert clicked_zip is True

        zip_files = []
        dl_deadline2 = time.monotonic() + 8.0
        while time.monotonic() < dl_deadline2:
            zip_files = [
                f for f in download_dir.iterdir()
                if f.is_file() and f.suffix.lower() == ".zip" and not f.name.endswith(".crdownload")
            ]
            if zip_files:
                break
            time.sleep(0.15)
        assert len(zip_files) == 1, f"Expected downloaded ZIP file on disk, found: {list(download_dir.iterdir())}"
        with zipfile.ZipFile(zip_files[0], "r") as zf:
            assert "SoloLedger_기장원장_202611.csv" in zf.namelist()
    finally:
        if ws is not None:
            ws.close()
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()
        controller.stop(timeout=5.0)


@pytest.mark.parametrize(
    ("company_choice", "expected_status", "expected_name"),
    [
        ("corporate", 200, "디자인도하다"),
        ("personal", 200, "이스케이프디"),
        ("", 200, "디자인도하다"),
        ("invalid_entity", 400, ""),
    ],
)
def test_exhaustive_option_matrix_across_all_choices(
    company_choice: str,
    expected_status: int,
    expected_name: str,
) -> None:
    """Exhaustively test all multi-choice options: company selector, file_type, audit flags, quarters, and accounts."""
    with TestClient(app) as client:
        # 1. Company selection via query parameter AND header
        q = f"?company={company_choice}" if company_choice else ""
        r_sum = client.get(f"/api/v1/dashboard/summary{q}", headers=API_HEADERS)
        assert r_sum.status_code == expected_status
        if expected_status != 200:
            r_hdr = client.get(
                "/api/v1/dashboard/summary",
                headers={**API_HEADERS, "X-SoloLedger-Company": company_choice},
            )
            assert r_hdr.status_code == 400
            return

        assert r_sum.json()["company_name"] == expected_name
        eff_cid = "personal" if company_choice == "personal" else "corporate"
        headers = {**API_HEADERS, "X-SoloLedger-Company": eff_cid}

        # 2. Seed classified + excluded + unclassified rows to test every export option & download file_type
        _seed_company_tx(
            client,
            company_id=eff_cid,
            card_last4="4400",
            transacted_at="2026-08-10 12:00:00",
            merchant=f"{expected_name}_식당",
            amount=22000,
            account_code="811",
            memo="중식",
        )
        _seed_company_tx(
            client,
            company_id=eff_cid,
            card_last4="4400",
            transacted_at="2026-08-11 18:00:00",
            merchant=f"{expected_name}_가사",
            amount=11000,
            account_code="900",
            memo="사적사용",
        )

        # Test export option matrix: (force_reexport, run_pre_audit, strict_audit)
        for force_opt, audit_opt, strict_opt in (
            (False, True, False),
            (True, True, False),
            (True, False, False),
            (True, True, True),
        ):
            r_exp = client.post(
                "/api/v1/exports/tax-pack",
                json={
                    "year_month": "202608",
                    "force_reexport": force_opt,
                    "run_pre_audit": audit_opt,
                    "strict_audit": strict_opt,
                },
                headers=headers,
            )
            assert r_exp.status_code == 200, r_exp.text
            exp_id = r_exp.json()["export_id"]

        # Test strict_audit=True blocking when an unclassified 999 transaction exists
        _seed_company_tx(
            client,
            company_id=eff_cid,
            card_last4="4400",
            transacted_at="2026-08-25 19:00:00",
            merchant=f"{expected_name}_미분류가맹점",
            amount=33000,
            account_code="999",
            memo="",
        )
        r_strict_block = client.post(
            "/api/v1/exports/tax-pack",
            json={
                "year_month": "202608",
                "force_reexport": True,
                "run_pre_audit": True,
                "strict_audit": True,
            },
            headers=headers,
        )
        assert r_strict_block.status_code == 409

        # Test every file_type choice ('zip', 'csv', 'excluded_csv', invalid -> 400, missing export_id -> 404)
        for ftype in ("zip", "csv", "excluded_csv"):
            r_dl = client.get(
                f"/api/v1/exports/tax-pack/history/{exp_id}/download?file_type={ftype}",
                headers=headers,
            )
            assert r_dl.status_code == 200
            assert len(r_dl.content) > 0

        assert (
            client.get(
                f"/api/v1/exports/tax-pack/history/{exp_id}/download?file_type=unknown_fmt",
                headers=headers,
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/api/v1/exports/tax-pack/history/999999/download?file_type=zip",
                headers=headers,
            ).status_code
            == 404
        )

        # 3. Test quarter date ranges (Q1..Q4) & all 13 account_code filter options
        for q_start, q_end in (
            ("2026-01-01", "2026-03-31"),
            ("2026-04-01", "2026-06-30"),
            ("2026-07-01", "2026-09-30"),
            ("2026-10-01", "2026-12-31"),
        ):
            rq = client.get(
                f"/api/v1/dashboard/summary?start_date={q_start}&end_date={q_end}",
                headers=headers,
            )
            assert rq.status_code == 200

        for acc_code in ("ALL", *ACCOUNT_CODE_CATALOG.keys()):
            ra = client.get(
                f"/api/v1/dashboard/summary?start_date=2026-01-01&end_date=2026-12-31&account_code={acc_code}",
                headers=headers,
            )
            assert ra.status_code == 200


def test_checklist_verifier_rule_detects_unchecked_or_missing_test(tmp_path: Path) -> None:
    """Verify verify_feature_verification_checklist passes on current repo and catches unchecked or missing tests."""
    live_check = verify_feature_verification_checklist()
    assert live_check["passed"] is True, live_check["errors"]
    assert live_check["checked_count"] >= 15
    assert live_check["unchecked_count"] == 0

    full_report = verify_plan_traceability()
    assert full_report["passed"] is True, full_report["errors"]

    real_text = Path(live_check["path"]).read_text(encoding="utf-8")

    # 1. Unchecked '- [ ]' item must fail verification
    unchecked_doc = tmp_path / "UNCHECKED_PLAN.md"
    unchecked_doc.write_text(real_text.replace("- [x] **[CHK-EXP-01]**", "- [ ] **[CHK-EXP-01]**"), encoding="utf-8")
    res_unchecked = verify_feature_verification_checklist(checklist_path=unchecked_doc)
    assert res_unchecked["passed"] is False
    assert res_unchecked["unchecked_count"] == 1

    # 2. Reference to non-existent test function must fail verification
    missing_fn_doc = tmp_path / "MISSING_FN_PLAN.md"
    missing_fn_doc.write_text(
        real_text.replace(
            "tests/test_phase11_verification.py::test_tax_pack_separate_downloads_and_history_redownload",
            "tests/test_phase11_verification.py::test_non_existent_phantom_function",
        ),
        encoding="utf-8",
    )
    res_missing_fn = verify_feature_verification_checklist(checklist_path=missing_fn_doc)
    assert res_missing_fn["passed"] is False
    assert any("test_non_existent_phantom_function" in e for e in res_missing_fn["errors"])


@pytest.mark.parametrize("company_opt", ["corporate", "personal"])
@pytest.mark.parametrize("policy_opt", ["auto_offset", "exclude_900", "matched_only"])
@pytest.mark.parametrize("ym_opt", [None, "ALL", "202610"])
def test_negative_cancellation_auto_processing_option_matrix_and_webhooks(
    tmp_path: Path,
    monkeypatch,
    company_opt: str,
    policy_opt: str,
    ym_opt: str | None,
) -> None:
    """Verify every option combination of POST /api/v1/transactions/auto-process-cancellations & SMS/Push cancel."""
    corp_db = tmp_path / f"corp_{company_opt}_{policy_opt}_{ym_opt}.db"
    pers_db = tmp_path / f"pers_{company_opt}_{policy_opt}_{ym_opt}.db"
    arch_dir = tmp_path / f"arch_{company_opt}_{policy_opt}_{ym_opt}"
    monkeypatch.setenv("SOLOLEDGER_DB_PATH", str(corp_db))
    monkeypatch.setenv("SOLOLEDGER_PERSONAL_DB_PATH", str(pers_db))
    monkeypatch.setenv("SOLOLEDGER_ARCHIVE_DIR", str(arch_dir))

    init_db(str(corp_db))
    init_db(str(pers_db))
    target_db = pers_db if company_opt == "personal" else corp_db
    conn = get_connection(str(target_db))
    try:
        conn.executemany(
            "INSERT INTO merchants (biz_reg_no, merchant_name, tax_type_code, biz_status) VALUES (?, ?, ?, ?)",
            [
                ("1058765162", "쿠팡페이 주식회사", "GENERAL", "ACTIVE"),
                ("2018132195", "(주)신세계", "GENERAL", "ACTIVE"),
                ("8158101244", "십일번가 주식회사", "GENERAL", "ACTIVE"),
            ],
        )
        # 1) Classified positive +38,900 & unclassified negative -38,900 in 202610
        conn.execute(
            """
            INSERT INTO card_transactions (
                card_last4, transacted_at, raw_merchant_name, biz_reg_no,
                total_amount, supply_value, vat_amount, account_code, account_name,
                vat_deduction_type, counterparty_info, reconcile_status
            ) VALUES (
                '2949', '2026-10-02 16:55:00', '쿠팡 주식회사', '1058765162',
                38900, 35364, 3536, '830', '소모품비', 'DEDUCTIBLE', '싱크대 배수구 세트', 'HOMETAX_VERIFIED'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO card_transactions (
                card_last4, transacted_at, raw_merchant_name, biz_reg_no,
                total_amount, supply_value, vat_amount, account_code, account_name,
                vat_deduction_type, counterparty_info, reconcile_status
            ) VALUES (
                '2949', '2026-10-02 12:00:00', '쿠팡페이 주식회사', '1058765162',
                -38900, -35364, -3536, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
            )
            """
        )
        # 2) Unclassified 999 pair (+15,000 / -15,000) in 202610
        conn.execute(
            """
            INSERT INTO card_transactions (
                card_last4, transacted_at, raw_merchant_name, biz_reg_no,
                total_amount, supply_value, vat_amount, account_code, account_name,
                vat_deduction_type, counterparty_info, reconcile_status
            ) VALUES (
                '2949', '2026-10-18 12:25:00', '(주)신세계', '2018132195',
                15000, 13636, 1364, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO card_transactions (
                card_last4, transacted_at, raw_merchant_name, biz_reg_no,
                total_amount, supply_value, vat_amount, account_code, account_name,
                vat_deduction_type, counterparty_info, reconcile_status
            ) VALUES (
                '2949', '2026-10-18 12:00:00', '(주)신세계', '2018132195',
                -15000, -13636, -1364, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
            )
            """
        )
        # 3) Standalone negative row in 202609 (-9,900) to test year_month scoping
        conn.execute(
            """
            INSERT INTO card_transactions (
                card_last4, transacted_at, raw_merchant_name, biz_reg_no,
                total_amount, supply_value, vat_amount, account_code, account_name,
                vat_deduction_type, counterparty_info, reconcile_status
            ) VALUES (
                '7777', '2026-09-15 12:00:00', '십일번가 주식회사', '8158101244',
                -9900, -9000, -900, '999', '미분류', 'PENDING', NULL, 'HOMETAX_VERIFIED'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    headers = {**API_HEADERS, "X-SoloLedger-Company": company_opt}
    with TestClient(app) as client:
        # Invalid options must return 400
        bad_pol = client.post(
            "/api/v1/transactions/auto-process-cancellations",
            json={"unmatched_fallback_policy": "invalid_policy"},
            headers=headers,
        )
        assert bad_pol.status_code == 400
        bad_ym = client.post(
            "/api/v1/transactions/auto-process-cancellations",
            json={"year_month": "202699"},
            headers=headers,
        )
        assert bad_ym.status_code == 400

        # Valid option execution
        r_proc = client.post(
            "/api/v1/transactions/auto-process-cancellations",
            json={"unmatched_fallback_policy": policy_opt, "year_month": ym_opt},
            headers=headers,
        )
        assert r_proc.status_code == 200
        body = r_proc.json()
        assert body["status"] == "processed"
        assert body["unmatched_fallback_policy"] == policy_opt

        dash_sum = client.get(
            "/api/v1/dashboard/summary?year_month=202610&year=2026",
            headers=headers,
        ).json()
        assert dash_sum["negative_cancel_count"] == 2
        if policy_opt == "auto_offset":
            assert dash_sum["pending_action_count"] == 0
            assert dash_sum["recognized_expense_total"] == 0
        elif policy_opt == "exclude_900":
            assert dash_sum["pending_action_count"] == 0
            assert dash_sum["excluded_personal_count"] == 2
            assert dash_sum["excluded_personal_total"] == 0
        else:
            # matched_only resolves Coupang (-38,900) and leaves unclassified Shinsegae 999 pair
            assert body["skipped_matched_only_count"] >= 1
            assert dash_sum["pending_action_count"] == 2

        # Verify Dashboard HTML renders '취소차감' badge on negative rows
        dash_html = client.get(
            f"/dashboard/{company_opt}?start_date=2026-10-01&end_date=2026-10-31",
            headers=headers,
        ).text
        assert "취소차감" in dash_html

        # Verify real-time SMS approval followed by SMS full cancellation cancels both cleanly
        r_sms_approve = client.post(
            "/api/v1/webhooks/sms",
            json={
                "raw_message": "[Web발신] 우리(2949) 승인 45,000원 일시불 10/28 14:10 (주)쿠팡 승인번호:88112233",
                "received_at": "2026-10-28T14:10:00",
            },
            headers=headers,
        )
        assert r_sms_approve.status_code == 200
        orig_sms_id = r_sms_approve.json()["tx_id"]

        r_sms_cancel = client.post(
            "/api/v1/webhooks/sms",
            json={
                "raw_message": "[Web발신] 우리(2949) 승인취소 45,000원 일시불 10/28 14:12 (주)쿠팡 승인번호:88112233",
                "received_at": "2026-10-28T14:12:00",
            },
            headers=headers,
        )
        assert r_sms_cancel.status_code == 200
        assert r_sms_cancel.json()["canceled_original_tx_id"] == orig_sms_id

