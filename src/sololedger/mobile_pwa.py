"""Standalone Mobile App (iOS Home-Screen PWA & Cross-Platform Mobile Web) for SoloLedger.

Provides a native-like full-screen mobile app at `/mobile` (`/mobile/corporate`, `/mobile/personal`)
optimized for iPhone (Safari Home-Screen Standalone PWA without Apple Developer fee or Mac) and
Android browsers, featuring:
- 1-tap rear camera receipt capture (`capture="environment"`) + photo library/PDF picker
- Client-side Canvas EXIF-safe downscaling & JPEG compression (12MP~48MP -> <=1600px JPEG)
- Corporate ('디자인도하다') & Personal ('이스케이프디') workspace switcher (`X-SoloLedger-Company`)
- Safe pending receipt queue & manual confirmation/linking UI (blocks 0-KRW dummy transactions)
- Full ledger classification, electronic slip/statement viewer, and iOS Web Share tax-pack export
"""

import html
import json
import struct
import zlib
from typing import Any, Dict, Optional

from sololedger import __version__
from sololedger.config import COMPANY_PROFILES, normalize_company_id, settings


def build_pwa_icon_svg() -> str:
    """Return crisp scalable vector app icon for SoloLedger PWA."""
    return """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#1e3a8a"/>
      <stop offset="100%" stop-color="#0f766e"/>
    </linearGradient>
  </defs>
  <rect width="512" height="512" rx="112" fill="url(#bg)"/>
  <rect x="116" y="88" width="280" height="336" rx="28" fill="#ffffff"/>
  <rect x="152" y="142" width="140" height="22" rx="11" fill="#1e3a8a"/>
  <rect x="152" y="190" width="208" height="16" rx="8" fill="#94a3b8"/>
  <rect x="152" y="226" width="208" height="16" rx="8" fill="#94a3b8"/>
  <rect x="152" y="262" width="160" height="16" rx="8" fill="#94a3b8"/>
  <circle cx="348" cy="348" r="76" fill="#2563eb" stroke="#ffffff" stroke-width="14"/>
  <circle cx="348" cy="348" r="26" fill="#ffffff"/>
</svg>"""


def build_pwa_icon_png(size: int = 192) -> bytes:
    """Generate a dependency-free RGBA PNG app icon required by iOS `apple-touch-icon`."""
    dim = max(64, min(512, int(size)))
    rows = []
    radius = dim * 0.21
    cx_cam = dim * 0.68
    cy_cam = dim * 0.68
    r_cam_outer = dim * 0.16
    r_cam_inner = dim * 0.065
    doc_l, doc_r = int(dim * 0.23), int(dim * 0.77)
    doc_t, doc_b = int(dim * 0.18), int(dim * 0.82)

    for y in range(dim):
        row = bytearray([0])  # Filter type 0 (None)
        t = y / max(1, dim - 1)
        bg_r = int(30 * (1.0 - t) + 15 * t)
        bg_g = int(58 * (1.0 - t) + 118 * t)
        bg_b = int(138 * (1.0 - t) + 110 * t)
        for x in range(dim):
            # Rounded square mask
            dx = max(radius - x, 0.0, x - (dim - 1 - radius))
            dy = max(radius - y, 0.0, y - (dim - 1 - radius))
            if dx * dx + dy * dy > radius * radius:
                row.extend((0, 0, 0, 0))
                continue

            cdx = x - cx_cam
            cdy = y - cy_cam
            cdist2 = cdx * cdx + cdy * cdy
            if cdist2 <= r_cam_inner * r_cam_inner:
                row.extend((255, 255, 255, 255))
            elif cdist2 <= r_cam_outer * r_cam_outer:
                row.extend((37, 99, 235, 255))
            elif doc_l <= x <= doc_r and doc_t <= y <= doc_b:
                # Receipt lines
                rel_y = (y - doc_t) / max(1, doc_b - doc_t)
                in_margin = (doc_l + int(dim * 0.07)) <= x <= (doc_r - int(dim * 0.07))
                if in_margin and 0.15 <= rel_y <= 0.23:
                    row.extend((30, 58, 138, 255))
                elif in_margin and (
                    0.34 <= rel_y <= 0.39 or 0.47 <= rel_y <= 0.52 or 0.60 <= rel_y <= 0.65
                ):
                    row.extend((148, 163, 184, 255))
                else:
                    row.extend((255, 255, 255, 255))
            else:
                row.extend((bg_r, bg_g, bg_b, 255))
        rows.append(bytes(row))

    raw_data = b"".join(rows)

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", dim, dim, 8, 6, 0, 0, 0)
    compressed = zlib.compress(raw_data, level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def build_pwa_manifest_dict(company_id: str = "corporate") -> Dict[str, Any]:
    """Build W3C Web App Manifest for iOS Safari & Android Chrome standalone installation."""
    cid = normalize_company_id(company_id)
    prof = COMPANY_PROFILES[cid]
    start_url = "/mobile/personal" if cid == "personal" else "/mobile"
    short_title = "SoloLedger" if cid == "corporate" else "SoloLedger(개인)"
    return {
        "id": start_url,
        "name": f"SoloLedger 모바일 원장 — {prof['company_name']}",
        "short_name": short_title,
        "description": "아이폰·안드로이드 영수증 즉시 촬영(OCR), 원장 분류 및 세무사 증빙 패키지 앱",
        "start_url": start_url,
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0f172a",
        "theme_color": prof["accent_color"],
        "lang": "ko",
        "icons": [
            {
                "src": "/mobile-icon.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": "/mobile-icon.svg",
                "sizes": "512x512",
                "type": "image/svg+xml",
                "purpose": "any",
            },
        ],
    }


def build_pwa_service_worker_js() -> str:
    """Return minimal network-first Service Worker enabling standalone PWA mode."""
    return f"""// SoloLedger Mobile PWA Service Worker v{__version__}
const CACHE_NAME = 'sololedger-pwa-v{__version__}';
const APP_SHELL = ['/mobile', '/manifest.json', '/mobile-icon.png', '/mobile-icon.svg'];

self.addEventListener('install', (event) => {{
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL)).catch(() => {{}})
  );
}});

self.addEventListener('activate', (event) => {{
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
}});

self.addEventListener('fetch', (event) => {{
  if (event.request.method !== 'GET') return;
  const url = new URL(event.request.url);
  if (url.pathname.startsWith('/api/')) return;
  event.respondWith(
    fetch(event.request).catch(() => caches.match(event.request))
  );
}});
"""


def render_mobile_pwa_html(
    initial_company_id: str = "corporate",
    is_authenticated: bool = False,
    session_token: Optional[str] = None,
) -> str:
    """Render full-screen standalone mobile app HTML for iPhone (iOS PWA) & Android."""
    cid = normalize_company_id(initial_company_id)
    prof = COMPANY_PROFILES[cid]
    manifest_href = f"/manifest.json?company={cid}"
    boot_token = session_token if (is_authenticated and session_token) else ""
    require_auth_js = "true" if settings.require_auth else "false"
    is_auth_js = "true" if is_authenticated else "false"
    cloud_mode_js = "true" if settings.cloud_mode else "false"
    companies_json = json.dumps(COMPANY_PROFILES, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport"
        content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="SoloLedger" />
  <meta name="mobile-web-app-capable" content="yes" />
  <meta name="theme-color" content="{html.escape(prof['accent_color'])}" id="meta-theme-color" />
  <link rel="manifest" href="{html.escape(manifest_href)}" id="link-pwa-manifest" />
  <link rel="apple-touch-icon" href="/mobile-icon.png" />
  <link rel="icon" type="image/png" href="/mobile-icon.png" />
  <title>SoloLedger 모바일 — {html.escape(prof['company_name'])}</title>
  <style>
    :root {{
      --accent: {html.escape(prof['accent_color'])};
      --bg: #f1f5f9;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --safe-top: env(safe-area-inset-top, 0px);
      --safe-bottom: env(safe-area-inset-bottom, 0px);
    }}
    * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, 'Apple SD Gothic Neo', 'Malgun Gothic', sans-serif;
      background: var(--bg);
      color: var(--text);
      padding-top: calc(var(--safe-top) + 104px);
      padding-bottom: calc(var(--safe-bottom) + 78px);
      min-height: 100vh;
    }}
    .topbar {{
      position: fixed; top: 0; left: 0; right: 0; z-index: 40;
      background: #0f172a; color: #fff;
      padding: calc(var(--safe-top) + 10px) 14px 10px;
      box-shadow: 0 2px 10px rgba(15,23,42,0.18);
    }}
    .topbar-row {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; }}
    .brand-title {{
      font-size: 15px; font-weight: 800; letter-spacing: -0.3px;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .role-badge {{
      font-size: 10.5px; padding: 2px 7px; border-radius: 999px;
      background: rgba(255,255,255,0.15); color: #e2e8f0; font-weight: 600;
      white-space: nowrap; flex-shrink: 0;
    }}
    .company-seg {{
      display: grid; grid-template-columns: 1fr 1fr; gap: 6px;
      margin-top: 8px; background: #1e293b; padding: 4px; border-radius: 10px;
    }}
    .company-seg button {{
      border: none; border-radius: 7px; padding: 7px 6px; font-size: 12px; font-weight: 700;
      color: #cbd5e1; background: transparent; cursor: pointer; white-space: nowrap;
    }}
    .company-seg button.active-corp {{ background: #2563eb; color: #fff; }}
    .company-seg button.active-pers {{ background: #0f766e; color: #fff; }}
    .icon-btn {{
      border: 1px solid rgba(255,255,255,0.22); background: rgba(255,255,255,0.08);
      color: #fff; border-radius: 8px; padding: 5px 9px; font-size: 12px; font-weight: 600;
      cursor: pointer; white-space: nowrap; flex-shrink: 0;
    }}
    .container {{ max-width: 640px; margin: 0 auto; padding: 12px 14px 24px; }}
    .card {{
      background: var(--card); border-radius: 14px; padding: 15px;
      box-shadow: 0 1px 4px rgba(15,23,42,0.06); border: 1px solid var(--border);
      margin-bottom: 12px;
    }}
    .card h3 {{ margin: 0 0 8px; font-size: 15px; font-weight: 800; }}
    .sub {{ font-size: 12px; color: var(--muted); line-height: 1.45; }}
    .kpi-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px; }}
    .kpi {{
      background: #fff; border-radius: 12px; padding: 12px; border: 1px solid var(--border);
    }}
    .kpi .lbl {{ font-size: 11px; color: var(--muted); font-weight: 600; }}
    .kpi .val {{ font-size: 17px; font-weight: 800; margin-top: 4px; }}
    .btn {{
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      width: 100%; border: none; border-radius: 12px; padding: 13px 14px;
      font-size: 14px; font-weight: 800; cursor: pointer; color: #fff; background: var(--accent);
    }}
    .btn.secondary {{
      background: #fff; color: var(--text); border: 1.5px solid #cbd5e1; font-weight: 700;
    }}
    .btn.green {{ background: #15803d; color: #fff; }}
    .btn.amber {{ background: #b45309; color: #fff; }}
    .btn:disabled {{ opacity: 0.55; cursor: not-allowed; }}
    .chip-row {{
      display: flex; gap: 6px; overflow-x: auto; padding-bottom: 6px; margin-bottom: 8px;
      scrollbar-width: none;
    }}
    .chip-row::-webkit-scrollbar {{ display: none; }}
    .chip {{
      flex: 0 0 auto; border: 1px solid #cbd5e1; background: #fff; color: #334155;
      border-radius: 999px; padding: 6px 12px; font-size: 12px; font-weight: 700; cursor: pointer;
    }}
    .chip.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
    .field {{ margin-bottom: 10px; }}
    .field label {{ display: block; font-size: 12px; font-weight: 700; color: #334155; margin-bottom: 4px; }}
    .field input, .field select, .field textarea {{
      width: 100%; padding: 10px 12px; border: 1px solid #cbd5e1; border-radius: 10px;
      font-size: 14px; background: #fff; color: var(--text);
    }}
    .tx-item {{
      background: #fff; border: 1px solid var(--border); border-radius: 12px;
      padding: 12px 14px; margin-bottom: 8px; cursor: pointer;
    }}
    .tx-top {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }}
    .tx-merchant {{
      font-size: 14px; font-weight: 800; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }}
    .tx-amt {{ font-size: 15px; font-weight: 800; color: #1e3a8a; flex-shrink: 0; }}
    .tx-meta {{ display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); margin-top: 4px; }}
    .tx-acc {{ display: flex; justify-content: space-between; align-items: center; font-size: 12px; margin-top: 5px; }}
    .badge {{
      display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 11px; font-weight: 700;
    }}
    .badge.ok {{ background: #dcfce7; color: #166534; }}
    .badge.warn {{ background: #fef3c7; color: #92400e; }}
    .badge.err {{ background: #fee2e2; color: #991b1b; }}
    .badge.info {{ background: #dbeafe; color: #1e40af; }}
    .banner {{
      border-radius: 11px; padding: 11px 13px; margin-bottom: 10px; font-size: 13px; font-weight: 600;
      display: none; align-items: center; justify-content: space-between; gap: 8px;
    }}
    .banner.show {{ display: flex; }}
    .banner.progress {{ background: #eff6ff; color: #1e40af; border: 1px solid #93c5fd; }}
    .banner.success {{ background: #f0fdf4; color: #166534; border: 1px solid #86efac; }}
    .banner.error {{ background: #fef2f2; color: #991b1b; border: 1px solid #fca5a5; }}
    .bottom-nav {{
      position: fixed; bottom: 0; left: 0; right: 0; z-index: 40;
      background: #ffffff; border-top: 1px solid var(--border);
      padding: 6px 6px calc(var(--safe-bottom) + 6px);
      display: grid; grid-template-columns: repeat(5, 1fr);
    }}
    .nav-btn {{
      border: none; background: transparent; padding: 4px 2px; cursor: pointer;
      display: flex; flex-direction: column; align-items: center; gap: 2px;
      color: #64748b; font-size: 10px; font-weight: 700;
    }}
    .nav-btn .ico {{ font-size: 18px; line-height: 1.1; }}
    .nav-btn.active {{ color: var(--accent); font-weight: 800; }}
    .tab-pane {{ display: none; }}
    .tab-pane.active {{ display: block; }}
    .modal-backdrop {{
      position: fixed; inset: 0; z-index: 60; background: rgba(15,23,42,0.55);
      display: none; align-items: flex-end; justify-content: center;
    }}
    .modal-backdrop.open {{ display: flex; }}
    .sheet {{
      background: #fff; width: 100%; max-width: 640px; max-height: 90vh;
      border-radius: 20px 20px 0 0; padding: 16px 16px calc(var(--safe-bottom) + 18px);
      overflow-y: auto;
    }}
    .login-overlay {{
      position: fixed; inset: 0; z-index: 80; background: #0f172a; color: #fff;
      display: none; align-items: center; justify-content: center; padding: 20px;
    }}
    .login-overlay.open {{ display: flex; }}
    .login-box {{
      background: #ffffff; color: #0f172a; border-radius: 18px; padding: 24px;
      width: 100%; max-width: 380px; box-shadow: 0 20px 40px rgba(0,0,0,0.35);
    }}
    .spinner {{
      width: 15px; height: 15px; border: 2.5px solid #93c5fd; border-top-color: #1d4ed8;
      border-radius: 50%; animation: spin 0.8s linear infinite; flex-shrink: 0;
    }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
  </style>
</head>
<body>
  <!-- Hidden Native Camera & File Inputs -->
  <input type="file" id="mobile-camera-input" accept="image/*" capture="environment"
         style="display:none" onchange="handleCapturedFiles(this, 'CAMERA')" />
  <input type="file" id="mobile-gallery-input" accept="image/*,application/pdf,.heic,.heif" multiple
         style="display:none" onchange="handleCapturedFiles(this, 'GALLERY')" />
  <input type="file" id="modal-camera-input" accept="image/*" capture="environment"
         style="display:none" onchange="handleModalAttach(this)" />
  <input type="file" id="modal-file-input" accept="image/*,application/pdf,.heic,.heif"
         style="display:none" onchange="handleModalAttach(this)" />

  <!-- Standalone App Login Overlay (Preserves iOS PWA Start URL without External Redirect) -->
  <div id="login-overlay" class="login-overlay">
    <div class="login-box">
      <div style="font-size:28px; margin-bottom:6px;">📱 SoloLedger 모바일</div>
      <div style="font-size:13px; color:#64748b; margin-bottom:16px;">
        아이폰(홈화면 앱) · 안드로이드 통합 영수증 촬영 및 세무 원장<br/>
        관리자 비밀번호 또는 API 키로 1회 로그인하면 30일간 유지됩니다.
      </div>
      <div id="login-err" class="banner error" style="margin-bottom:12px;"></div>
      <form onsubmit="submitMobileLogin(event)">
        <div class="field">
          <label>관리자 비밀번호 또는 SOLOLEDGER_API_KEY</label>
          <input type="password" id="login-credential" placeholder="비밀번호 입력" required />
        </div>
        <button type="submit" class="btn" id="btn-login-submit">🔐 로그인 및 기기 인증</button>
      </form>
      <div style="margin-top:14px; padding-top:12px; border-top:1px solid #e2e8f0; font-size:12px; color:#475569;">
        💡 <b>아이폰 전용 앱 설치법</b>: Safari 하단 <b>[공유 ⬆️] → [홈 화면에 추가]</b>를 누르면
        주소창 없는 풀스크린 앱으로 바로 설치됩니다.
      </div>
    </div>
  </div>

  <!-- Top Bar with Corporate / Personal Switcher -->
  <header class="topbar">
    <div class="topbar-row">
      <div style="display:flex; align-items:center; gap:6px; min-width:0;">
        <span class="brand-title" id="top-brand-title">SoloLedger · {html.escape(prof['company_name'])}</span>
        <span class="role-badge">{'☁️ Cloud' if settings.cloud_mode else '🛠️ PC'}</span>
      </div>
      <button class="icon-btn" onclick="refreshAllData(true)">새로고침</button>
    </div>
    <div class="company-seg" role="tablist" aria-label="사업자 전환">
      <button id="seg-btn-corporate" onclick="switchMobileCompany('corporate')"
              class="{'active-corp' if cid == 'corporate' else ''}">
        🏢 법인 · 디자인도하다
      </button>
      <button id="seg-btn-personal" onclick="switchMobileCompany('personal')"
              class="{'active-pers' if cid == 'personal' else ''}">
        🧑 개인 · 이스케이프디
      </button>
    </div>
  </header>

  <main class="container">
    <!-- Live Progress & Completion Feedback Banners -->
    <div id="progress-banner" class="banner progress">
      <div style="display:flex; align-items:center; gap:8px;">
        <div class="spinner"></div>
        <span id="progress-text">처리 중...</span>
      </div>
    </div>
    <div id="status-banner" class="banner success" onclick="this.classList.remove('show')">
      <span id="status-text"></span>
      <span>✕</span>
    </div>
    <div id="error-banner" class="banner error" onclick="this.classList.remove('show')">
      <span id="error-text"></span>
      <span>✕</span>
    </div>

    <!-- iOS Install Hint Banner (Auto-shown on iPhone Safari when not yet added to Home Screen) -->
    <div id="ios-install-hint" class="card" style="display:none; background:#eff6ff; border-color:#93c5fd;">
      <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
        <div style="font-size:12px; color:#1e3a8a; line-height:1.45;">
          📲 <b>아이폰 홈화면 전용 앱으로 설치하세요!</b><br/>
          하단 Safari <b>[공유 ⬆️] → [홈 화면에 추가]</b>를 누르면 네이티브 전용 앱처럼 전체화면으로 즉시 실행됩니다.
        </div>
        <button onclick="dismissIosHint()" style="border:none;background:none;font-size:15px;color:#1e3a8a;">✕</button>
      </div>
    </div>

    <!-- TAB 1: HOME -->
    <section id="tab-home" class="tab-pane active">
      <div id="home-period-chips" class="chip-row"></div>
      <div id="home-quarter-chips" class="chip-row"></div>

      <div class="kpi-grid">
        <div class="kpi">
          <div class="lbl" id="kpi-lbl-total">총 지출</div>
          <div class="val" id="kpi-val-total" style="color:#1e3a8a;">0원</div>
        </div>
        <div class="kpi">
          <div class="lbl">공제 가능 부가세</div>
          <div class="val" id="kpi-val-vat" style="color:#15803d;">0원</div>
        </div>
        <div class="kpi">
          <div class="lbl">불공제 합계</div>
          <div class="val" id="kpi-val-nonded" style="color:#b45309;">0원</div>
        </div>
        <div class="kpi" onclick="jumpToPendingLedger()" style="cursor:pointer;">
          <div class="lbl">미분류 · 소명 필요 (터치)</div>
          <div class="val" id="kpi-val-pending" style="color:#b91c1c;">0건</div>
        </div>
      </div>

      <div class="card" style="padding:14px;">
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
          <button class="btn" onclick="triggerRearCamera()">📷 영수증 즉시 촬영</button>
          <button class="btn green" onclick="selectTab('export')">📦 세무사 제출</button>
        </div>
        <div id="home-pending-receipt-alert" style="display:none; margin-top:10px;">
          <button class="btn amber" onclick="selectTab('capture')" id="btn-jump-unlinked">
            ⏳ 수동 확인 대기 중인 촬영 영수증 보기
          </button>
        </div>
      </div>

      <div class="card" id="vehicle-card">
        <div style="display:flex; justify-content:space-between; font-size:13px; font-weight:800; margin-bottom:6px;">
          <span id="veh-title">🚗 업무용승용차 연간 한도</span>
          <span id="veh-pct">0%</span>
        </div>
        <div style="height:8px; background:#e2e8f0; border-radius:999px; overflow:hidden;">
          <div id="veh-bar" style="height:100%; width:0%; background:#2563eb;"></div>
        </div>
        <div class="sub" id="veh-desc" style="margin-top:6px;"></div>
      </div>

      <div class="card">
        <h3>💳 카드별 지출 · 증빙 현황</h3>
        <div id="home-card-list" class="sub">불러오는 중...</div>
      </div>
    </section>

    <!-- TAB 2: CAPTURE & UPLOAD -->
    <section id="tab-capture" class="tab-pane">
      <div class="card">
        <h3>📷 휴대폰 카메라 영수증 즉시 촬영 · 등록</h3>
        <p class="sub" style="margin:0 0 12px;">
          아이폰·안드로이드 고화질 사진(HEIC/JPEG/PNG)을 자동으로 방향 보정 및 고선명 압축(최대 1600px JPEG)한 뒤
          Vision OCR 분석 및 기존 카드 전표 매칭을 수행합니다.
        </p>

        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:10px;">
          <div class="field" style="margin-bottom:0;">
            <label>결제 카드 (선택)</label>
            <select id="capture-card-hint">
              <option value="">자동 감지 (영수증/전표 매칭)</option>
            </select>
          </div>
          <div class="field" style="margin-bottom:0;">
            <label>사전 품목·참석자 메모 (선택)</label>
            <input type="text" id="capture-pre-memo" placeholder="예: 김대표 미팅 / 자재" />
          </div>
        </div>

        <button class="btn" style="margin-bottom:8px; padding:15px;" onclick="triggerRearCamera()">
          📷 후면 카메라로 영수증 바로 찍기
        </button>
        <button class="btn secondary" onclick="triggerGalleryPicker()">
          🖼️ 사진첩 · 파일(PDF/캡처본) 다중 선택
        </button>
      </div>

      <!-- Pending Manual Link Queue (0-KRW Dummy Prevention) -->
      <div class="card" id="pending-receipts-card" style="display:none; border-color:#f59e0b; background:#fffbeb;">
        <h3 style="color:#92400e;">⏳ 수동 금액 입력 · 전표 연결 대기 영수증</h3>
        <p class="sub" style="color:#92400e; margin:0 0 10px;">
          AI OCR 키 미설정 또는 금액 미인식 시 <b>0원 가짜 전표를 자동 생성하지 않고</b>
          사진 원본만 안전하게 보관했습니다.
          아래에서 금액·상호를 입력하거나 기존 카드 전표에 바로 연결해 주세요.
        </p>
        <div id="pending-receipts-list"></div>
      </div>

      <div class="card" id="last-capture-result" style="display:none; background:#f0fdf4; border-color:#86efac;">
        <h3 style="color:#166534;">✅ 최근 영수증 처리 결과</h3>
        <div id="last-capture-body" style="font-size:13px; color:#166534; line-height:1.5;"></div>
      </div>
    </section>

    <!-- TAB 3: LEDGER -->
    <section id="tab-ledger" class="tab-pane">
      <div class="field">
        <input type="search" id="ledger-search" placeholder="가맹점 · 적요 · 참석자 · 금액 검색"
               oninput="renderLedgerList()" />
      </div>
      <div class="chip-row" id="ledger-filter-chips">
        <button class="chip active" data-filter="ALL" onclick="setLedgerFilter('ALL')">전체</button>
        <button class="chip" data-filter="NEEDS_ATTENTION"
                onclick="setLedgerFilter('NEEDS_ATTENTION')">⚠️ 미분류·소명필요</button>
        <button class="chip" data-filter="DINING" onclick="setLedgerFilter('DINING')">🍽️ 식대·접대비</button>
        <button class="chip" data-filter="VEHICLE" onclick="setLedgerFilter('VEHICLE')">🚗 차량유지비</button>
        <button class="chip" data-filter="EXCLUDED" onclick="setLedgerFilter('EXCLUDED')">🚫 경비제외</button>
      </div>
      <div id="ledger-list-wrap"></div>
    </section>

    <!-- TAB 4: TAX EXPORT -->
    <section id="tab-export" class="tab-pane">
      <div class="card">
        <h3>📦 세무사 제출용 ZIP + CSV 즉시 생성 · 공유</h3>
        <p class="sub" style="margin:0 0 10px;">
          표준 기장원장(CSV)과 정규화된 영수증·거래명세서 전체를 묶어 생성한 뒤,
          아이폰·안드로이드 공유 시트(카카오톡·메일·파일 저장)로 바로 전달합니다.
        </p>
        <div id="export-month-chips" class="chip-row"></div>
        <div class="field">
          <label>귀속 연월 (YYYYMM)</label>
          <input type="text" id="export-ym-input" inputmode="numeric" maxlength="6" placeholder="예: 202611" />
        </div>
        <label style="display:flex; align-items:center; gap:8px; font-size:13px; font-weight:700; margin-bottom:12px;">
          <input type="checkbox" id="export-force-chk" checked style="width:18px; height:18px;" />
          해당 월 전체 전표 빠짐없이 재포함 (권장)
        </label>
        <button class="btn green" style="margin-bottom:8px;" onclick="runMobileTaxExport()">
          📦 세무증빙 패키지 생성하기
        </button>
        <div id="export-download-actions"
             style="display:none; margin-top:10px; padding-top:10px; border-top:1px solid #e2e8f0;"></div>
      </div>

      <div class="card">
        <h3>🗂️ 이전 생성 이력 재다운로드</h3>
        <div id="export-history-list" class="sub">불러오는 중...</div>
      </div>
    </section>

    <!-- TAB 5: SETTINGS & INSTALL -->
    <section id="tab-settings" class="tab-pane">
      <div class="card">
        <h3>📲 전용 모바일 앱 설치 · 기기 안내</h3>
        <div style="font-size:13px; line-height:1.6; color:#334155;">
          <p style="margin:0 0 8px;">
            <b>🍎 iPhone (iOS 전용 홈화면 앱)</b><br/>
            Safari로 현재 주소 접속 → 하단 <b>[공유 ⬆️] → [홈 화면에 추가]</b> 터치 →
            바탕화면 <b>SoloLedger</b> 아이콘으로 풀스크린 실행 (Apple 유료 개발자 계정 불필요)
          </p>
          <p style="margin:0 0 10px;">
            <b>🤖 Android 전용 앱 설치 (2가지 방식 모두 지원)</b><br/>
            ① <b>Chrome 앱 즉시 설치(권장)</b>: 보안 경고 없이 1초 만에 홈화면 풀스크린 앱으로 설치<br/>
            ② <b>네이티브 APK 설치</b>: Play 프로텍트 민감권한 차단 제거 완료본 (알 수 없는 앱 검사 시
            <code>세부정보 더보기 → 무시하고 설치</code> 선택)
          </p>
        </div>
        <button id="btn-chrome-pwa-install" class="btn" style="display:none; margin-bottom:8px;"
                onclick="promptChromePwaInstall()">
          📲 Android Chrome 전용 앱 1초 설치 (보안경고 없음)
        </button>
        <button class="btn secondary" style="margin-bottom:8px;" onclick="downloadAndroidApk()">
          🤖 Android 네이티브 앱 (.apk) 다운로드
        </button>
        <button class="btn secondary" onclick="openDesktopDashboard()">
          🖥️ 전체 웹 대시보드 화면 열기
        </button>
      </div>

      <div class="card">
        <h3>⚡ 원격 자동화 도구</h3>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
          <button class="btn secondary" onclick="triggerEmailSync()">📧 이메일 명세서 스캔</button>
          <button class="btn secondary" onclick="reapplyTaxRulesMobile()">🧠 스마트 자동분류</button>
        </div>
        <button class="btn secondary" style="margin-top:10px; color:#b91c1c; border-color:#fca5a5;"
                onclick="logoutMobile()">
          🔓 기기 로그아웃
        </button>
      </div>
    </section>
  </main>

  <!-- Bottom Tab Navigation -->
  <nav class="bottom-nav" role="navigation" aria-label="하단 메뉴">
    <button class="nav-btn active" data-tab="home" onclick="selectTab('home')">
      <span class="ico">📊</span><span>홈·요약</span>
    </button>
    <button class="nav-btn" data-tab="capture" onclick="selectTab('capture')">
      <span class="ico">📷</span><span>영수증·촬영</span>
    </button>
    <button class="nav-btn" data-tab="ledger" onclick="selectTab('ledger')">
      <span class="ico">🧾</span><span>원장·명세서</span>
    </button>
    <button class="nav-btn" data-tab="export" onclick="selectTab('export')">
      <span class="ico">📦</span><span>세무사제출</span>
    </button>
    <button class="nav-btn" data-tab="settings" onclick="selectTab('settings')">
      <span class="ico">⚙️</span><span>앱·설정</span>
    </button>
  </nav>

  <!-- Transaction Detail & Receipt Camera Attach Sheet -->
  <div id="tx-sheet-backdrop" class="modal-backdrop" onclick="if(event.target===this)closeTxSheet()">
    <div class="sheet">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
        <strong id="sheet-title" style="font-size:16px;">전표 상세</strong>
        <button class="chip" onclick="closeTxSheet()">닫기 ✕</button>
      </div>
      <div id="sheet-slip-box" class="card" style="background:#f8fafc; font-size:13px;"></div>
      <div id="sheet-img-wrap" style="margin-bottom:10px;"></div>
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:12px;">
        <button class="btn secondary" onclick="document.getElementById('modal-camera-input').click()">
          📷 영수증 촬영 첨부
        </button>
        <button class="btn secondary" onclick="document.getElementById('modal-file-input').click()">
          📎 사진 · PDF 첨부
        </button>
      </div>
      <div class="field">
        <label>회계 계정과목</label>
        <select id="sheet-account-select">
          <option value="501">501 원재료비 (공제)</option>
          <option value="511">511 외주용역비 (공제)</option>
          <option value="811">811 복리후생비 (식대·음료 공제)</option>
          <option value="812">812 여비교통비 (불공제)</option>
          <option value="813">813 기업업무추진비 (접대·참석자필수)</option>
          <option value="821">821 보험료 (면세)</option>
          <option value="822">822 차량유지비 (불공제·1500만 한도)</option>
          <option value="826">826 도서인쇄비 (공제)</option>
          <option value="830">830 소모품비 (사무·전산용품 공제)</option>
          <option value="831">831 지급수수료 (SaaS·수수료)</option>
          <option value="212">212 비품 (자산)</option>
          <option value="900">900 경비제외 (가지급금/가사경비)</option>
          <option value="999">999 가계정 (미분류)</option>
        </select>
      </div>
      <div class="field">
        <label>적요 · 참석자 · 품목명</label>
        <input type="text" id="sheet-memo-input" placeholder="예: 거래처 김철수 대표 미팅 / 무선마우스" />
      </div>
      <label style="display:flex; align-items:center; gap:7px; font-size:12px; margin-bottom:12px;">
        <input type="checkbox" id="sheet-apply-same" checked />
        동일 가맹점 미분류 전표에도 계정과목 자동 적용
      </label>
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
        <button class="btn" onclick="saveTxSheet(false)">💾 분류·적요 저장</button>
        <button class="btn green" onclick="saveTxSheet(true)">📄 명세서까지 발급</button>
      </div>
    </div>
  </div>

  <!-- Pending Receipt Manual Link Sheet -->
  <div id="link-sheet-backdrop" class="modal-backdrop" onclick="if(event.target===this)closeLinkSheet()">
    <div class="sheet">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
        <strong id="link-sheet-title" style="font-size:16px;">영수증 수동 확정 · 전표 연결</strong>
        <button class="chip" onclick="closeLinkSheet()">닫기 ✕</button>
      </div>
      <div id="link-sheet-preview" style="margin-bottom:10px;"></div>
      <div class="field">
        <label>연결 방식 선택</label>
        <select id="link-mode-select" onchange="toggleLinkModeFields()">
          <option value="MANUAL">직접 가맹점·금액 입력하여 전표 확정 (신규/자동대사)</option>
          <option value="EXISTING">기존 카드 승인 전표에서 선택하여 첨부</option>
        </select>
      </div>
      <div id="link-existing-box" style="display:none;">
        <div class="field">
          <label>연결할 기존 카드 전표</label>
          <select id="link-existing-tx-select"></select>
        </div>
      </div>
      <div id="link-manual-box">
        <div class="field">
          <label>가맹점명 (필수)</label>
          <input type="text" id="link-merchant-input" placeholder="예: 스타벅스 역삼점 / 이마트" />
        </div>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
          <div class="field">
            <label>결제 합계금액 (원, 필수)</label>
            <input type="number" id="link-amount-input" inputmode="numeric" min="1" placeholder="예: 15000" />
          </div>
          <div class="field">
            <label>결제 카드 뒷 4자리</label>
            <input type="text" id="link-card-input" maxlength="4" placeholder="예: 6534" />
          </div>
        </div>
        <div class="field">
          <label>거래일시 (비우면 현재 시각)</label>
          <input type="datetime-local" id="link-dt-input" />
        </div>
      </div>
      <div class="field">
        <label>계정과목</label>
        <select id="link-account-select">
          <option value="">가맹점 규칙으로 자동 분류</option>
          <option value="811">811 복리후생비</option>
          <option value="813">813 기업업무추진비 (접대)</option>
          <option value="830">830 소모품비</option>
          <option value="501">501 원재료비</option>
          <option value="511">511 외주용역비</option>
          <option value="822">822 차량유지비</option>
          <option value="812">812 여비교통비</option>
          <option value="826">826 도서인쇄비</option>
          <option value="831">831 지급수수료</option>
          <option value="212">212 비품</option>
          <option value="900">900 경비제외</option>
        </select>
      </div>
      <div class="field">
        <label>품목 · 참석자 메모</label>
        <input type="text" id="link-memo-input" placeholder="예: 현장 자재 구매 / 김대표 미팅" />
      </div>
      <button class="btn" onclick="submitPendingReceiptLink()">✅ 영수증 전표 확정하기</button>
    </div>
  </div>

  <script>
    const COMPANIES = {companies_json};
    const REQUIRE_AUTH = {require_auth_js};
    const CLOUD_MODE = {cloud_mode_js};
    let activeCompany = localStorage.getItem('sololedger_mobile_company') || '{cid}';
    if ('{cid}' === 'personal' || window.location.pathname.endsWith('/personal')) {{
      activeCompany = 'personal';
    }} else if (window.location.pathname.endsWith('/corporate')) {{
      activeCompany = 'corporate';
    }}
    let authToken = '{html.escape(boot_token)}' || localStorage.getItem('sololedger_mobile_token') || '';
    if ('{html.escape(boot_token)}') {{
      localStorage.setItem('sololedger_mobile_token', '{html.escape(boot_token)}');
    }}
    let selectedYm = 'ALL';
    let selectedCard = 'ALL';
    let ledgerFilter = 'ALL';
    let summaryData = null;
    let unlinkedReceipts = [];
    let activeSheetTxId = null;
    let activeLinkReceiptId = null;

    if ('serviceWorker' in navigator) {{
      navigator.serviceWorker.register('/sw.js').catch(() => {{}});
    }}

    function checkIosInstallBanner() {{
      const ua = window.navigator.userAgent || '';
      const isIos = /iPhone|iPad|iPod/i.test(ua);
      const isStandalone = (
        window.navigator.standalone === true ||
        window.matchMedia('(display-mode: standalone)').matches
      );
      if (isIos && !isStandalone && !localStorage.getItem('sololedger_hide_ios_hint')) {{
        document.getElementById('ios-install-hint').style.display = 'block';
      }}
    }}
    function dismissIosHint() {{
      localStorage.setItem('sololedger_hide_ios_hint', '1');
      document.getElementById('ios-install-hint').style.display = 'none';
    }}

    function formatKrw(n) {{
      return Number(n || 0).toLocaleString('ko-KR') + '원';
    }}
    function esc(s) {{
      return String(s == null ? '' : s)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;')
        .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }}

    function showProgress(msg) {{
      document.getElementById('progress-text').textContent = msg || '처리 중...';
      document.getElementById('progress-banner').classList.add('show');
      document.getElementById('error-banner').classList.remove('show');
    }}
    function hideProgress() {{
      document.getElementById('progress-banner').classList.remove('show');
    }}
    function showStatus(msg) {{
      hideProgress();
      document.getElementById('status-text').textContent = msg;
      document.getElementById('status-banner').classList.add('show');
    }}
    function showError(msg) {{
      hideProgress();
      document.getElementById('error-text').textContent = msg;
      document.getElementById('error-banner').classList.add('show');
    }}

    function buildHeaders(isJson = true) {{
      const h = {{ 'X-SoloLedger-Company': activeCompany }};
      if (isJson) h['Content-Type'] = 'application/json';
      if (authToken) {{
        h['Authorization'] = 'Bearer ' + authToken;
        h['X-API-Key'] = authToken;
      }}
      return h;
    }}

    async function apiFetch(path, opts = {{}}) {{
      const res = await fetch(path, {{
        ...opts,
        headers: {{ ...buildHeaders(opts.body !== undefined), ...(opts.headers || {{}}) }}
      }});
      if (res.status === 401) {{
        document.getElementById('login-overlay').classList.add('open');
        throw new Error('로그인이 필요합니다.');
      }}
      return res;
    }}

    async function submitMobileLogin(ev) {{
      ev.preventDefault();
      const cred = document.getElementById('login-credential').value.trim();
      const errEl = document.getElementById('login-err');
      errEl.classList.remove('show');
      if (!cred) return;
      const btn = document.getElementById('btn-login-submit');
      btn.disabled = true;
      try {{
        const res = await fetch('/api/v1/auth/login', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json', 'X-SoloLedger-Company': activeCompany }},
          body: JSON.stringify({{ credential: cred, device_name: navigator.platform || 'MobilePWA' }})
        }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) throw new Error(data.detail || '인증 실패');
        authToken = data.token || cred;
        localStorage.setItem('sololedger_mobile_token', authToken);
        // Also set cookie for <img> / download links
        await fetch('/login', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/x-www-form-urlencoded' }},
          body: 'credential=' + encodeURIComponent(cred)
        }}).catch(() => {{}});
        document.getElementById('login-overlay').classList.remove('open');
        showStatus('로그인 완료! ' + COMPANIES[activeCompany].company_name + ' 원장을 불러옵니다.');
        await refreshAllData(false);
      }} catch (err) {{
        errEl.textContent = err.message || String(err);
        errEl.classList.add('show');
      }} finally {{
        btn.disabled = false;
      }}
    }}

    function logoutMobile() {{
      authToken = '';
      localStorage.removeItem('sololedger_mobile_token');
      document.getElementById('login-overlay').classList.add('open');
    }}

    function applyCompanyTheme() {{
      const p = COMPANIES[activeCompany] || COMPANIES.corporate;
      document.documentElement.style.setProperty('--accent', p.accent_color);
      document.getElementById('meta-theme-color').setAttribute('content', p.accent_color);
      document.getElementById('link-pwa-manifest').setAttribute('href', '/manifest.json?company=' + activeCompany);
      document.getElementById('top-brand-title').textContent = 'SoloLedger · ' + p.company_name;
      document.title = 'SoloLedger 모바일 — ' + p.company_name;
      document.getElementById('seg-btn-corporate').className = activeCompany === 'corporate' ? 'active-corp' : '';
      document.getElementById('seg-btn-personal').className = activeCompany === 'personal' ? 'active-pers' : '';
    }}

    async function switchMobileCompany(cid) {{
      if (cid === activeCompany) return;
      activeCompany = cid;
      localStorage.setItem('sololedger_mobile_company', cid);
      selectedYm = 'ALL';
      selectedCard = 'ALL';
      applyCompanyTheme();
      const targetUrl = cid === 'personal' ? '/mobile/personal' : '/mobile/corporate';
      window.history.replaceState({{}}, '', targetUrl);
      showProgress('[' + COMPANIES[cid].company_name + '] 원장으로 전환 중...');
      await refreshAllData(true, '[' + COMPANIES[cid].company_name + '] 원장 전환 완료');
    }}

    function selectTab(tab) {{
      document.querySelectorAll('.tab-pane').forEach(el => el.classList.remove('active'));
      document.querySelectorAll('.nav-btn').forEach(el => el.classList.toggle('active', el.dataset.tab === tab));
      const pane = document.getElementById('tab-' + tab);
      if (pane) pane.classList.add('active');
      if (tab === 'export') loadExportHistory();
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }}

    function jumpToPendingLedger() {{
      setLedgerFilter('NEEDS_ATTENTION');
      selectTab('ledger');
    }}

    function triggerRearCamera() {{
      document.getElementById('mobile-camera-input').click();
    }}
    function triggerGalleryPicker() {{
      document.getElementById('mobile-gallery-input').click();
    }}

    async function compressReceiptImageClientSide(file) {{
      const name = (file && file.name) ? file.name : 'camera_receipt.jpg';
      const lower = name.toLowerCase();
      const mime = (file && file.type ? file.type : '').toLowerCase();
      if (mime === 'application/pdf' || lower.endsWith('.pdf')) {{
        const rawB64 = await readFileRawBase64(file);
        return {{ fileName: name, base64: rawB64, byteSize: file.size || 0 }};
      }}
      try {{
        let bitmap = null;
        if (window.createImageBitmap) {{
          bitmap = await createImageBitmap(file);
        }}
        if (!bitmap) throw new Error('fallback');
        const maxDim = 1600;
        let w = bitmap.width;
        let h = bitmap.height;
        if (Math.max(w, h) > maxDim) {{
          const ratio = maxDim / Math.max(w, h);
          w = Math.max(1, Math.round(w * ratio));
          h = Math.max(1, Math.round(h * ratio));
        }}
        const canvas = document.createElement('canvas');
        canvas.width = w;
        canvas.height = h;
        const ctx = canvas.getContext('2d');
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(0, 0, w, h);
        ctx.drawImage(bitmap, 0, 0, w, h);
        if (bitmap.close) bitmap.close();
        const dataUrl = canvas.toDataURL('image/jpeg', 0.84);
        const b64 = dataUrl.split(',')[1];
        const stem = name.includes('.') ? name.substring(0, name.lastIndexOf('.')) : name;
        return {{
          fileName: (stem || 'camera_receipt') + '.jpg',
          base64: b64,
          byteSize: Math.round((b64.length * 3) / 4)
        }};
      }} catch (_e) {{
        const rawB64 = await readFileRawBase64(file);
        return {{ fileName: name, base64: rawB64, byteSize: file.size || 0 }};
      }}
    }}

    function readFileRawBase64(file) {{
      return new Promise((resolve, reject) => {{
        const r = new FileReader();
        r.onload = (e) => {{
          const s = String((e && e.target && e.target.result) || '');
          resolve(s.includes(',') ? s.split(',')[1] : s);
        }};
        r.onerror = () => reject(new Error('파일 읽기 실패'));
        r.readAsDataURL(file);
      }});
    }}

    async function handleCapturedFiles(inputEl, mode) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length) return;
      selectTab('capture');
      const cardHint = document.getElementById('capture-card-hint').value || null;
      const preMemo = document.getElementById('capture-pre-memo').value.trim() || null;

      let archivedCnt = 0;
      let pendingCnt = 0;
      let dupCnt = 0;
      let errCnt = 0;
      const logs = [];
      let firstPendingId = null;

      for (let i = 0; i < files.length; i++) {{
        const f = files[i];
        showProgress(`영수증 압축 · AI 분석 업로드 중 (${{i + 1}}/${{files.length}}): ${{f.name}}`);
        try {{
          const enc = await compressReceiptImageClientSide(f);
          const kb = Math.max(1, Math.round(enc.byteSize / 1024));
          const res = await apiFetch('/api/v1/receipts/upload', {{
            method: 'POST',
            body: JSON.stringify({{
              file_name: enc.fileName,
              file_content_b64: enc.base64,
              source_channel: mode === 'CAMERA' ? 'IOS_PWA' : 'WEB_UPLOAD',
              card_last4: cardHint,
              manual_memo: preMemo
            }})
          }});
          const data = await res.json().catch(() => ({{}}));
          if (res.status === 409) {{
            dupCnt++;
            logs.push(`ℹ️ ${{esc(f.name)}}: 이미 등록된 동일 영수증 (중복 제외)`);
          }} else if (!res.ok) {{
            throw new Error(data.detail || `HTTP ${{res.status}}`);
          }} else if (data.requires_manual_link) {{
            pendingCnt++;
            if (!firstPendingId) firstPendingId = data.receipt_id;
            logs.push(`⏳ ${{esc(enc.fileName)}} (${{kb}}KB): 사진 안전 보관됨 · 수동 금액/전표 확인 대기`);
          }} else {{
            archivedCnt++;
            logs.push(`✔ 전표 #${{data.tx_id}} 연결 완료: ${{esc(data.archived_file_name)}} (${{kb}}KB)`);
          }}
        }} catch (err) {{
          errCnt++;
          logs.push(`✖ ${{esc(f.name)}} 실패: ${{esc(err.message || String(err))}}`);
        }}
      }}

      document.getElementById('capture-pre-memo').value = '';
      const resCard = document.getElementById('last-capture-result');
      resCard.style.display = 'block';
      document.getElementById('last-capture-body').innerHTML = logs.join('<br/>');

      await refreshAllData(false);
      if (errCnt > 0 && archivedCnt === 0 && pendingCnt === 0) {{
        showError(`영수증 업로드 실패 (${{errCnt}}건)`);
      }} else if (pendingCnt > 0) {{
        showStatus(`영수증 사진 ${{pendingCnt}}건 안전 보관됨 — 아래에서 금액 입력 또는 기존 전표를 선택해 주세요.`);
        if (firstPendingId && files.length === 1) {{
          openLinkSheet(firstPendingId);
        }}
      }} else {{
        showStatus(`영수증 처리 완료 (전표 연결 ${{archivedCnt}}건${{dupCnt ? ' · 중복제외 ' + dupCnt + '건' : ''}})`);
      }}
    }}

    async function refreshAllData(showToast = false, customToast = '') {{
      try {{
        if (showToast) showProgress('원장 및 영수증 데이터를 불러오는 중...');
        const q = `year_month=${{encodeURIComponent(selectedYm)}}&card_last4=${{encodeURIComponent(selectedCard)}}`;
        const [sumRes, recRes] = await Promise.all([
          apiFetch('/api/v1/dashboard/summary?' + q),
          apiFetch('/api/v1/receipts?unlinked_only=true')
        ]);
        if (!sumRes.ok) throw new Error('원장 요약 조회 실패');
        summaryData = await sumRes.json();
        const recJson = recRes.ok ? await recRes.json() : {{ items: [] }};
        unlinkedReceipts = recJson.items || [];
        renderHome();
        renderCapturePendingQueue();
        renderLedgerList();
        if (showToast) showStatus(customToast || '최신 원장 동기화 완료');
        else hideProgress();
      }} catch (err) {{
        if (err.message !== '로그인이 필요합니다.') showError(err.message || String(err));
        else hideProgress();
      }}
    }}

    function renderHome() {{
      if (!summaryData) return;
      const p = COMPANIES[activeCompany] || COMPANIES.corporate;
      document.getElementById('kpi-lbl-total').textContent =
        `${{p.expense_kpi_label}} (${{summaryData.total_tx_count || 0}}건)`;
      document.getElementById('kpi-val-total').textContent = formatKrw(summaryData.total_expenditure);
      document.getElementById('kpi-val-vat').textContent = formatKrw(summaryData.deductible_vat);
      document.getElementById('kpi-val-nonded').textContent = formatKrw(summaryData.non_deductible_total);
      document.getElementById('kpi-val-pending').textContent = `${{summaryData.pending_action_count || 0}}건`;

      // Period chips
      const mWrap = document.getElementById('home-period-chips');
      const months = summaryData.monthly_periods || [];
      const allCls = selectedYm === 'ALL' ? 'active' : '';
      let mHtml = `<button class="chip ${{allCls}}" onclick="changePeriod('ALL')">전체 기간</button>`;
      months.slice(0, 12).forEach(m => {{
        const cls = selectedYm === m.ym ? 'active' : '';
        mHtml += `<button class="chip ${{cls}}" `
          + `onclick="changePeriod('${{esc(m.ym)}}')">${{esc(m.short_label)}} (${{m.tx_count}})</button>`;
      }});
      mWrap.innerHTML = mHtml;

      const qWrap = document.getElementById('home-quarter-chips');
      const quarters = summaryData.quarterly_periods || [];
      qWrap.innerHTML = quarters.slice(0, 8).map(q => {{
        const cls = selectedYm === q.yq ? 'active' : '';
        return `<button class="chip ${{cls}}" `
          + `onclick="changePeriod('${{esc(q.yq)}}')">${{esc(q.short_label)}} (${{q.tx_count}})</button>`;
      }}).join('');

      // Export month chips & default
      const expInput = document.getElementById('export-ym-input');
      if (!expInput.value && months.length > 0) expInput.value = months[0].ym;
      document.getElementById('export-month-chips').innerHTML = months.slice(0, 8).map(m =>
        `<button class="chip" `
        + `onclick="document.getElementById('export-ym-input').value='${{esc(m.ym)}}'">`
        + `${{esc(m.short_label)}}</button>`
      ).join('');

      // Vehicle limit
      const v = summaryData.vehicle_limit || {{}};
      const ratio = Math.min(100, Math.max(0, Number(v.usage_ratio_pct || 0)));
      document.getElementById('veh-title').textContent = `🚗 업무용승용차 연간 한도 (${{v.year || 2026}}년)`;
      document.getElementById('veh-pct').textContent = ratio.toFixed(1) + '%';
      document.getElementById('veh-bar').style.width = ratio + '%';
      const usedStr = formatKrw(v.total_used);
      const limStr = formatKrw(v.annual_limit || 15000000);
      document.getElementById('veh-desc').textContent =
        `누적 ${{usedStr}} / ${{limStr}} (잔여 ${{formatKrw(v.remaining_limit)}})`;

      // Cards breakdown & card selector options
      const cards = summaryData.card_breakdown || [];
      const cardSel = document.getElementById('capture-card-hint');
      const prevHint = cardSel.value;
      cardSel.innerHTML = '<option value="">자동 감지 (영수증/전표 매칭)</option>' +
        cards.map(c =>
          `<option value="${{esc(c.card_last4)}}">${{esc(c.card_label)}} (${{esc(c.card_last4)}})</option>`
        ).join('');
      cardSel.value = prevHint;

      const cList = document.getElementById('home-card-list');
      if (!cards.length) {{
        cList.innerHTML = '등록된 카드 지출 내역이 없습니다.';
      }} else {{
        const rowStyle = 'display:flex; justify-content:space-between; align-items:center; '
          + 'padding:9px 0; border-bottom:1px solid #f1f5f9; cursor:pointer;';
        cList.innerHTML = cards.map(c => `
          <div onclick="filterByCard('${{esc(c.card_last4)}}')" style="${{rowStyle}}">
            <div>
              <div style="font-weight:700; color:#0f172a; font-size:13px;">${{esc(c.card_label)}}</div>
              <div style="font-size:11px; color:#64748b;">
                ${{c.tx_count}}건 · 증빙 ${{c.receipt_count}}건 · VAT ${{formatKrw(c.deductible_vat)}}
              </div>
            </div>
            <div style="font-weight:800; color:#1e3a8a; font-size:14px;">${{formatKrw(c.total_expenditure)}}</div>
          </div>
        `).join('');
      }}

      // Unlinked alert
      const pAlert = document.getElementById('home-pending-receipt-alert');
      if (unlinkedReceipts.length > 0) {{
        pAlert.style.display = 'block';
        document.getElementById('btn-jump-unlinked').textContent =
          `⏳ 수동 확인 대기 중인 촬영 영수증 ${{unlinkedReceipts.length}}건 확정하기`;
      }} else {{
        pAlert.style.display = 'none';
      }}
    }}

    async function changePeriod(ym) {{
      selectedYm = ym;
      await refreshAllData(true, `조회 기간 적용 (${{ym}})`);
    }}

    async function filterByCard(last4) {{
      selectedCard = last4;
      await refreshAllData(false);
      selectTab('ledger');
    }}

    function renderCapturePendingQueue() {{
      const card = document.getElementById('pending-receipts-card');
      const list = document.getElementById('pending-receipts-list');
      if (!unlinkedReceipts.length) {{
        card.style.display = 'none';
        list.innerHTML = '';
        return;
      }}
      card.style.display = 'block';
      const boxStyle = 'background:#fff; border:1px solid #fcd34d; border-radius:10px; padding:10px; '
        + 'margin-bottom:8px; display:flex; justify-content:space-between; align-items:center; gap:8px;';
      const titleStyle = 'font-size:13px; font-weight:800; color:#0f172a; '
        + 'overflow:hidden; text-overflow:ellipsis; white-space:nowrap;';
      list.innerHTML = unlinkedReceipts.map(r => `
        <div style="${{boxStyle}}">
          <div style="min-width:0;">
            <div style="${{titleStyle}}">
               영수증 #${{r.receipt_id}} · ${{esc(r.archived_file_name)}}
            </div>
            <div style="font-size:11px; color:#64748b;">보관일시: ${{esc((r.created_at || '').slice(0, 16))}}</div>
          </div>
          <button class="chip active" onclick="openLinkSheet(${{r.receipt_id}})">확정·연결</button>
        </div>
      `).join('');
    }}

    function openLinkSheet(receiptId) {{
      activeLinkReceiptId = receiptId;
      document.getElementById('link-sheet-title').textContent = `영수증 #${{receiptId}} 수동 확정 · 연결`;
      const dlParam = authToken ? `&dl_token=${{encodeURIComponent(authToken)}}` : '';
      const imgUrl = `/api/v1/receipts/${{receiptId}}/file?company=${{activeCompany}}${{dlParam}}`;
      const imgStyle = 'max-height:200px; max-width:100%; border-radius:10px; '
        + 'border:1px solid #cbd5e1; display:block; margin:0 auto;';
      document.getElementById('link-sheet-preview').innerHTML =
        `<img src="${{imgUrl}}" alt="보류 영수증 미리보기" style="${{imgStyle}}" `
        + `onerror="this.style.display='none'" />`;

      const txs = (summaryData && summaryData.transactions) ? summaryData.transactions : [];
      const sel = document.getElementById('link-existing-tx-select');
      sel.innerHTML = txs.length
        ? txs.slice(0, 80).map(t => {{
            const dtShort = esc((t.transacted_at || '').slice(5, 16));
            return `<option value="${{t.tx_id}}">#${{t.tx_id}} [${{dtShort}}] `
              + `${{esc(t.raw_merchant_name)}} (${{formatKrw(t.total_amount)}})</option>`;
          }}).join('')
        : '<option value="">선택 가능한 카드 전표가 없습니다</option>';

      document.getElementById('link-mode-select').value = 'MANUAL';
      toggleLinkModeFields();
      document.getElementById('link-sheet-backdrop').classList.add('open');
    }}
    function closeLinkSheet() {{
      document.getElementById('link-sheet-backdrop').classList.remove('open');
      activeLinkReceiptId = null;
    }}
    function toggleLinkModeFields() {{
      const mode = document.getElementById('link-mode-select').value;
      document.getElementById('link-manual-box').style.display = mode === 'MANUAL' ? 'block' : 'none';
      document.getElementById('link-existing-box').style.display = mode === 'EXISTING' ? 'block' : 'none';
    }}

    async function submitPendingReceiptLink() {{
      if (!activeLinkReceiptId) return;
      const mode = document.getElementById('link-mode-select').value;
      const acc = document.getElementById('link-account-select').value || null;
      const memo = document.getElementById('link-memo-input').value.trim() || null;
      let payload = {{ account_code: acc, counterparty_info: memo }};

      if (mode === 'EXISTING') {{
        const txId = Number(document.getElementById('link-existing-tx-select').value || 0);
        if (!txId) {{ showError('연결할 기존 전표를 선택해 주세요.'); return; }}
        payload.tx_id = txId;
      }} else {{
        const mName = document.getElementById('link-merchant-input').value.trim();
        const amt = Number(document.getElementById('link-amount-input').value || 0);
        const card4 = document.getElementById('link-card-input').value.trim() || null;
        const dt = document.getElementById('link-dt-input').value || null;
        if (!mName || amt <= 0) {{
          showError('가맹점명과 1원 이상의 결제금액을 입력해 주세요.');
          return;
        }}
        payload.merchant_name = mName;
        payload.total_amount = amt;
        payload.card_last4 = card4;
        payload.transacted_at = dt;
      }}

      showProgress(`영수증 #${{activeLinkReceiptId}} 전표 확정 처리 중...`);
      try {{
        const res = await apiFetch(`/api/v1/receipts/${{activeLinkReceiptId}}/link`, {{
          method: 'POST',
          body: JSON.stringify(payload)
        }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) throw new Error(data.detail || '전표 연결 실패');
        closeLinkSheet();
        await refreshAllData(false);
        showStatus(
          `영수증이 전표 #${{data.tx_id}} (${{data.raw_merchant_name}} · `
          + `${{formatKrw(data.total_amount)}})로 확정되었습니다.`
        );
      }} catch (err) {{
        showError(err.message || String(err));
      }}
    }}

    function setLedgerFilter(f) {{
      ledgerFilter = f;
      document.querySelectorAll('#ledger-filter-chips .chip').forEach(c =>
        c.classList.toggle('active', c.dataset.filter === f)
      );
      renderLedgerList();
    }}

    function renderLedgerList() {{
      const wrap = document.getElementById('ledger-list-wrap');
      const all = (summaryData && summaryData.transactions) ? summaryData.transactions : [];
      const q = (document.getElementById('ledger-search').value || '').trim().toLowerCase();

      const filtered = all.filter(tx => {{
        const needs = tx.account_code === '999'
          || (tx.account_code !== '900' && !(tx.counterparty_info || '').trim());
        if (ledgerFilter === 'NEEDS_ATTENTION' && !needs) return false;
        if (ledgerFilter === 'DINING' && !['811', '813'].includes(tx.account_code)) return false;
        if (ledgerFilter === 'VEHICLE' && tx.account_code !== '822') return false;
        if (ledgerFilter === 'EXCLUDED' && tx.account_code !== '900') return false;
        if (!q) return true;
        return (
          String(tx.raw_merchant_name || '').toLowerCase().includes(q) ||
          String(tx.counterparty_info || '').toLowerCase().includes(q) ||
          String(tx.account_name || '').toLowerCase().includes(q) ||
          String(tx.total_amount || '').includes(q)
        );
      }});

      let topChip = '';
      if (selectedCard !== 'ALL') {{
        topChip = `<div style="margin-bottom:8px;">`
          + `<button class="chip active" onclick="selectedCard='ALL';refreshAllData(false);">`
          + `카드 필터: ${{esc(selectedCard)}} ✕</button></div>`;
      }}

      if (!filtered.length) {{
        wrap.innerHTML = topChip
          + '<div class="card sub" style="text-align:center; padding:28px;">'
          + '조건에 해당하는 전표 내역이 없습니다.</div>';
        return;
      }}

      wrap.innerHTML = topChip + filtered.slice(0, 200).map(tx => {{
        const vatBadge = tx.vat_deduction_type === 'DEDUCTIBLE'
          ? '<span class="badge ok">공제</span>'
          : (tx.vat_deduction_type === 'NON_DEDUCTIBLE'
              ? '<span class="badge warn">불공제</span>'
              : '<span class="badge info">면세/확인</span>');
        const hasRec = tx.archived_file_name ? '<span class="badge info">📎증빙</span>' : '';
        return `
          <div class="tx-item" onclick="openTxSheet(${{tx.tx_id}})">
            <div class="tx-top">
              <div class="tx-merchant">${{esc(tx.raw_merchant_name)}}</div>
              <div class="tx-amt">${{formatKrw(tx.total_amount)}}</div>
            </div>
            <div class="tx-meta">
              <span>${{esc((tx.transacted_at || '').slice(0, 16))}} · ${{esc(tx.card_label || tx.card_last4)}}</span>
              <span>${{vatBadge}} ${{hasRec}}</span>
            </div>
            <div class="tx-acc">
              <span style="color:${{tx.account_code === '999' ? '#b91c1c' : '#334155'}}; font-weight:700;">
                [${{esc(tx.account_code)}} ${{esc(tx.account_name)}}] ${{esc(tx.counterparty_info || '(적요 미입력)')}}
              </span>
            </div>
          </div>
        `;
      }}).join('');
    }}

    async function openTxSheet(txId) {{
      activeSheetTxId = txId;
      showProgress(`전표 #${{txId}} 상세 불러오는 중...`);
      try {{
        const res = await apiFetch(`/api/v1/transactions/${{txId}}/receipt`);
        if (!res.ok) throw new Error('전표 상세 조회 실패');
        const d = await res.json();
        hideProgress();
        document.getElementById('sheet-title').textContent = `🧾 전표 #${{d.tx_id}} · ${{d.raw_merchant_name}}`;
        document.getElementById('sheet-slip-box').innerHTML = `
          <div><b>거래일시:</b> ${{esc(d.transacted_at)}}</div>
          <div><b>결제카드:</b> ${{esc(d.card_label)}} (${{esc(d.approval_no || 'TX-' + d.tx_id)}})</div>
          <div><b>사업자번호:</b> ${{esc(d.biz_reg_no || '미등록')}}</div>
          <div>
            <b>공급가액 / VAT:</b> ${{formatKrw(d.supply_value)}} / ${{formatKrw(d.vat_amount)}}
            (${{esc(d.vat_deduction_type)}})
          </div>
          <div style="margin-top:4px; font-size:15px;"><b>합계금액: ${{formatKrw(d.total_amount)}}</b></div>
        `;
        const imgWrap = document.getElementById('sheet-img-wrap');
        if (d.has_receipt_file) {{
          const dlParam = authToken ? `&dl_token=${{encodeURIComponent(authToken)}}` : '';
          const url = `${{d.receipt_file_url}}?company=${{activeCompany}}&t=${{Date.now()}}${{dlParam}}`;
          if (d.is_renderable_image) {{
            const sImgStyle = 'width:100%; max-height:320px; object-fit:contain; '
              + 'border-radius:10px; border:1px solid #cbd5e1;';
            imgWrap.innerHTML = `<img src="${{url}}" alt="첨부 영수증" style="${{sImgStyle}}" />`;
          }} else {{
            imgWrap.innerHTML = `<a href="${{url}}" target="_blank" class="btn secondary">`
              + `📄 첨부 증빙 파일 열기 (${{esc(d.archived_file_name)}})</a>`;
          }}
        }} else {{
          const emptyStyle = 'text-align:center; padding:8px; background:#f8fafc; border-radius:8px;';
          imgWrap.innerHTML = `<div class="sub" style="${{emptyStyle}}">`
            + '첨부된 실물 영수증이 없습니다. 아래 버튼으로 바로 촬영해 첨부하세요.</div>';
        }}
        document.getElementById('sheet-account-select').value = d.account_code || '999';
        document.getElementById('sheet-memo-input').value = d.counterparty_info || '';
        document.getElementById('tx-sheet-backdrop').classList.add('open');
      }} catch (err) {{
        showError(err.message || String(err));
      }}
    }}

    function closeTxSheet() {{
      document.getElementById('tx-sheet-backdrop').classList.remove('open');
      activeSheetTxId = null;
    }}

    async function handleModalAttach(inputEl) {{
      const files = Array.from(inputEl.files || []);
      inputEl.value = '';
      if (!files.length || !activeSheetTxId) return;
      const txId = activeSheetTxId;
      showProgress(`전표 #${{txId}} 영수증 압축 · 첨부 업로드 중...`);
      try {{
        const enc = await compressReceiptImageClientSide(files[0]);
        const res = await apiFetch('/api/v1/receipts/upload', {{
          method: 'POST',
          body: JSON.stringify({{
            file_name: enc.fileName,
            file_content_b64: enc.base64,
            source_channel: 'IOS_PWA',
            tx_id: txId
          }})
        }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) throw new Error(data.detail?.message || data.detail || '첨부 실패');
        await openTxSheet(txId);
        await refreshAllData(false);
        showStatus(`전표 #${{txId}} 영수증 첨부 및 반영 완료!`);
      }} catch (err) {{
        showError(err.message || String(err));
      }}
    }}

    async function saveTxSheet(alsoStatement) {{
      if (!activeSheetTxId) return;
      const txId = activeSheetTxId;
      const acc = document.getElementById('sheet-account-select').value;
      const memo = document.getElementById('sheet-memo-input').value.trim();
      const applySame = document.getElementById('sheet-apply-same').checked;
      showProgress(`전표 #${{txId}} 저장 중...`);
      try {{
        const res = await apiFetch(`/api/v1/transactions/${{txId}}`, {{
          method: 'PATCH',
          body: JSON.stringify({{
            account_code: acc,
            counterparty_info: memo,
            apply_to_same_merchant: applySame
          }})
        }});
        if (!res.ok) throw new Error('전표 저장 실패');
        if (alsoStatement && memo) {{
          await apiFetch(`/api/v1/transactions/${{txId}}/statement`, {{
            method: 'POST',
            body: JSON.stringify({{ item_name: memo, account_code: acc }})
          }});
        }}
        closeTxSheet();
        await refreshAllData(false);
        showStatus(
          alsoStatement
            ? '전표 분류 및 전자 거래명세서가 발급되었습니다.'
            : '전표 분류 및 적요가 저장되었습니다.'
        );
      }} catch (err) {{
        showError(err.message || String(err));
      }}
    }}

    async function runMobileTaxExport() {{
      const ym = (document.getElementById('export-ym-input').value || '').replace(/\\D/g, '');
      if (ym.length !== 6) {{
        showError('귀속 연월 6자리(예: 202611)를 입력해 주세요.');
        return;
      }}
      const force = document.getElementById('export-force-chk').checked;
      showProgress(`${{ym}}월 세무사 제출용 ZIP+CSV 생성 중...`);
      try {{
        const res = await apiFetch('/api/v1/exports/tax-pack', {{
          method: 'POST',
          body: JSON.stringify({{ year_month: ym, force_reexport: force, run_pre_audit: true }})
        }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) throw new Error(data.detail?.message || data.detail || '세무 패키지 생성 실패');
        const dlTok = authToken ? `&dl_token=${{encodeURIComponent(authToken)}}` : '';
        const zipUrl = `${{data.zip_download_url}}?company=${{activeCompany}}${{dlTok}}`;
        const csvUrl = `${{data.csv_download_url}}?company=${{activeCompany}}${{dlTok}}`;
        const box = document.getElementById('export-download-actions');
        box.style.display = 'block';
        const cntTxt = `${{data.exported_count}}건 · 증빙 ${{data.bundled_receipts_count}}개`;
        box.innerHTML = `
          <div style="font-size:13px; font-weight:700; color:#166534; margin-bottom:8px;">
            ✅ ${{ym}}월 생성 완료 (${{cntTxt}} · 합계 ${{formatKrw(data.total_amount)}})
          </div>
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
            <a href="${{zipUrl}}" class="btn" style="text-decoration:none;">📦 ZIP 다운로드</a>
            <a href="${{csvUrl}}" class="btn secondary" style="text-decoration:none;">📄 CSV 다운로드</a>
          </div>
        `;
        await loadExportHistory();
        showStatus(`${{ym}}월 세무증빙 패키지가 생성되었습니다.`);
      }} catch (err) {{
        showError(err.message || String(err));
      }}
    }}

    async function loadExportHistory() {{
      const wrap = document.getElementById('export-history-list');
      try {{
        const res = await apiFetch('/api/v1/exports/tax-pack/history');
        if (!res.ok) return;
        const data = await res.json();
        const items = data.items || [];
        if (!items.length) {{
          wrap.innerHTML = '이전 생성 이력이 없습니다.';
          return;
        }}
        const dlTok = authToken ? `&dl_token=${{encodeURIComponent(authToken)}}` : '';
        const hStyle = 'display:flex; justify-content:space-between; align-items:center; '
          + 'padding:8px 0; border-bottom:1px solid #f1f5f9;';
        wrap.innerHTML = items.slice(0, 10).map(it => {{
          const baseH = `/api/v1/exports/tax-pack/history/${{it.export_id}}/download`;
          const qSuffix = `&company=${{activeCompany}}${{dlTok}}`;
          return `
            <div style="${{hStyle}}">
              <div>
                <div style="font-weight:700; color:#0f172a; font-size:13px;">
                  ${{esc(it.year_month)}}월 (#${{it.export_id}})
                </div>
                <div style="font-size:11px; color:#64748b;">
                  ${{it.exported_count}}건 · ${{formatKrw(it.total_amount)}}
                </div>
              </div>
              <div style="display:flex; gap:6px;">
                <a href="${{baseH}}?file_type=zip${{qSuffix}}"
                   class="chip active" style="text-decoration:none;">ZIP</a>
                <a href="${{baseH}}?file_type=csv${{qSuffix}}"
                   class="chip" style="text-decoration:none;">CSV</a>
              </div>
            </div>
          `;
        }}).join('');
      }} catch (_e) {{}}
    }}

    async function triggerEmailSync() {{
      showProgress('이메일 주문·매출전표 스캔 실행 중...');
      try {{
        const res = await apiFetch('/api/v1/scraper/email-sync', {{
          method: 'POST',
          body: JSON.stringify({{ recent_rescan_days: 14 }})
        }});
        const d = await res.json().catch(() => ({{}}));
        if (!res.ok) throw new Error(d.detail || '이메일 스캔 실패');
        await refreshAllData(false);
        showStatus(`이메일 스캔 완료 (확인 ${{d.scanned_messages || 0}}통 · 매칭 ${{d.matched_count || 0}}건)`);
      }} catch (err) {{
        showError(err.message || String(err));
      }}
    }}

    async function reapplyTaxRulesMobile() {{
      showProgress('스마트 자동분류 규칙 일괄 적용 중...');
      try {{
        const res = await apiFetch('/api/v1/transactions/reapply-rules', {{ method: 'POST', body: '{{}}' }});
        const d = await res.json().catch(() => ({{}}));
        if (!res.ok) throw new Error(d.detail || '자동분류 실패');
        await refreshAllData(false);
        showStatus(`스마트 자동분류 완료 (${{d.updated_count || 0}}건 반영)`);
      }} catch (err) {{
        showError(err.message || String(err));
      }}
    }}

    let deferredPwaPrompt = null;
    window.addEventListener('beforeinstallprompt', (e) => {{
      e.preventDefault();
      deferredPwaPrompt = e;
      const btn = document.getElementById('btn-chrome-pwa-install');
      if (btn) btn.style.display = 'inline-flex';
    }});

    async function promptChromePwaInstall() {{
      if (!deferredPwaPrompt) {{
        showStatus('Chrome 우측 상단 [⋮] 메뉴 → [홈 화면에 추가 / 앱 설치]를 눌러 주세요.');
        return;
      }}
      deferredPwaPrompt.prompt();
      await deferredPwaPrompt.userChoice.catch(() => ({{}}));
      deferredPwaPrompt = null;
    }}

    function downloadAndroidApk() {{
      const dlTok = authToken ? `?dl_token=${{encodeURIComponent(authToken)}}` : '';
      window.location.href = '/download/apk' + dlTok;
    }}
    function openDesktopDashboard() {{
      window.location.href = activeCompany === 'personal' ? '/dashboard/personal' : '/dashboard/corporate';
    }}

    // Initial bootstrap
    applyCompanyTheme();
    checkIosInstallBanner();
    if (REQUIRE_AUTH && !{is_auth_js} && !authToken) {{
      document.getElementById('login-overlay').classList.add('open');
    }} else {{
      refreshAllData(false);
    }}
  </script>
</body>
</html>"""
