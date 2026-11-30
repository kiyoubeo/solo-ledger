"""Unit and integration tests for Phase 6 & Mobile Dedicated Apps (Android APK + iOS Standalone PWA)."""

import base64
import io
import json
import zipfile

import httpx
import pytest

from sololedger.archiver import detect_receipt_mime_type
from sololedger.mobile_pwa import (
    build_pwa_icon_png,
    build_pwa_icon_svg,
    build_pwa_manifest_dict,
    build_pwa_service_worker_js,
    render_mobile_pwa_html,
)
from sololedger.ocr_engine import (
    parse_receipt_image_with_vision,
    process_and_link_receipt,
    sanitize_ocr_card_last4,
)


def test_mobile_auth_login_and_bearer_token_access(client, monkeypatch):
    """Verify POST /api/v1/auth/login issues a valid Bearer token accepted across endpoints."""
    monkeypatch.setenv("SOLOLEDGER_ADMIN_PASSWORD", "my-corp-pass-2026")
    monkeypatch.setenv("SOLOLEDGER_AUTH_REQUIRED", "1")

    # 1. Unauthenticated access to protected read endpoints is blocked when AUTH_REQUIRED=1
    dash_unauth = client.get("/dashboard", follow_redirects=False)
    assert dash_unauth.status_code == 303
    assert dash_unauth.headers["location"] == "/login"

    cfg_unauth = client.get("/api/v1/scraper/email-config")
    assert cfg_unauth.status_code == 401

    # 2. Invalid credential fails with 401
    bad_login = client.post(
        "/api/v1/auth/login",
        json={"credential": "wrong-password", "device_name": "Galaxy S24"},
    )
    assert bad_login.status_code == 401

    # 3. Valid admin password succeeds and returns signed sl1 Bearer token
    ok_login = client.post(
        "/api/v1/auth/login",
        json={"credential": "my-corp-pass-2026", "device_name": "Galaxy S24"},
    )
    assert ok_login.status_code == 200
    body = ok_login.json()
    assert body["status"] == "authenticated"
    assert body["token"].startswith("sl1.")
    assert "6534" in body["card_labels"]

    bearer_headers = {"Authorization": f"Bearer {body['token']}"}
    summary_res = client.get("/api/v1/dashboard/summary", headers=bearer_headers)
    assert summary_res.status_code == 200

    dash_auth = client.get("/dashboard", headers=bearer_headers)
    assert dash_auth.status_code == 200

    # 4. Web form login sets session cookie for browser access
    web_login = client.post(
        "/login",
        content="credential=my-corp-pass-2026",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert web_login.status_code == 303
    assert "sololedger_session=" in web_login.headers.get("set-cookie", "")


def test_woori_card_push_webhook_and_ad_filtering(client):
    """Verify Woori WON Card payment pushes record cleanly while ads/statements are ignored."""
    headers = {"X-API-Key": "test-secret-key"}

    # 1. Promotional push with KRW amount must be ignored, NOT recorded
    ad_res = client.post(
        "/api/v1/webhooks/push",
        headers=headers,
        json={
            "package_name": "com.wooricard.smartapp",
            "title": "[광고] 우리WON카드 특별 이벤트",
            "body": "지금 이벤트 응모 시 최대 30,000원 캐시백 혜택 증정! 수신거부 080-000-0000",
            "received_at": "2026-11-05T10:00:00",
        },
    )
    assert ad_res.status_code == 200
    assert ad_res.json()["status"] == "ignored"

    # 2. Monthly statement arrival push with KRW amount must also be ignored
    stmt_res = client.post(
        "/api/v1/webhooks/push",
        headers=headers,
        json={
            "package_name": "com.wooricard.smartapp",
            "title": "[우리카드] 이용대금명세서 안내",
            "body": "11월 결제예정금액 1,450,000원 명세서가 도착했습니다.",
            "received_at": "2026-11-05T10:05:00",
        },
    )
    assert stmt_res.status_code == 200
    assert stmt_res.json()["status"] == "ignored"

    # 3. Real Woori corporate card approval push records properly
    push_res = client.post(
        "/api/v1/webhooks/push",
        headers=headers,
        json={
            "package_name": "com.wooricard.smartapp",
            "title": "[우리카드] 승인알림",
            "body": "우리(6534)승인\n김*범님\n18,500원 일시불\n11/05 12:30\n스타벅스 여의도역점\n누적 420,000원",
            "received_at": "2026-11-05T12:30:05",
        },
    )
    assert push_res.status_code == 200
    recorded = push_res.json()
    assert recorded["status"] == "recorded"
    assert recorded["card_last4"] == "6534"
    assert recorded["merchant"] == "스타벅스 여의도역점"
    assert recorded["amount"] == 18500
    assert recorded["account_code"] == "811"

    # 4. Duplicate push delivery is idempotently skipped
    dup_res = client.post(
        "/api/v1/webhooks/push",
        headers=headers,
        json={
            "package_name": "com.wooricard.smartapp",
            "title": "[우리카드] 승인알림",
            "body": "우리(6534)승인\n김*범님\n18,500원 일시불\n11/05 12:30\n스타벅스 여의도역점\n누적 420,000원",
            "received_at": "2026-11-05T12:30:05",
        },
    )
    assert dup_res.status_code == 200
    assert dup_res.json()["status"] == "duplicate_skipped"

    # 5. Push without explicit card digits falls back to card_hint
    hint_res = client.post(
        "/api/v1/webhooks/push",
        headers=headers,
        json={
            "package_name": "com.wooricard.smartapp",
            "title": "우리WON카드 승인알림",
            "body": "일시불 9,900원 승인 11/05 15:10 교보문고 광화문점",
            "received_at": "2026-11-05T15:10:00",
            "card_hint": "6534",
        },
    )
    assert hint_res.status_code == 200
    assert hint_res.json()["card_last4"] == "6534"
    assert hint_res.json()["merchant"] == "교보문고 광화문점"


def test_remote_tax_pack_zip_and_csv_download(client):
    """Verify GET /api/v1/exports/tax-pack/{year_month}/download streams valid ZIP & CSV."""
    headers = {"X-API-Key": "test-secret-key"}

    sms_res = client.post(
        "/api/v1/webhooks/sms",
        headers=headers,
        json={
            "sender": "15889955",
            "raw_message": "[Web발신] 우리(6534) 승인 33,000원 일시불 11/05 13:00 다이소영등포점 승인번호:55443322",
            "received_at": "2026-11-05T13:00:00",
        },
    )
    assert sms_res.status_code == 200
    tx_id = sms_res.json()["tx_id"]

    # Generate electronic statement so an HTML receipt exists inside the ZIP
    stmt_res = client.post(
        f"/api/v1/transactions/{tx_id}/statement",
        headers=headers,
        json={"item_name": "사무용 건전지 및 케이블 정리함"},
    )
    assert stmt_res.status_code == 200

    # Verify HTML receipt file includes strict CSP sandbox header
    file_res = client.get(f"/api/v1/transactions/{tx_id}/receipt-file")
    assert file_res.status_code == 200
    assert "sandbox" in file_res.headers.get("content-security-policy", "")

    # Invalid year_month is rejected with 400
    bad_ym = client.get("/api/v1/exports/tax-pack/2026-11/download", headers=headers)
    assert bad_ym.status_code == 400

    # Download ZIP directly (auto-generates pack on demand)
    zip_res = client.get("/api/v1/exports/tax-pack/202611/download", headers=headers)
    assert zip_res.status_code == 200
    assert zip_res.headers["content-type"] == "application/zip"
    assert "attachment;" in zip_res.headers.get("content-disposition", "")

    with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
        names = zf.namelist()
        assert "SoloLedger_기장원장_202611.csv" in names
        assert any(n.startswith("receipts/") for n in names)
        csv_text = zf.read("SoloLedger_기장원장_202611.csv").decode("utf-8-sig")
        assert "다이소영등포점" in csv_text
        assert "사무용 건전지 및 케이블 정리함" in csv_text

    # Download standalone CSV
    csv_res = client.get("/api/v1/exports/tax-pack/202611/csv", headers=headers)
    assert csv_res.status_code == 200
    assert "다이소영등포점" in csv_res.content.decode("utf-8-sig")


def test_production_destructive_and_unc_guards(client, monkeypatch):
    """Verify reset-test, seed-demo, CLI reset/seed, and UNC NAS paths are blocked in production/prod."""
    import pytest

    from sololedger.api import _create_session_token
    from sololedger.cli import run_cli
    from sololedger.config import settings

    headers = {"X-API-Key": "test-secret-key"}
    for env_val in ("production", "prod"):
        monkeypatch.setenv("SOLOLEDGER_ENV", env_val)
        assert settings.is_production is True
        assert settings.is_test_mode is False
        assert settings.require_auth is True

        reset_res = client.post("/api/v1/system/reset-test", headers=headers)
        assert reset_res.status_code == 403

        seed_res = client.post("/api/v1/system/seed-demo", headers=headers, json={})
        assert seed_res.status_code == 403

        unc_res = client.post(
            "/api/v1/system/backup-nas",
            headers=headers,
            json={"nas_dir": r"\\198.51.100.99\share\exfil"},
        )
        assert unc_res.status_code == 400

        with pytest.raises(PermissionError):
            run_cli(["seed-demo"])

        with pytest.raises(PermissionError):
            run_cli(["reset-db"])

    # Verify desktop session bootstrap renders production dashboard without TEST MODE badge
    monkeypatch.setenv("SOLOLEDGER_ENV", "production")
    tok = _create_session_token()
    launch_res = client.get(f"/desktop-launch?token={tok}&next_path=/dashboard")
    assert launch_res.status_code == 200
    assert "TEST MODE" not in launch_res.text


def test_download_android_apk_endpoint(client, tmp_path, monkeypatch):
    """Verify GET /download/apk serves the compiled Android package when present."""
    from sololedger import api as api_mod

    fake_root = tmp_path / "repo"
    dist_dir = fake_root / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "SoloLedger-mobile.apk").write_bytes(b"PK\x03\x04FAKE-APK-BINARY")
    monkeypatch.setattr(api_mod, "PROJECT_ROOT", fake_root)

    res = client.get("/download/apk")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/vnd.android.package-archive"
    assert res.content.startswith(b"PK\x03\x04")


@pytest.mark.parametrize(
    "company_id,route_path,expected_title,expected_start_url",
    [
        ("corporate", "/mobile", "디자인도하다", "/mobile"),
        ("corporate", "/mobile/corporate", "디자인도하다", "/mobile"),
        ("personal", "/mobile/personal", "이스케이프디", "/mobile/personal"),
        ("personal", "/mobile?company=personal", "이스케이프디", "/mobile/personal"),
    ],
)
def test_ios_standalone_pwa_shell_manifest_icons_and_company_routes(
    client, company_id, route_path, expected_title, expected_start_url, monkeypatch
):
    """Verify iOS standalone PWA (/mobile, manifest, PNG/SVG icons, SW, login shell) across companies."""
    # Direct unit checks on mobile_pwa builders
    png_bytes = build_pwa_icon_png(192)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert "<svg" in build_pwa_icon_svg()
    assert "CACHE_NAME" in build_pwa_service_worker_js()
    manifest_dict = build_pwa_manifest_dict(company_id)
    assert manifest_dict["display"] == "standalone"
    assert manifest_dict["start_url"] == expected_start_url
    rendered_direct = render_mobile_pwa_html(initial_company_id=company_id, is_authenticated=True)
    assert expected_title in rendered_direct

    # HTTP route checks
    page_res = client.get(route_path)
    assert page_res.status_code == 200
    assert page_res.headers["x-sololedger-company"] == company_id
    html_text = page_res.text
    assert 'name="apple-mobile-web-app-capable" content="yes"' in html_text
    assert 'capture="environment"' in html_text
    assert "compressReceiptImageClientSide" in html_text
    assert "showProgress(" in html_text
    assert "showStatus(" in html_text
    assert "showError(" in html_text
    assert expected_title in html_text

    # Manifest, Service Worker, and iOS PNG / SVG icon endpoints
    m_res = client.get(f"/manifest.json?company={company_id}")
    assert m_res.status_code == 200
    assert "application/manifest+json" in m_res.headers["content-type"]
    m_json = m_res.json()
    assert m_json["start_url"] == expected_start_url

    sw_res = client.get("/sw.js")
    assert sw_res.status_code == 200
    assert "javascript" in sw_res.headers["content-type"]

    icon_png = client.get("/mobile-icon.png")
    assert icon_png.status_code == 200
    assert icon_png.headers["content-type"] == "image/png"
    assert icon_png.content.startswith(b"\x89PNG\r\n\x1a\n")

    icon_svg = client.get("/mobile-icon.svg")
    assert icon_svg.status_code == 200
    assert "image/svg+xml" in icon_svg.headers["content-type"]

    # When AUTH_REQUIRED=1 and unauthenticated, /mobile renders standalone login shell (200, not 303)
    # so iOS Safari 'Add to Home Screen' preserves start_url=/mobile without leaking ledger rows
    monkeypatch.setenv("SOLOLEDGER_AUTH_REQUIRED", "1")
    unauth_pwa = client.get(route_path, follow_redirects=False)
    assert unauth_pwa.status_code == 200
    assert "login-overlay" in unauth_pwa.text


@pytest.mark.parametrize(
    "file_name,magic_bytes,expected_mime,expect_renderable_image",
    [
        ("camera.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF-JPEG-RECEIPT", "image/jpeg", True),
        ("capture.png", b"\x89PNG\r\n\x1a\nPNG-RECEIPT-DATA", "image/png", True),
        ("receipt.webp", b"RIFF\x24\x00\x00\x00WEBPVP8 -RECEIPT", "image/webp", True),
        ("scan.gif", b"GIF89a-GIF-RECEIPT-DATA", "image/gif", True),
        ("iphone_photo.heic", b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heic-data", "image/heic", True),
        ("statement.pdf", b"%PDF-1.7\n%EOF-PDF-RECEIPT", "application/pdf", False),
    ],
)
@pytest.mark.asyncio
async def test_receipt_magic_mime_detection_vision_forwarding_and_file_serving(
    client, db_conn, tmp_path, file_name, magic_bytes, expected_mime, expect_renderable_image
):
    """Verify magic-byte MIME detection across JPEG/PNG/WEBP/GIF/HEIC/PDF in Vision OCR & file endpoints."""
    assert detect_receipt_mime_type(magic_bytes, file_name) == expected_mime
    assert sanitize_ocr_card_last4("5584-****-****-6534") == "6534"
    assert sanitize_ocr_card_last4("12*4") == "12*4"
    assert sanitize_ocr_card_last4("0000") is None

    captured_mimes = []

    def _vision_mock(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        inline = body["contents"][0]["parts"][1]["inline_data"]
        captured_mimes.append(inline["mime_type"])
        return httpx.Response(
            200,
            json={
                "biz_reg_no": "120-88-00767",
                "merchant_name": "스타벅스 여의도점",
                "approval_no": "77889900",
                "card_last4": "5584-****-****-6534",
                "transacted_at": "2026-11-15 12:30:00",
                "total_amount": 16500,
                "supply_value": 15000,
                "vat_amount": 1500,
                "line_items": [{"item": "아메리카노 외", "qty": 3, "price": 16500}],
                "confidence": 0.96,
            },
        )

    transport = httpx.MockTransport(_vision_mock)
    parsed = await parse_receipt_image_with_vision(
        magic_bytes, mime_type=expected_mime, api_key="mock-key", transport=transport
    )
    assert parsed.card_last4 == "5584-****-****-6534"
    assert captured_mimes[-1] == expected_mime

    cur = db_conn.cursor()
    outcome = await process_and_link_receipt(
        cur,
        file_bytes=magic_bytes + file_name.encode("utf-8"),
        original_file_name=file_name,
        source_channel="IOS_PWA",
        archive_dir=tmp_path / "archive",
        vision_transport=transport,
    )
    assert outcome["requires_manual_link"] is False
    assert outcome["detected_mime_type"] == expected_mime
    assert outcome["card_last4"] == "6534"
    db_conn.commit()

    # Also verify end-to-end API upload + receipt-file Content-Type & is_renderable_image
    headers = {"X-API-Key": "test-secret-key"}
    unique_payload = magic_bytes + b"-API-" + file_name.encode("utf-8")
    up_res = client.post(
        "/api/v1/receipts/upload",
        headers=headers,
        json={
            "file_name": file_name,
            "file_content_b64": base64.b64encode(unique_payload).decode("ascii"),
            "source_channel": "ANDROID_APP",
            "manual_merchant_name": "교보문고 광화문점",
            "manual_total_amount": 22000,
            "card_last4": "6534",
            "manual_account_code": "826",
            "manual_memo": "세무 실무 서적",
        },
    )
    assert up_res.status_code == 200
    up_body = up_res.json()
    assert up_body["status"] == "archived"
    tx_id = up_body["tx_id"]
    rec_id = up_body["receipt_id"]

    detail_res = client.get(f"/api/v1/transactions/{tx_id}/receipt", headers=headers)
    assert detail_res.status_code == 200
    assert detail_res.json()["is_renderable_image"] is expect_renderable_image

    file_res = client.get(f"/api/v1/transactions/{tx_id}/receipt-file", headers=headers)
    assert file_res.status_code == 200
    assert file_res.headers["content-type"] == expected_mime

    by_id_res = client.get(f"/api/v1/receipts/{rec_id}/file", headers=headers)
    assert by_id_res.status_code == 200
    assert by_id_res.headers["content-type"] == expected_mime


@pytest.mark.parametrize("company_id", ["corporate", "personal"])
@pytest.mark.parametrize("link_mode", ["MANUAL_NEW", "EXISTING_TX"])
def test_zero_krw_dummy_prevention_and_pending_receipt_linking_matrix(
    client, monkeypatch, company_id, link_mode
):
    """Verify standalone receipt upload without OCR key blocks 0-KRW dummy tx and links cleanly in all modes."""
    monkeypatch.setenv("GEMINI_API_KEY", "")
    headers = {
        "X-API-Key": "test-secret-key",
        "X-SoloLedger-Company": company_id,
    }
    other_company = "personal" if company_id == "corporate" else "corporate"
    other_headers = {
        "X-API-Key": "test-secret-key",
        "X-SoloLedger-Company": other_company,
    }

    # 1. Upload camera receipt with no OCR key and no manual amount -> MUST NOT create 0-KRW tx
    raw_photo = f"\xff\xd8\xff\xe0CAMERA-{company_id}-{link_mode}".encode("latin1")
    up_res = client.post(
        "/api/v1/receipts/upload",
        headers=headers,
        json={
            "file_name": "camera_receipt.jpg",
            "file_content_b64": base64.b64encode(raw_photo).decode("ascii"),
            "source_channel": "IOS_PWA",
        },
    )
    assert up_res.status_code == 200
    up_data = up_res.json()
    assert up_data["status"] == "pending_manual_link"
    assert up_data["requires_manual_link"] is True
    assert up_data["tx_id"] is None
    assert up_data["match_stage"] == "PENDING_MANUAL_LINK"
    receipt_id = up_data["receipt_id"]

    # Verify zero ledger transactions were created (0-KRW dummy blocked!)
    tx_list_before = client.get("/api/v1/transactions", headers=headers).json()
    assert tx_list_before["count"] == 0

    # Verify unlinked queue lists this receipt ONLY in active company (strict isolation)
    unlinked_here = client.get("/api/v1/receipts?unlinked_only=true", headers=headers).json()
    assert unlinked_here["count"] == 1
    assert unlinked_here["items"][0]["receipt_id"] == receipt_id

    unlinked_other = client.get(
        "/api/v1/receipts?unlinked_only=true", headers=other_headers
    ).json()
    assert unlinked_other["count"] == 0

    # Verify invalid manual link inputs (0 KRW or missing merchant) return 400
    bad_zero = client.post(
        f"/api/v1/receipts/{receipt_id}/link",
        headers=headers,
        json={"merchant_name": "테스트상점", "total_amount": 0},
    )
    assert bad_zero.status_code == 400

    missing_rec = client.post(
        "/api/v1/receipts/999999/link",
        headers=headers,
        json={"merchant_name": "테스트상점", "total_amount": 10000},
    )
    assert missing_rec.status_code == 404

    # 2. Link the pending receipt via the selected mode
    if link_mode == "EXISTING_TX":
        sms_res = client.post(
            "/api/v1/webhooks/sms",
            headers=headers,
            json={
                "sender": "15889955",
                "raw_message": (
                    "[Web발신] 우리(6534) 승인 27,500원 일시불 "
                    "11/20 14:10 스타벅스광화문점 승인번호:99887766"
                ),
                "received_at": "2026-11-20T14:10:00",
            },
        )
        assert sms_res.status_code == 200
        existing_tx_id = sms_res.json()["tx_id"]

        link_res = client.post(
            f"/api/v1/receipts/{receipt_id}/link",
            headers=headers,
            json={
                "tx_id": existing_tx_id,
                "account_code": "813",
                "counterparty_info": "거래처 박대표 미팅",
            },
        )
        assert link_res.status_code == 200
        linked = link_res.json()
        assert linked["tx_id"] == existing_tx_id
        assert linked["account_code"] == "813"
        assert linked["vat_deduction_type"] == "NON_DEDUCTIBLE"
    else:
        link_res = client.post(
            f"/api/v1/receipts/{receipt_id}/link",
            headers=headers,
            json={
                "merchant_name": "한샘인테리어자재",
                "total_amount": 55000,
                "transacted_at": "2026-11-20T15:30",
                "card_last4": "6534",
                "account_code": "501",
                "counterparty_info": "현장 목공 부자재",
            },
        )
        assert link_res.status_code == 200
        linked = link_res.json()
        assert linked["total_amount"] == 55000
        assert linked["account_code"] == "501"
        assert linked["card_last4"] == "6534"
        assert "55000" in linked["archived_file_name"]

    # Verify unlinked queue is now empty and archived file is served on the linked transaction
    unlinked_after = client.get("/api/v1/receipts?unlinked_only=true", headers=headers).json()
    assert unlinked_after["count"] == 0

    tx_file = client.get(
        f"/api/v1/transactions/{linked['tx_id']}/receipt-file",
        headers=headers,
    )
    assert tx_file.status_code == 200
    assert tx_file.headers["content-type"] == "image/jpeg"


@pytest.mark.asyncio
async def test_vision_api_http_failure_gracefully_archives_photo_without_500(db_conn, tmp_path):
    """Verify Gemini Vision 503/timeout error degrades safely to PENDING_MANUAL_LINK instead of HTTP 500."""
    failing_transport = httpx.MockTransport(
        lambda req: httpx.Response(503, json={"error": {"message": "Service unavailable"}})
    )
    cur = db_conn.cursor()
    res = await process_and_link_receipt(
        cur,
        file_bytes=b"\xff\xd8\xff\xe0VISION-503-PHOTO",
        original_file_name="camera_503.jpg",
        source_channel="ANDROID_APP",
        archive_dir=tmp_path / "archive",
        vision_transport=failing_transport,
    )
    assert res["requires_manual_link"] is True
    assert res["tx_id"] is None
    assert res["ocr_mode"] == "VISION_ERROR_FALLBACK"


def test_android_manifest_play_protect_fraud_policy_compliance():
    """Ensure AndroidManifest.xml omits restricted permissions hard-blocked by Korean Play Protect."""
    from sololedger.config import PROJECT_ROOT

    manifest_path = PROJECT_ROOT / "android" / "app" / "src" / "main" / "AndroidManifest.xml"
    assert manifest_path.exists()
    xml_text = manifest_path.read_text(encoding="utf-8")
    forbidden_permissions = (
        "BIND_NOTIFICATION_LISTENER_SERVICE",
        "BIND_ACCESSIBILITY_SERVICE",
        "RECEIVE_SMS",
        "READ_SMS",
    )
    for perm in forbidden_permissions:
        assert f'android:permission="android.permission.{perm}"' not in xml_text
        assert f'android:name="android.permission.{perm}"' not in xml_text
