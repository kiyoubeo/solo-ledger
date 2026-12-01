"""FastAPI application for SoloLedger SMS Webhook, NTS Cache, Vision OCR, Telegram Bot, and Tax Export."""

import asyncio
import base64
import contextvars
import hashlib
import hmac
import json
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

import httpx
from fastapi import BackgroundTasks, Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from sololedger import __version__
from sololedger.archiver import (
    DuplicateReceiptError,
    build_receipt_print_title,
    detect_receipt_mime_type,
)
from sololedger.audit_graph import run_pre_export_tax_audit
from sololedger.bq_graph_exporter import (
    export_ledger_graph_to_bigquery,
    get_bigquery_connection_status,
    provision_bigquery_dataset_and_graph,
)
from sololedger.cloud_sync import (
    backup_all_companies_to_storage,
    backup_sqlite_snapshot_to_storage,
    export_consistent_sqlite_bytes,
    get_cloud_sync_status,
    get_local_ledger_fingerprint,
    pull_cloud_snapshot_to_local,
    push_local_snapshot_to_cloud,
    read_local_runtime_configs_dict,
    resolve_archived_receipt_bytes,
    restore_all_companies_from_storage,
    run_cloud_email_sync_job,
)
from sololedger.config import (
    COMPANY_IDS,
    PROJECT_ROOT,
    company_scope,
    get_company_profile,
    normalize_company_id,
    resolve_bundled_path,
    settings,
)
from sololedger.dashboard import (
    auto_exclude_medical_pharmacy_transactions,
    build_dashboard_summary,
    bulk_update_transactions,
    delete_transactions_by_ids,
    reapply_tax_rules_to_ledger,
    render_dashboard_html,
    reset_test_ledger,
    seed_demo_transactions,
    update_transaction_classification,
)
from sololedger.db import get_connection, init_db
from sololedger.email_watcher import (
    delete_email_account_entry,
    get_public_email_watcher_config,
    ingest_email_order_payload,
    load_email_watcher_config,
    save_email_watcher_config,
    scroll_imap_corporate_card_emails,
    scroll_imap_coupang_emails,
    scroll_imap_toss_payments_emails,
    sync_imap_order_emails,
    update_email_account_entry,
)
from sololedger.exporters import (
    generate_tax_accountant_pack,
    list_tax_pack_export_history,
    resolve_tax_export_file_bytes,
)
from sololedger.graph_engineering import verify_engineering_graph
from sololedger.importers import decode_csv_bytes, import_and_reconcile_hometax_csv
from sololedger.merchant_agent import (
    list_merchant_classification_queue,
    review_merchant_classification_clusters,
    run_batch_merchant_classification,
)
from sololedger.merchant_service import (
    apply_merchant_tax_status_to_ledger,
    get_or_verify_merchant,
)
from sololedger.mobile_pwa import (
    build_pwa_icon_png,
    build_pwa_icon_svg,
    build_pwa_manifest_dict,
    build_pwa_service_worker_js,
    render_mobile_pwa_html,
)
from sololedger.models import (
    AppPushWebhookPayload,
    AutoProcessCancellationsRequest,
    BigQueryGraphExportRequest,
    BigQueryProvisionRequest,
    BulkTransactionDeleteRequest,
    BulkTransactionUpdateRequest,
    CloudEmailSyncJobRequest,
    CloudSnapshotBackupRequest,
    CloudSyncActionRequest,
    CloudSyncApplySnapshotRequest,
    HometaxCsvImportRequest,
    MerchantBatchClassifyRequest,
    MerchantClusterReviewRequest,
    MerchantVerifyRequest,
    MobileLoginRequest,
    NasBackupRequest,
    ReceiptLinkRequest,
    ReceiptUploadRequest,
    ReconcileBatchRequest,
    SmsWebhookPayload,
    TaxAuditRequest,
    TaxPackExportRequest,
    TransactionUpdateRequest,
    WorkflowResumeRequest,
    WorkflowRunRequest,
)
from sololedger.nas_sync import sync_to_nas
from sololedger.notifier import send_telegram_memo_prompt
from sololedger.ocr_engine import link_pending_receipt_to_ledger, process_and_link_receipt
from sololedger.phone_adb import import_phone_sms_to_ledger
from sololedger.reconciler import (
    auto_process_negative_cancellations,
    cancel_matching_draft_for_realtime_sms,
    reconcile_single_item,
    sync_linked_negative_cancellations_for_tx,
)
from sololedger.scraper_service import (
    SUPPORTED_SCRAPER_TARGETS,
    auto_crawl_coupang_orders,
    build_coupang_browser_extractor_script,
    deduplicate_ledger_transactions,
    generate_electronic_slips_for_ledger,
    generate_electronic_statement_for_tx,
    ingest_scraped_payload,
)
from sololedger.sms_parser import (
    CORP_CARD_ISSUER_PREFIX,
    format_card_label,
    get_effective_card_label_map,
    is_allowed_corporate_card,
    load_corp_card_policy,
    parse_korean_card_sms,
    register_corp_card,
    remove_corp_card,
    sanitize_card_folder_name,
    save_corp_card_policy,
)
from sololedger.storage_backend import get_storage_backend
from sololedger.tax_engine import (
    calculate_supply_and_vat,
    evaluate_tax_rules,
    is_uncertain_item_merchant,
)
from sololedger.telegram_bot import handle_telegram_update
from sololedger.vehicle_tracker import get_vehicle_expense_summary
from sololedger.workflow_graph import (
    _offline_llm_fallback,
    resume_transaction_workflow,
    run_transaction_workflow,
    sync_checkpoint_from_ledger,
)


async def _background_email_watcher_loop() -> None:
    """Periodically poll IMAP inbox in the background when auto_poll_enabled is active."""
    last_run_ts = 0.0
    while True:
        await asyncio.sleep(5.0)
        try:
            now_ts = datetime.now().timestamp()
            min_interval = 120
            any_enabled = False
            for cid in COMPANY_IDS:
                with company_scope(cid):
                    cfg = load_email_watcher_config()
                    if cfg.get("auto_poll_enabled"):
                        any_enabled = True
                        min_interval = min(
                            min_interval,
                            max(30, int(cfg.get("poll_interval_sec") or 120)),
                        )
            if not any_enabled or (now_ts - last_run_ts < min_interval):
                continue
            last_run_ts = now_ts

            def _poll_all_companies() -> None:
                for cid in COMPANY_IDS:
                    with company_scope(cid):
                        cfg_c = load_email_watcher_config()
                        if not cfg_c.get("auto_poll_enabled"):
                            continue
                        poll_lb = min(int(cfg_c.get("lookback_days") or 365), 14)
                        init_db()
                        conn = get_connection()
                        cur = conn.cursor()
                        try:
                            sync_imap_order_emails(cur, max_messages=300, lookback_days=poll_lb)
                            conn.commit()
                        finally:
                            conn.close()

            await asyncio.to_thread(_poll_all_companies)
        except asyncio.CancelledError:
            break
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize SQLite schemas for both companies, seed rules, and start watcher when not in cloud mode."""
    if settings.cloud_mode and settings.storage_backend_type == "gcs" and settings.gcs_bucket:
        try:
            restore_all_companies_from_storage()
        except Exception:
            pass
    any_startup_cancel_fixed = False
    for cid in COMPANY_IDS:
        with company_scope(cid):
            init_db()
            if settings.cloud_mode:
                conn_s = get_connection()
                try:
                    cur_s = conn_s.cursor()
                    c_res = auto_process_negative_cancellations(cur_s)
                    m_res = auto_exclude_medical_pharmacy_transactions(cur_s)
                    if (
                        int(c_res.get("updated_total_count") or 0) > 0
                        or int(m_res.get("updated_count") or 0) > 0
                    ):
                        conn_s.commit()
                        any_startup_cancel_fixed = True
                except Exception:
                    pass
                finally:
                    conn_s.close()
    if (
        any_startup_cancel_fixed
        and settings.cloud_mode
        and settings.storage_backend_type == "gcs"
        and settings.gcs_bucket
    ):
        try:
            backup_all_companies_to_storage(include_dated=False)
        except Exception:
            pass
    watcher_task: Optional[asyncio.Task] = None
    if not settings.cloud_mode:
        watcher_task = asyncio.create_task(_background_email_watcher_loop())
    try:
        app.state.email_watcher_active = watcher_task is not None
        yield
    finally:
        if watcher_task is not None:
            watcher_task.cancel()
        if settings.cloud_mode and settings.storage_backend_type == "gcs" and settings.gcs_bucket:
            try:
                backup_all_companies_to_storage(include_dated=False)
            except Exception:
                pass


app = FastAPI(
    title="SoloLedger API — 1-Person Corp Expense & Tax Engine",
    version=__version__,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


_current_request_var: contextvars.ContextVar[Optional[Request]] = contextvars.ContextVar(
    "sololedger_current_request", default=None
)
SESSION_COOKIE_NAME = "sololedger_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days


def _create_session_token(ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    exp = int(time.time()) + max(60, ttl_seconds)
    payload = f"sl1.{exp}"
    sig = hmac.new(
        settings.api_key.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_token(token: Optional[str]) -> bool:
    if not token or not isinstance(token, str):
        return False
    cleaned = token.strip()
    if hmac.compare_digest(cleaned.encode("utf-8"), settings.api_key.encode("utf-8")):
        return True
    parts = cleaned.split(".")
    if len(parts) != 3 or parts[0] != "sl1" or not parts[1].isdigit():
        return False
    exp = int(parts[1])
    if exp < int(time.time()):
        return False
    expected_sig = hmac.new(
        settings.api_key.encode("utf-8"),
        f"sl1.{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(parts[2], expected_sig)


def _is_credential_valid(candidate: str) -> bool:
    if not candidate:
        return False
    cand_bytes = candidate.encode("utf-8")
    if hmac.compare_digest(cand_bytes, settings.api_key.encode("utf-8")):
        return True
    admin_pw = settings.admin_password.strip()
    if admin_pw and hmac.compare_digest(cand_bytes, admin_pw.encode("utf-8")):
        return True
    return False


def _has_valid_auth(
    x_api_key: Optional[str] = None,
    sololedger_api_key: Optional[str] = None,
) -> bool:
    provided = x_api_key or sololedger_api_key
    if provided and _verify_session_token(provided):
        return True
    req = _current_request_var.get()
    if req is not None:
        hdr_key = req.headers.get("x-api-key") or req.headers.get("sololedger_api_key")
        if hdr_key and _verify_session_token(hdr_key):
            return True
        auth_hdr = req.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            bearer_tok = auth_hdr[7:].strip()
            if _verify_session_token(bearer_tok):
                return True
        cookie_tok = req.cookies.get(SESSION_COOKIE_NAME)
        if cookie_tok and _verify_session_token(cookie_tok):
            return True
        dl_tok = req.query_params.get("dl_token")
        if dl_tok and _verify_session_token(dl_tok):
            return True
    return False


def _resolve_request_company_id(request: Request) -> str:
    """Resolve active company ('corporate' 디자인도하다 or 'personal' 이스케이프디) from path, query, or header."""
    path_lower = (request.url.path or "").rstrip("/").lower()
    if path_lower in ("/dashboard/personal", "/personal", "/mobile/personal"):
        return "personal"
    if path_lower in ("/dashboard/corporate", "/corporate", "/mobile/corporate"):
        return "corporate"
    raw_q = request.query_params.get("company")
    if raw_q is not None and str(raw_q).strip():
        return normalize_company_id(raw_q)
    raw_hdr = request.headers.get("x-sololedger-company")
    if raw_hdr is not None and str(raw_hdr).strip():
        return normalize_company_id(raw_hdr)
    return "corporate"


@app.middleware("http")
async def add_private_network_access_header(request: Request, call_next):
    """Bind multi-company workspace context, persist Cloud snapshots, and set CORS/PNA headers."""
    ctx_token = _current_request_var.set(request)
    try:
        if request.method == "OPTIONS":
            resp = Response(status_code=204)
            resolved_company = "corporate"
        else:
            try:
                resolved_company = _resolve_request_company_id(request)
            except ValueError as exc:
                resp = Response(
                    content=json.dumps({"detail": str(exc)}, ensure_ascii=False),
                    status_code=400,
                    media_type="application/json",
                )
                resp.headers["Access-Control-Allow-Origin"] = "*"
                resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
                resp.headers["Access-Control-Allow-Headers"] = "*"
                resp.headers["Access-Control-Allow-Private-Network"] = "true"
                return resp

            with company_scope(resolved_company):
                resp = await call_next(request)
                if (
                    settings.cloud_mode
                    and settings.storage_backend_type == "gcs"
                    and settings.gcs_bucket
                    and request.method in ("POST", "PATCH", "DELETE")
                    and 200 <= resp.status_code < 300
                    and request.url.path
                    not in (
                        "/login",
                        "/api/v1/auth/login",
                        "/api/v1/cloud/jobs/snapshot-backup",
                        "/api/v1/cloud/jobs/email-sync",
                        "/api/v1/cloud/sync/apply-snapshot",
                    )
                ):
                    def _backup_active_company() -> None:
                        with company_scope(resolved_company):
                            backup_sqlite_snapshot_to_storage(include_dated=False)

                    try:
                        await asyncio.to_thread(_backup_active_company)
                    except Exception:
                        pass
        resp.headers["X-SoloLedger-Company"] = resolved_company
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "*"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
        return resp
    finally:
        _current_request_var.reset(ctx_token)


def _verify_api_key(
    x_api_key: Optional[str] = None,
    sololedger_api_key: Optional[str] = None,
) -> None:
    if not _has_valid_auth(x_api_key, sololedger_api_key):
        raise HTTPException(status_code=401, detail="Unauthorized API key or session token.")


def _verify_cloud_job_auth(
    x_api_key: Optional[str] = None,
    sololedger_api_key: Optional[str] = None,
    x_cloudscheduler_secret: Optional[str] = None,
) -> None:
    """Authenticate Cloud Scheduler jobs via API key/Bearer token or shared scheduler secret."""
    if _has_valid_auth(x_api_key, sololedger_api_key):
        return
    expected_secret = settings.scheduler_secret
    if expected_secret and x_cloudscheduler_secret:
        if hmac.compare_digest(
            x_cloudscheduler_secret.strip().encode("utf-8"),
            expected_secret.encode("utf-8"),
        ):
            return
    raise HTTPException(status_code=401, detail="Unauthorized cloud scheduler job invocation.")


def _verify_read_access() -> None:
    """Enforce authentication on read/UI endpoints when settings.require_auth is enabled."""
    if settings.require_auth and not _has_valid_auth():
        raise HTTPException(status_code=401, detail="Authentication required.")


@app.post("/api/v1/auth/login")
async def mobile_auth_login_endpoint(payload: MobileLoginRequest):
    """Authenticate Android app or remote client and issue a 30-day signed Bearer token."""
    cred = (payload.credential or "").strip()
    if not _is_credential_valid(cred):
        raise HTTPException(status_code=401, detail="비밀번호 또는 API 키가 일치하지 않습니다.")
    token = _create_session_token()
    policy = load_corp_card_policy()
    return {
        "status": "authenticated",
        "token": token,
        "version": __version__,
        "device_name": payload.device_name or "Android",
        "require_auth": settings.require_auth,
        "card_labels": get_effective_card_label_map(),
        "corp_only_mode": bool(policy.get("corp_only_mode", False)),
    }


def _render_login_html(error_msg: str = "") -> str:
    err_block = (
        f'<div style="background:#fee2e2;color:#b91c1c;padding:10px;border-radius:8px;'
        f'font-size:13px;margin-bottom:12px;">{error_msg}</div>'
        if error_msg
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>SoloLedger 로그인</title>
<style>
  body {{ font-family:-apple-system,BlinkMacSystemFont,'Malgun Gothic',sans-serif;
         background:#f1f5f9; display:flex; align-items:center; justify-content:center;
         min-height:100vh; margin:0; }}
  .card {{ background:#fff; padding:28px; border-radius:14px; width:92%; max-width:360px;
          box-shadow:0 10px 25px rgba(15,23,42,0.08); }}
  h1 {{ margin:0 0 6px; font-size:20px; color:#0f172a; }}
  p {{ margin:0 0 18px; font-size:13px; color:#64748b; }}
  input {{ width:100%; box-sizing:border-box; padding:11px 12px; border:1px solid #cbd5e1;
          border-radius:8px; font-size:14px; margin-bottom:12px; }}
  button {{ width:100%; padding:11px; background:#2563eb; color:#fff; border:none;
           border-radius:8px; font-size:14px; font-weight:700; cursor:pointer; }}
</style></head>
<body><div class="card">
  <h1>🔐 SoloLedger 원격 접속</h1>
  <p>관리자 비밀번호 또는 API 키를 입력해 주세요.</p>
  {err_block}
  <form method="post" action="/login">
    <input type="password" name="credential" placeholder="비밀번호 또는 SOLOLEDGER_API_KEY"
           required autofocus />
    <button type="submit">로그인</button>
  </form>
</div></body></html>"""


@app.get("/login", response_class=HTMLResponse)
async def render_login_page():
    """Render web login page for remote dashboard access."""
    return HTMLResponse(content=_render_login_html())


@app.post("/login")
async def submit_login_page(request: Request):
    """Validate web login form and set HttpOnly session cookie."""
    body_bytes = await request.body()
    from urllib.parse import parse_qs

    form_data = parse_qs(body_bytes.decode("utf-8", errors="ignore"))
    cred = (form_data.get("credential", [""])[0] or "").strip()
    if not _is_credential_valid(cred):
        return HTMLResponse(
            content=_render_login_html("비밀번호 또는 API 키가 올바르지 않습니다."),
            status_code=401,
        )
    token = _create_session_token()
    resp = RedirectResponse(url="/dashboard", status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
    )
    return resp


@app.get("/health")
async def health_check():
    """Health check endpoint verifying service, runtime role, and DB readiness."""
    init_db()
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM tax_classification_rules WHERE is_active = 1")
        active_rules = cur.fetchone()[0]
        profile = settings.active_company_profile
        return {
            "status": "ok",
            "service": "sololedger-api",
            "version": __version__,
            "runtime_role": settings.runtime_role,
            "cloud_mode": settings.cloud_mode,
            "pc_to_cloud_allowed": settings.allow_pc_to_cloud_push,
            "allow_pc_to_cloud_push": settings.allow_pc_to_cloud_push,
            "company_id": profile["company_id"],
            "company_name": profile["company_name"],
            "active_tax_rules": active_rules,
        }
    finally:
        conn.close()


@app.get("/api/v1/companies")
async def list_companies_endpoint():
    """List managed business entities ('디자인도하다' corporate & '이스케이프디' personal) and metrics."""
    _verify_read_access()
    active_cid = settings.active_company_id
    items = []
    for cid in COMPANY_IDS:
        with company_scope(cid):
            prof = get_company_profile(cid)
            init_db()
            conn = get_connection()
            try:
                cur = conn.cursor()
                cur.execute(
                    """
                    SELECT
                        COALESCE(SUM(CASE WHEN reconcile_status != 'CANCELED' THEN 1 ELSE 0 END), 0)
                            AS tx_count,
                        COALESCE(SUM(CASE WHEN reconcile_status != 'CANCELED'
                            AND COALESCE(account_code, '') != '900' THEN total_amount ELSE 0 END), 0)
                            AS recognized_expense_total,
                        COALESCE(SUM(CASE WHEN reconcile_status != 'CANCELED'
                            AND (account_code = '999' OR (account_code != '900'
                                 AND COALESCE(TRIM(counterparty_info), '') = ''))
                            THEN 1 ELSE 0 END), 0)
                            AS pending_action_count
                    FROM card_transactions
                    """
                )
                row = dict(cur.fetchone())
                cur.execute("SELECT COUNT(*) FROM tax_export_history")
                export_cnt = int(cur.fetchone()[0] or 0)
            finally:
                conn.close()
            items.append(
                {
                    **prof,
                    "is_active": cid == active_cid,
                    "db_path": settings.db_path_for(cid),
                    "tx_count": int(row["tx_count"] or 0),
                    "recognized_expense_total": int(row["recognized_expense_total"] or 0),
                    "active_total_amount": int(row["recognized_expense_total"] or 0),
                    "pending_action_count": int(row["pending_action_count"] or 0),
                    "export_history_count": export_cnt,
                }
            )
    return {
        "active_company_id": active_cid,
        "runtime_role": settings.runtime_role,
        "cloud_mode": settings.cloud_mode,
        "pc_to_cloud_allowed": settings.allow_pc_to_cloud_push,
        "count": len(items),
        "companies": items,
    }


@app.post("/api/v1/webhooks/sms")
async def receive_card_sms_webhook(
    payload: SmsWebhookPayload,
    background_tasks: BackgroundTasks,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Webhook endpoint receiving real-time corporate card SMS from Android/iOS."""
    _verify_api_key(x_api_key, sololedger_api_key)

    try:
        parsed = parse_korean_card_sms(payload.raw_message, payload.received_at)
    except ValueError as e:
        return {"status": "ignored", "reason": str(e)}

    if not is_allowed_corporate_card(parsed.card_last4, raw_text=payload.raw_message):
        return {
            "status": "ignored",
            "reason": "Blocked personal or unregistered card in corporate card mode.",
            "card_last4": parsed.card_last4,
        }

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Idempotency check: prevent duplicate SMS insertions within the same timestamp
        cursor.execute(
            """
            SELECT tx_id FROM card_transactions
            WHERE raw_merchant_name = ? AND total_amount = ? AND transacted_at = ?
            """,
            (parsed.raw_merchant_name, parsed.total_amount, parsed.transacted_at),
        )
        existing = cursor.fetchone()
        if existing:
            return {"status": "duplicate_skipped", "tx_id": existing[0]}

        rule_result = evaluate_tax_rules(cursor, parsed.raw_merchant_name)
        supply_value, vat_amount = calculate_supply_and_vat(
            parsed.total_amount, rule_result["vat_deduction_type"]
        )
        canceled_orig_id: Optional[int] = None
        if parsed.is_cancel:
            cancel_match = cancel_matching_draft_for_realtime_sms(
                cursor,
                card_last4=parsed.card_last4,
                cancel_amount=parsed.total_amount,
                raw_merchant_name=parsed.raw_merchant_name,
                approval_no=parsed.approval_no,
                transacted_at=parsed.transacted_at,
            )
            canceled_orig_id = cancel_match["canceled_draft_tx_id"]
            status_code = (
                "SMS_ONLY" if cancel_match["should_record_active_offset"] else "CANCELED"
            )
        else:
            status_code = "SMS_ONLY"

        cursor.execute(
            """
            INSERT INTO card_transactions (
                card_last4, approval_no, transacted_at, raw_merchant_name,
                total_amount, supply_value, vat_amount,
                account_code, account_name, vat_deduction_type,
                non_deduct_reason, is_vehicle_expense, reconcile_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parsed.card_last4,
                parsed.approval_no,
                parsed.transacted_at,
                parsed.raw_merchant_name,
                parsed.total_amount,
                supply_value,
                vat_amount,
                rule_result["account_code"],
                rule_result["account_name"],
                rule_result["vat_deduction_type"],
                rule_result["non_deduct_reason"],
                rule_result["is_vehicle_expense"],
                status_code,
            ),
        )
        tx_id = int(cursor.lastrowid)
        wf: Optional[Dict[str, Any]] = None
        if not parsed.is_cancel:
            wf = await run_transaction_workflow(
                cursor,
                tx_id=tx_id,
                llm_infer_fn=(
                    _offline_llm_fallback
                    if is_uncertain_item_merchant(parsed.raw_merchant_name)
                    else None
                ),
            )
        elif status_code == "SMS_ONLY":
            auto_process_negative_cancellations(cursor)
            cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
            refreshed = cursor.fetchone()
            if refreshed is not None:
                rule_result = {
                    "account_code": refreshed["account_code"],
                    "account_name": refreshed["account_name"],
                    "vat_deduction_type": refreshed["vat_deduction_type"],
                    "non_deduct_reason": refreshed["non_deduct_reason"],
                    "is_vehicle_expense": bool(refreshed["is_vehicle_expense"]),
                    "require_memo_prompt": False,
                }
        conn.commit()

        if rule_result["require_memo_prompt"] and not parsed.is_cancel:
            background_tasks.add_task(send_telegram_memo_prompt, tx_id, parsed, rule_result)

        return {
            "status": "recorded",
            "tx_id": tx_id,
            "merchant": parsed.raw_merchant_name,
            "amount": parsed.total_amount,
            "account_code": wf["account_code"] if wf else rule_result["account_code"],
            "account_name": wf["account_name"] if wf else rule_result["account_name"],
            "vat_deduction_type": (
                wf["vat_deduction_type"] if wf else rule_result["vat_deduction_type"]
            ),
            "is_vehicle_expense": (
                wf["is_vehicle_expense"] if wf else rule_result["is_vehicle_expense"]
            ),
            "reconcile_status": status_code,
            "canceled_original_tx_id": canceled_orig_id,
            "workflow_status": wf["status"] if wf else "CANCELED",
            "workflow_nodes": wf["visited_nodes"] if wf else [],
            "checkpoint_id": wf["checkpoint_id"] if wf else None,
        }
    finally:
        conn.close()


@app.post("/api/v1/webhooks/push")
async def receive_card_app_push_webhook(
    payload: AppPushWebhookPayload,
    background_tasks: BackgroundTasks,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Webhook endpoint receiving Android NotificationListenerService card push alerts (e.g. Woori WON Card)."""
    _verify_api_key(x_api_key, sololedger_api_key)

    combined_text = "\n".join(
        part.strip() for part in (payload.title or "", payload.body or "") if part and part.strip()
    )
    try:
        parsed = parse_korean_card_sms(
            combined_text,
            fallback_time=payload.received_at,
            card_hint=payload.card_hint,
        )
    except ValueError as e:
        return {"status": "ignored", "reason": str(e), "package_name": payload.package_name}

    if not is_allowed_corporate_card(parsed.card_last4, raw_text=combined_text):
        return {
            "status": "ignored",
            "reason": "Blocked personal or unregistered card in corporate card mode.",
            "card_last4": parsed.card_last4,
            "package_name": payload.package_name,
        }

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT tx_id FROM card_transactions
            WHERE raw_merchant_name = ? AND total_amount = ? AND transacted_at = ?
            """,
            (parsed.raw_merchant_name, parsed.total_amount, parsed.transacted_at),
        )
        existing = cursor.fetchone()
        if existing:
            return {"status": "duplicate_skipped", "tx_id": existing[0]}

        rule_result = evaluate_tax_rules(cursor, parsed.raw_merchant_name)
        supply_value, vat_amount = calculate_supply_and_vat(
            parsed.total_amount, rule_result["vat_deduction_type"]
        )
        canceled_orig_id: Optional[int] = None
        if parsed.is_cancel:
            cancel_match = cancel_matching_draft_for_realtime_sms(
                cursor,
                card_last4=parsed.card_last4,
                cancel_amount=parsed.total_amount,
                raw_merchant_name=parsed.raw_merchant_name,
                approval_no=parsed.approval_no,
                transacted_at=parsed.transacted_at,
            )
            canceled_orig_id = cancel_match["canceled_draft_tx_id"]
            status_code = (
                "SMS_ONLY" if cancel_match["should_record_active_offset"] else "CANCELED"
            )
        else:
            status_code = "SMS_ONLY"

        cursor.execute(
            """
            INSERT INTO card_transactions (
                card_last4, approval_no, transacted_at, raw_merchant_name,
                total_amount, supply_value, vat_amount,
                account_code, account_name, vat_deduction_type,
                non_deduct_reason, is_vehicle_expense, reconcile_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parsed.card_last4,
                parsed.approval_no,
                parsed.transacted_at,
                parsed.raw_merchant_name,
                parsed.total_amount,
                supply_value,
                vat_amount,
                rule_result["account_code"],
                rule_result["account_name"],
                rule_result["vat_deduction_type"],
                rule_result["non_deduct_reason"],
                rule_result["is_vehicle_expense"],
                status_code,
            ),
        )
        tx_id = int(cursor.lastrowid)
        wf: Optional[Dict[str, Any]] = None
        if not parsed.is_cancel:
            wf = await run_transaction_workflow(
                cursor,
                tx_id=tx_id,
                llm_infer_fn=(
                    _offline_llm_fallback
                    if is_uncertain_item_merchant(parsed.raw_merchant_name)
                    else None
                ),
            )
        elif status_code == "SMS_ONLY":
            auto_process_negative_cancellations(cursor)
            cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
            refreshed = cursor.fetchone()
            if refreshed is not None:
                rule_result = {
                    "account_code": refreshed["account_code"],
                    "account_name": refreshed["account_name"],
                    "vat_deduction_type": refreshed["vat_deduction_type"],
                    "non_deduct_reason": refreshed["non_deduct_reason"],
                    "is_vehicle_expense": bool(refreshed["is_vehicle_expense"]),
                    "require_memo_prompt": False,
                }
        conn.commit()

        if rule_result["require_memo_prompt"] and not parsed.is_cancel:
            background_tasks.add_task(send_telegram_memo_prompt, tx_id, parsed, rule_result)

        return {
            "status": "recorded",
            "tx_id": tx_id,
            "card_last4": parsed.card_last4,
            "merchant": parsed.raw_merchant_name,
            "amount": parsed.total_amount,
            "account_code": wf["account_code"] if wf else rule_result["account_code"],
            "account_name": wf["account_name"] if wf else rule_result["account_name"],
            "vat_deduction_type": (
                wf["vat_deduction_type"] if wf else rule_result["vat_deduction_type"]
            ),
            "is_vehicle_expense": (
                wf["is_vehicle_expense"] if wf else rule_result["is_vehicle_expense"]
            ),
            "reconcile_status": status_code,
            "canceled_original_tx_id": canceled_orig_id,
            "workflow_status": wf["status"] if wf else "CANCELED",
            "workflow_nodes": wf["visited_nodes"] if wf else [],
            "checkpoint_id": wf["checkpoint_id"] if wf else None,
        }
    finally:
        conn.close()


@app.post("/api/v1/webhooks/telegram")
async def receive_telegram_webhook(
    update: Dict[str, Any] = Body(...),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Webhook endpoint handling Telegram Bot (@SoloLedgerBot) callbacks and memo replies."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        result = handle_telegram_update(cursor, update)
        if result.get("tx_id"):
            sync_linked_negative_cancellations_for_tx(cursor, int(result["tx_id"]))
            auto_process_negative_cancellations(cursor)
            result["workflow_checkpoint"] = sync_checkpoint_from_ledger(
                cursor, int(result["tx_id"])
            )
        conn.commit()
        return result
    finally:
        conn.close()


@app.post("/api/v1/receipts/upload")
async def upload_receipt_endpoint(
    request: ReceiptUploadRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Upload a receipt image, deduplicate by SHA-256, parse via Vision OCR, and link to ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    try:
        file_bytes = base64.b64decode(request.file_content_b64)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid base64 file content: {e}") from e

    if not file_bytes:
        raise HTTPException(status_code=400, detail="Empty receipt file content.")

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            result = await process_and_link_receipt(
                cursor,
                file_bytes=file_bytes,
                original_file_name=request.file_name,
                source_channel=request.source_channel,
                explicit_tx_id=request.tx_id,
                explicit_card_last4=request.card_last4,
                manual_merchant_name=request.manual_merchant_name,
                manual_total_amount=request.manual_total_amount,
                manual_transacted_at=request.manual_transacted_at,
                manual_account_code=request.manual_account_code,
                manual_memo=request.manual_memo,
                ocr_override=request.ocr_override,
            )
            wf_ckpt = None
            if result.get("tx_id") is not None:
                linked_tx_id = int(result["tx_id"])
                sync_linked_negative_cancellations_for_tx(cursor, linked_tx_id)
                auto_process_negative_cancellations(cursor)
                wf_ckpt = sync_checkpoint_from_ledger(cursor, linked_tx_id)
            conn.commit()
            status_code_str = (
                "pending_manual_link" if result.get("requires_manual_link") else "archived"
            )
            return {"status": status_code_str, **result, "workflow_checkpoint": wf_ckpt}
        except DuplicateReceiptError as dup_err:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "duplicate_receipt",
                    "message": str(dup_err),
                    "file_hash_sha256": dup_err.file_hash,
                    "existing_receipt_id": dup_err.existing_receipt_id,
                },
            ) from dup_err
        except ValueError as val_err:
            raise HTTPException(status_code=404, detail=str(val_err)) from val_err
    finally:
        conn.close()


@app.get("/api/v1/receipts")
async def list_receipts(
    unlinked_only: bool = Query(default=False),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """List archived receipt OCR metadata records (optionally filtering unlinked pending receipts)."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        if unlinked_only:
            cursor.execute(
                "SELECT * FROM receipt_ocr_metadata WHERE tx_id IS NULL ORDER BY receipt_id DESC"
            )
        else:
            cursor.execute("SELECT * FROM receipt_ocr_metadata ORDER BY receipt_id DESC")
        rows = []
        for r in cursor.fetchall():
            d = dict(r)
            rid = int(d["receipt_id"])
            d["receipt_file_url"] = f"/api/v1/receipts/{rid}/file"
            rows.append(d)
        return {"count": len(rows), "items": rows}
    finally:
        conn.close()


def _build_receipt_binary_response(raw: bytes, name_hint: str) -> Response:
    """Build HTTP Response with safe Content-Type and CSP headers for an archived receipt file."""
    detected = detect_receipt_mime_type(raw, name_hint)
    headers: Dict[str, str] = {}
    if detected.startswith("text/html"):
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        )
    elif detected not in (
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/heic",
        "application/pdf",
    ):
        detected = "text/plain; charset=utf-8"
    return Response(content=raw, media_type=detected, headers=headers)


@app.get("/api/v1/receipts/{receipt_id}/file")
async def serve_receipt_by_id_endpoint(receipt_id: int):
    """Serve an archived receipt file (including unlinked pending receipts) by receipt_id."""
    _verify_read_access()
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT original_file_path, archived_file_name FROM receipt_ocr_metadata WHERE receipt_id = ?",
            (receipt_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Receipt #{receipt_id} not found.")
        raw = resolve_archived_receipt_bytes(
            row["original_file_path"],
            row["archived_file_name"],
        )
        if raw is None:
            raise HTTPException(status_code=404, detail="Receipt file not found on disk.")
        name_hint = str(row["archived_file_name"] or row["original_file_path"] or "receipt.jpg")
        return _build_receipt_binary_response(raw, name_hint)
    finally:
        conn.close()


@app.post("/api/v1/receipts/{receipt_id}/link")
async def link_pending_receipt_endpoint(
    receipt_id: int,
    request: ReceiptLinkRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Link an archived pending receipt to an existing transaction or manual merchant/amount."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            outcome = await link_pending_receipt_to_ledger(
                cursor,
                receipt_id=receipt_id,
                explicit_tx_id=request.tx_id,
                merchant_name=request.merchant_name,
                total_amount=request.total_amount,
                transacted_at=request.transacted_at,
                card_last4=request.card_last4,
                biz_reg_no=request.biz_reg_no,
                approval_no=request.approval_no,
                account_code=request.account_code,
                counterparty_info=request.counterparty_info,
            )
            linked_tx_id = int(outcome["tx_id"])
            sync_linked_negative_cancellations_for_tx(cursor, linked_tx_id)
            auto_process_negative_cancellations(cursor)
            wf_ckpt = sync_checkpoint_from_ledger(cursor, linked_tx_id)
            conn.commit()
            return {**outcome, "workflow_checkpoint": wf_ckpt}
        except LookupError as not_found_err:
            raise HTTPException(status_code=404, detail=str(not_found_err)) from not_found_err
        except ValueError as bad_req_err:
            raise HTTPException(status_code=400, detail=str(bad_req_err)) from bad_req_err
    finally:
        conn.close()


@app.post("/api/v1/merchants/verify")
async def verify_merchant_endpoint(
    request: MerchantVerifyRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Verify merchant business registration status via 30-day TTL cache or NTS API."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            status = await get_or_verify_merchant(
                cursor,
                biz_reg_no=request.biz_reg_no,
                merchant_name=request.merchant_name,
                default_account_code=request.default_account_code,
                force_refresh=request.force_refresh,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        updated_tx_count = apply_merchant_tax_status_to_ledger(cursor, status)
        conn.commit()
        return {
            "status": "verified",
            "merchant": status.model_dump(),
            "updated_transactions": updated_tx_count,
        }
    finally:
        conn.close()


@app.get("/api/v1/merchants")
async def list_merchants(
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """List cached merchants and their NTS verification status."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM merchants ORDER BY nts_verified_at DESC")
        rows = [dict(r) for r in cursor.fetchall()]
        return {"count": len(rows), "items": rows}
    finally:
        conn.close()


@app.post("/api/v1/reconcile")
async def reconcile_transactions(
    request: ReconcileBatchRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Batch reconcile Hometax or OCR records against the card_transactions ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        results = [reconcile_single_item(cursor, item) for item in request.items]
        cancel_summary = auto_process_negative_cancellations(cursor)
        conn.commit()
        return {
            "status": "reconciled",
            "count": len(results),
            "auto_canceled_summary": cancel_summary,
            "results": results,
        }
    finally:
        conn.close()


@app.post("/api/v1/imports/hometax-csv")
async def import_hometax_csv_endpoint(
    request: HometaxCsvImportRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Import Hometax or corporate card purchase CSV (UTF-8 / CP949) and run 3-stage reconciliation."""
    _verify_api_key(x_api_key, sololedger_api_key)
    if request.csv_content_b64:
        try:
            raw_bytes = base64.b64decode(request.csv_content_b64)
            csv_text = decode_csv_bytes(raw_bytes)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid base64 CSV payload: {e}") from e
    elif request.csv_text:
        csv_text = request.csv_text
    else:
        raise HTTPException(
            status_code=400, detail="Either csv_content_b64 or csv_text must be provided."
        )

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        outcome = import_and_reconcile_hometax_csv(cursor, csv_text)
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.get("/api/v1/analytics/vehicle-limit")
async def vehicle_limit_endpoint(
    year: int = Query(default_factory=lambda: datetime.now().year),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Query cumulative corporate passenger car expense vs. the 15,000,000 KRW annual limit."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        return get_vehicle_expense_summary(cursor, year=year)
    finally:
        conn.close()


@app.post("/api/v1/audits/tax-pack/{year_month}")
async def pre_export_tax_audit_endpoint(
    year_month: str,
    request: Optional[TaxAuditRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Run the Phase 8 pre-export parallel tax audit fan-out/join graph for YYYYMM."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            report = await run_pre_export_tax_audit(
                cursor,
                year_month=year_month,
                request=request,
            )
            conn.commit()
            return report
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        conn.close()


@app.post("/api/v1/workflows/transactions/{tx_id}/run")
async def run_transaction_workflow_endpoint(
    tx_id: int,
    request: Optional[WorkflowRunRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Execute the Phase 8 lightweight transaction resolution state graph."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            outcome = await run_transaction_workflow(cursor, tx_id=tx_id, request=request)
            conn.commit()
            return outcome
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        conn.close()


@app.post("/api/v1/workflows/transactions/{tx_id}/resume")
async def resume_transaction_workflow_endpoint(
    tx_id: int,
    request: WorkflowResumeRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Resume an interrupted transaction workflow checkpoint with human clarification."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            outcome = await resume_transaction_workflow(cursor, tx_id=tx_id, request=request)
            conn.commit()
            return outcome
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        conn.close()


@app.get("/api/v1/workflows/merchants/queue")
async def list_merchant_classification_queue_endpoint(
    status_filter: str = Query(default="ALL"),
    year_month: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """List unclassified ('999') merchant clusters and AI/rule classification recommendations."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            return list_merchant_classification_queue(
                cursor,
                status_filter=status_filter,
                year_month=year_month,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        conn.close()


@app.post("/api/v1/workflows/merchants/batch-classify")
async def batch_classify_merchants_endpoint(
    request: Optional[MerchantBatchClassifyRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Run deduplicated Search-Grounded / rule batch classification across 999 merchant clusters."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            outcome = await run_batch_merchant_classification(cursor, request=request)
            conn.commit()
            return outcome
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        conn.close()


@app.post("/api/v1/workflows/merchants/review")
async def review_merchant_clusters_endpoint(
    request: MerchantClusterReviewRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Approve, exclude (900), or dismiss merchant classification review queue clusters."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            outcome = review_merchant_classification_clusters(cursor, request=request)
            conn.commit()
            return outcome
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        conn.close()


@app.get("/api/v1/analytics/bigquery-status")
async def bigquery_status_endpoint():
    """Return BigQuery project configuration and local ADC / gcloud readiness."""
    _verify_read_access()
    return get_bigquery_connection_status()


@app.post("/api/v1/analytics/bigquery-provision")
async def provision_bigquery_endpoint(
    request: Optional[BigQueryProvisionRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Provision BigQuery dataset and execute Property Graph DDL via ADC/gcloud token."""
    _verify_api_key(x_api_key, sololedger_api_key)
    req = request or BigQueryProvisionRequest()
    try:
        return provision_bigquery_dataset_and_graph(
            project_id=req.project_id,
            dataset_id=req.dataset_id,
            location=req.location,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (RuntimeError, httpx.HTTPError) as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@app.post("/api/v1/analytics/bigquery-export")
async def export_bigquery_property_graph_endpoint(
    request: Optional[BigQueryGraphExportRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Export ledger entities to BigQuery Property Graph NDJSON and run GQL risk analytics."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            return export_ledger_graph_to_bigquery(cursor, request=request)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except (RuntimeError, httpx.HTTPError) as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
    finally:
        conn.close()


@app.post("/api/v1/exports/tax-pack")
async def export_tax_pack_endpoint(
    request: TaxPackExportRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Run pre-export tax audit graph and generate CSV + normalized receipt ZIP bundle."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        pre_audit: Optional[Dict[str, Any]] = None
        try:
            if request.run_pre_audit:
                pre_audit = await run_pre_export_tax_audit(
                    cursor,
                    year_month=request.year_month,
                    request=TaxAuditRequest(
                        include_exported=request.force_reexport,
                        auto_revert_unverified_to_queue=request.strict_audit,
                    ),
                )
                if request.strict_audit and not pre_audit["ready_for_export"]:
                    conn.commit()
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "tax_audit_blocked",
                            "message": (
                                f"Pre-export tax audit detected "
                                f"{pre_audit['error_count']} error(s)."
                            ),
                            "pre_audit": pre_audit,
                        },
                    )
            outcome = generate_tax_accountant_pack(
                cursor,
                year_month=request.year_month,
                force_reexport=request.force_reexport,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        if pre_audit is not None:
            outcome["pre_audit"] = pre_audit
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.get("/api/v1/exports/tax-pack/history")
async def list_tax_pack_history_endpoint(
    year_month: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """List all generated tax accountant submission packages (current & historical runs)."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            return list_tax_pack_export_history(cursor, year_month=year_month)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        conn.close()


def _build_export_download_response(
    raw_bytes: bytes,
    utf8_name: str,
    ascii_name: str,
    media_type: str,
    dl_id: Optional[str] = None,
) -> Response:
    """Build HTTP attachment download response with optional JS progress/completion cookie."""
    encoded_name = quote(utf8_name)
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{encoded_name}"
        ),
        "Content-Length": str(len(raw_bytes)),
        "Cache-Control": "no-store",
    }
    resp = Response(content=raw_bytes, media_type=media_type, headers=headers)
    if dl_id and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", dl_id):
        resp.set_cookie(
            key=f"sl_dl_{dl_id}",
            value=f"ok|{len(raw_bytes)}|{encoded_name}",
            max_age=120,
            path="/",
            samesite="lax",
            httponly=False,
        )
    return resp


@app.get("/api/v1/exports/tax-pack/history/{export_id}/download")
async def download_tax_pack_history_item_endpoint(
    export_id: int,
    file_type: str = Query(default="zip", description="zip, csv, or excluded_csv"),
    dl_id: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Stream a previously generated ZIP, ledger CSV, or excluded CSV by historical export_id."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            raw_bytes, utf8_name, ascii_name, media_type = resolve_tax_export_file_bytes(
                cursor,
                file_type=file_type,
                export_id=export_id,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except LookupError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        conn.close()

    return _build_export_download_response(
        raw_bytes=raw_bytes,
        utf8_name=utf8_name,
        ascii_name=ascii_name,
        media_type=media_type,
        dl_id=dl_id,
    )


@app.get("/api/v1/exports/tax-pack/{year_month}/download")
async def download_tax_pack_zip_endpoint(
    year_month: str,
    force_reexport: bool = Query(default=False),
    auto_generate: bool = Query(default=True),
    dl_id: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Stream SoloLedger_세무증빙_{year_month}.zip (supporting local disk + GCS cold-start recovery)."""
    _verify_api_key(x_api_key, sololedger_api_key)
    if not re.fullmatch(r"\d{6}", year_month or ""):
        raise HTTPException(status_code=400, detail="Invalid year_month format (expected YYYYMM).")

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        raw_bytes: Optional[bytes] = None
        utf8_name = ""
        ascii_name = ""
        media_type = "application/zip"
        if not force_reexport:
            try:
                raw_bytes, utf8_name, ascii_name, media_type = resolve_tax_export_file_bytes(
                    cursor,
                    file_type="zip",
                    year_month=year_month,
                )
            except LookupError:
                raw_bytes = None

        if raw_bytes is None and (force_reexport or auto_generate):
            generate_tax_accountant_pack(
                cursor,
                year_month=year_month,
                force_reexport=True,
            )
            conn.commit()
            try:
                raw_bytes, utf8_name, ascii_name, media_type = resolve_tax_export_file_bytes(
                    cursor,
                    file_type="zip",
                    year_month=year_month,
                )
            except LookupError:
                raw_bytes = None
    finally:
        conn.close()

    if raw_bytes is None:
        raise HTTPException(status_code=404, detail=f"Tax pack ZIP not found for {year_month}.")

    return _build_export_download_response(
        raw_bytes=raw_bytes,
        utf8_name=utf8_name,
        ascii_name=ascii_name,
        media_type=media_type,
        dl_id=dl_id,
    )


@app.get("/api/v1/exports/tax-pack/{year_month}/csv")
async def download_tax_pack_csv_endpoint(
    year_month: str,
    force_reexport: bool = Query(default=False),
    auto_generate: bool = Query(default=True),
    dl_id: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Stream SoloLedger_기장원장_{year_month}.csv (UTF-8-BOM) separately."""
    _verify_api_key(x_api_key, sololedger_api_key)
    if not re.fullmatch(r"\d{6}", year_month or ""):
        raise HTTPException(status_code=400, detail="Invalid year_month format (expected YYYYMM).")

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        raw_bytes: Optional[bytes] = None
        utf8_name = ""
        ascii_name = ""
        media_type = "text/csv; charset=utf-8"
        if not force_reexport:
            try:
                raw_bytes, utf8_name, ascii_name, media_type = resolve_tax_export_file_bytes(
                    cursor,
                    file_type="csv",
                    year_month=year_month,
                )
            except LookupError:
                raw_bytes = None

        if raw_bytes is None and (force_reexport or auto_generate):
            generate_tax_accountant_pack(
                cursor,
                year_month=year_month,
                force_reexport=True,
            )
            conn.commit()
            try:
                raw_bytes, utf8_name, ascii_name, media_type = resolve_tax_export_file_bytes(
                    cursor,
                    file_type="csv",
                    year_month=year_month,
                )
            except LookupError:
                raw_bytes = None
    finally:
        conn.close()

    if raw_bytes is None:
        raise HTTPException(status_code=404, detail=f"Tax pack CSV not found for {year_month}.")

    return _build_export_download_response(
        raw_bytes=raw_bytes,
        utf8_name=utf8_name,
        ascii_name=ascii_name,
        media_type=media_type,
        dl_id=dl_id,
    )


@app.get("/api/v1/exports/tax-pack/{year_month}/excluded-csv")
async def download_tax_pack_excluded_csv_endpoint(
    year_month: str,
    dl_id: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Stream standalone excluded personal/household CSV for YYYYMM."""
    _verify_api_key(x_api_key, sololedger_api_key)
    if not re.fullmatch(r"\d{6}", year_month or ""):
        raise HTTPException(status_code=400, detail="Invalid year_month format (expected YYYYMM).")

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            raw_bytes, utf8_name, ascii_name, media_type = resolve_tax_export_file_bytes(
                cursor,
                file_type="excluded_csv",
                year_month=year_month,
            )
        except LookupError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        conn.close()

    return _build_export_download_response(
        raw_bytes=raw_bytes,
        utf8_name=utf8_name,
        ascii_name=ascii_name,
        media_type=media_type,
        dl_id=dl_id,
    )


@app.get("/api/v1/transactions")
async def list_transactions(
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """List recorded corporate card transactions ordered by transacted_at DESC."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM card_transactions ORDER BY transacted_at DESC, tx_id DESC")
        rows = [dict(r) for r in cursor.fetchall()]
        return {"count": len(rows), "items": rows}
    finally:
        conn.close()


@app.post("/api/v1/transactions/bulk-update")
async def bulk_update_transactions_endpoint(
    request: BulkTransactionUpdateRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Batch update account code and memo across multiple selected transactions."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        outcome = bulk_update_transactions(
            cursor,
            tx_ids=request.tx_ids,
            account_code=request.account_code,
            account_name=request.account_name,
            vat_deduction_type=request.vat_deduction_type,
            non_deduct_reason=request.non_deduct_reason,
            counterparty_info=request.counterparty_info,
            apply_to_same_merchant=request.apply_to_same_merchant,
        )
        for tid in outcome["updated_tx_ids"]:
            sync_checkpoint_from_ledger(cursor, int(tid))
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.post("/api/v1/transactions/bulk-delete")
async def bulk_delete_transactions_endpoint(
    request: BulkTransactionDeleteRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Batch delete test, duplicate, or invalid transactions from the ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        outcome = delete_transactions_by_ids(cursor, tx_ids=request.tx_ids)
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.post("/api/v1/transactions/auto-process-cancellations")
async def auto_process_cancellations_endpoint(
    request: Optional[AutoProcessCancellationsRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Automatically match and classify negative ('- 금액') cancelled/refunded card transactions."""
    _verify_api_key(x_api_key, sololedger_api_key)
    req = request or AutoProcessCancellationsRequest()
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            outcome = auto_process_negative_cancellations(
                cursor,
                year_month=req.year_month,
                unmatched_fallback_policy=req.unmatched_fallback_policy,
                lookback_days=req.lookback_days,
                force_resync=req.force_resync,
            )
            for item in outcome.get("items", []):
                sync_checkpoint_from_ledger(cursor, int(item["tx_id"]))
            conn.commit()
            return outcome
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


@app.delete("/api/v1/transactions/{tx_id}")
async def delete_single_transaction_endpoint(
    tx_id: int,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Delete a single transaction and its linked receipt/checkpoint metadata."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        outcome = delete_transactions_by_ids(cursor, tx_ids=[tx_id])
        if outcome["deleted_count"] == 0:
            raise HTTPException(status_code=404, detail=f"Transaction #{tx_id} not found.")
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.patch("/api/v1/transactions/{tx_id}")
async def patch_transaction_endpoint(
    tx_id: int,
    request: TransactionUpdateRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Update a transaction's account classification, VAT deduction status, or memo."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            updated = update_transaction_classification(
                cursor,
                tx_id=tx_id,
                account_code=request.account_code,
                account_name=request.account_name,
                vat_deduction_type=request.vat_deduction_type,
                non_deduct_reason=request.non_deduct_reason,
                counterparty_info=request.counterparty_info,
                apply_to_same_merchant=request.apply_to_same_merchant,
            )
            sync_checkpoint_from_ledger(cursor, tx_id)
            conn.commit()
            return {"status": "updated", "transaction": updated}
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        conn.close()


@app.get("/api/v1/transactions/{tx_id}/receipt")
async def get_transaction_receipt_detail(tx_id: int):
    """Return electronic card sales slip details and attached receipt metadata for a transaction."""
    _verify_read_access()
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM card_transactions WHERE tx_id = ?", (tx_id,))
        tx_row = cursor.fetchone()
        if tx_row is None:
            raise HTTPException(status_code=404, detail=f"Transaction #{tx_id} not found.")
        tx_dict = dict(tx_row)

        cursor.execute(
            """
            SELECT * FROM receipt_ocr_metadata
            WHERE tx_id = ?
            ORDER BY receipt_id DESC
            LIMIT 1
            """,
            (tx_id,),
        )
        rec_row = cursor.fetchone()
        rec_dict = dict(rec_row) if rec_row else None

        has_file = False
        is_renderable_image = False
        archived_name = rec_dict["archived_file_name"] if rec_dict else None
        line_items_list = []
        marketplace_seller = None
        if rec_dict:
            raw_li = rec_dict.get("line_items_json")
            if raw_li:
                try:
                    parsed_li = json.loads(str(raw_li))
                    if isinstance(parsed_li, list):
                        line_items_list = [r for r in parsed_li if isinstance(r, dict)]
                except Exception:
                    pass
            raw_ocr_meta = rec_dict.get("raw_ocr_response")
            if raw_ocr_meta:
                try:
                    parsed_meta = json.loads(str(raw_ocr_meta))
                    if isinstance(parsed_meta, dict) and parsed_meta.get("marketplace_seller"):
                        marketplace_seller = str(parsed_meta["marketplace_seller"]).strip() or None
                except Exception:
                    pass
            raw_receipt = resolve_archived_receipt_bytes(
                rec_dict.get("original_file_path"),
                archived_name,
            )
            if raw_receipt is not None:
                has_file = True
                det_mime = detect_receipt_mime_type(
                    raw_receipt,
                    str(archived_name or rec_dict.get("original_file_path") or ""),
                )
                if det_mime.startswith("image/"):
                    is_renderable_image = True

        card_code = str(tx_dict.get("card_last4") or "0000")
        print_title = build_receipt_print_title(
            tx_id=tx_id,
            transacted_at=str(tx_dict["transacted_at"]),
            card_last4=card_code,
            merchant_name=str(tx_dict["raw_merchant_name"]),
            account_name=str(tx_dict["account_name"]),
            total_amount=int(tx_dict["total_amount"]),
        )
        statement_print_title = print_title.replace("매출전표_", "거래명세서_", 1)
        return {
            "tx_id": tx_id,
            "card_last4": card_code,
            "card_label": format_card_label(card_code),
            "card_folder": sanitize_card_folder_name(card_code),
            "print_title": print_title,
            "statement_print_title": statement_print_title,
            "transacted_at": tx_dict["transacted_at"],
            "approval_no": tx_dict.get("approval_no"),
            "raw_merchant_name": tx_dict["raw_merchant_name"],
            "biz_reg_no": tx_dict.get("biz_reg_no"),
            "marketplace_seller": marketplace_seller,
            "total_amount": int(tx_dict["total_amount"]),
            "supply_value": int(tx_dict["supply_value"]),
            "vat_amount": int(tx_dict["vat_amount"]),
            "account_code": tx_dict["account_code"],
            "account_name": tx_dict["account_name"],
            "vat_deduction_type": tx_dict["vat_deduction_type"],
            "non_deduct_reason": tx_dict.get("non_deduct_reason"),
            "counterparty_info": tx_dict.get("counterparty_info"),
            "reconcile_status": tx_dict["reconcile_status"],
            "has_receipt_file": has_file,
            "is_renderable_image": is_renderable_image,
            "archived_file_name": archived_name,
            "line_items": line_items_list,
            "receipt_file_url": f"/api/v1/transactions/{tx_id}/receipt-file" if has_file else None,
        }
    finally:
        conn.close()


@app.post("/api/v1/transactions/{tx_id}/statement")
async def save_transaction_statement_endpoint(
    tx_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Generate an electronic Transaction Statement (거래명세서) or attach a statement file for tx_id."""
    _verify_api_key(x_api_key, sololedger_api_key)
    item_name = str(payload.get("item_name") or "").strip() or None
    account_code = str(payload.get("account_code") or "").strip() or None
    file_name = str(payload.get("file_name") or "").strip() or None
    file_bytes: Optional[bytes] = None
    if payload.get("file_content_b64"):
        try:
            file_bytes = base64.b64decode(str(payload["file_content_b64"]))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {e}") from e

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        try:
            outcome = generate_electronic_statement_for_tx(
                cursor,
                tx_id=tx_id,
                item_name=item_name,
                account_code=account_code,
                file_bytes=file_bytes,
                file_name=file_name,
            )
            sync_checkpoint_from_ledger(cursor, tx_id)
            conn.commit()
            return outcome
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        conn.close()


@app.get("/api/v1/transactions/{tx_id}/receipt-file")
async def serve_transaction_receipt_file(tx_id: int):
    """Serve the archived receipt file (image, PDF, or text) linked to a transaction."""
    _verify_read_access()
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT original_file_path, archived_file_name
            FROM receipt_ocr_metadata
            WHERE tx_id = ?
            ORDER BY receipt_id DESC
            LIMIT 1
            """,
            (tx_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"No receipt attached to #{tx_id}.")

        raw = resolve_archived_receipt_bytes(
            row["original_file_path"],
            row["archived_file_name"],
        )
        if raw is None:
            raise HTTPException(status_code=404, detail="Receipt file not found on disk.")

        name_hint = str(row["archived_file_name"] or row["original_file_path"] or "")
        return _build_receipt_binary_response(raw, name_hint)
    finally:
        conn.close()


@app.get("/api/v1/dashboard/summary")
async def dashboard_summary_endpoint(
    year_month: Optional[str] = Query(default=None),
    year: Optional[int] = Query(default=None),
    quarter: Optional[str] = Query(default=None),
    card_last4: Optional[str] = Query(default=None),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    account_code: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Return aggregated dashboard summary metrics, per-card breakdown, and vehicle limit."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        return build_dashboard_summary(
            cursor,
            year_month=year_month,
            year=year,
            card_last4=card_last4,
            start_date=start_date,
            end_date=end_date,
            account_code=account_code,
            quarter=quarter,
        )
    finally:
        conn.close()


@app.post("/api/v1/cloud/jobs/email-sync")
async def cloud_email_sync_job_endpoint(
    request: Optional[CloudEmailSyncJobRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
    x_cloudscheduler_secret: Optional[str] = Header(default=None),
):
    """Cloud Scheduler endpoint to execute one-shot IMAP order email sync across companies."""
    _verify_cloud_job_auth(x_api_key, sololedger_api_key, x_cloudscheduler_secret)
    req = request or CloudEmailSyncJobRequest()
    primary_cid = settings.active_company_id
    per_company: Dict[str, Any] = {}
    for cid in COMPANY_IDS:
        with company_scope(cid):
            init_db()
            conn = get_connection()
            cursor = conn.cursor()
            try:
                per_company[cid] = run_cloud_email_sync_job(
                    cursor,
                    lookback_days=req.lookback_days,
                    max_messages=req.max_messages,
                    backup_after_sync=req.backup_after_sync,
                )
            finally:
                conn.close()
    primary_res = dict(per_company[primary_cid])
    primary_res["companies"] = per_company
    return primary_res


@app.post("/api/v1/cloud/jobs/snapshot-backup")
async def cloud_snapshot_backup_job_endpoint(
    request: Optional[CloudSnapshotBackupRequest] = Body(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
    x_cloudscheduler_secret: Optional[str] = Header(default=None),
):
    """Cloud Scheduler endpoint to upload hot SQLite snapshots for all companies to StorageBackend."""
    _verify_cloud_job_auth(x_api_key, sololedger_api_key, x_cloudscheduler_secret)
    req = request or CloudSnapshotBackupRequest()
    primary_cid = settings.active_company_id
    all_backups = backup_all_companies_to_storage(include_dated=True)
    backup_res = dict(all_backups[primary_cid])
    backup_res["companies"] = all_backups
    if req.verify_archive_keys:
        store = get_storage_backend()
        backup_res["archive_keys_count"] = len(store.list_keys())
    return backup_res


@app.get("/api/v1/cloud/sync/fingerprint")
async def cloud_sync_fingerprint_endpoint(
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Return version, transaction counts, totals, and SHA-256 of this instance's ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    return await asyncio.to_thread(get_local_ledger_fingerprint)


@app.get("/api/v1/cloud/sync/status")
async def cloud_sync_status_endpoint(
    cloud_url: Optional[str] = Query(default=None),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Compare local PC version and ledger state against live Cloud Run instance."""
    _verify_api_key(x_api_key, sololedger_api_key)
    try:
        return await asyncio.to_thread(get_cloud_sync_status, cloud_url=cloud_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/v1/cloud/sync/export-snapshot")
async def cloud_sync_export_snapshot_endpoint(
    include_configs: bool = Query(default=True),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Export a consistent SQLite hot backup (base64 + SHA-256) and runtime configs."""
    _verify_api_key(x_api_key, sololedger_api_key)

    def _export() -> Dict[str, Any]:
        snap_bytes = export_consistent_sqlite_bytes()
        sha_hex = hashlib.sha256(snap_bytes).hexdigest()
        cfgs = read_local_runtime_configs_dict() if include_configs else {}
        fp = get_local_ledger_fingerprint()
        return {
            "version": __version__,
            "sha256": sha_hex,
            "size_bytes": len(snap_bytes),
            "sqlite_base64": base64.b64encode(snap_bytes).decode("ascii"),
            "configs": cfgs,
            "fingerprint": fp,
        }

    return await asyncio.to_thread(_export)


@app.post("/api/v1/cloud/sync/apply-snapshot")
async def cloud_sync_apply_snapshot_endpoint(
    request: CloudSyncApplySnapshotRequest,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Blocked by policy: Cloud main program rejects incoming PC data overwrite requests."""
    _verify_api_key(x_api_key, sololedger_api_key)
    _ = request
    raise HTTPException(
        status_code=403,
        detail=(
            "클라우드 본프로그램 보호 정책에 의해 PC 데이터의 클라우드 동기화(덮어쓰기)가 차단되어 있습니다. "
            "본프로그램은 클라우드에서 운영되며, PC 디버깅 버전에서 클라우드 데이터를 가져오는(Cloud → PC) "
            "단방향 동기화만 허용됩니다."
        ),
    )


@app.post("/api/v1/cloud/sync/push")
async def cloud_sync_push_endpoint(
    request: CloudSyncActionRequest = Body(default_factory=CloudSyncActionRequest),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Blocked by policy: PC -> Cloud push is disabled to protect Cloud main ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    try:
        return await asyncio.to_thread(
            push_local_snapshot_to_cloud,
            cloud_url=request.cloud_url,
            sync_configs=request.sync_configs,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.post("/api/v1/cloud/sync/pull")
async def cloud_sync_pull_endpoint(
    request: CloudSyncActionRequest = Body(default_factory=CloudSyncActionRequest),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Pull Cloud Run main ledger snapshot into local PC debug environment (one-way Cloud -> PC)."""
    _verify_api_key(x_api_key, sololedger_api_key)
    if settings.cloud_mode:
        raise HTTPException(
            status_code=403,
            detail=(
                "현재 서버는 클라우드 본프로그램이므로 외부 원장 가져오기(덮어쓰기)가 차단되어 있습니다. "
                "PC 디버깅 버전에서만 클라우드 데이터를 동기화할 수 있습니다."
            ),
        )
    try:
        return await asyncio.to_thread(
            pull_cloud_snapshot_to_local,
            cloud_url=request.cloud_url,
            sync_configs=request.sync_configs,
            company_scope_mode=request.company_scope,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"클라우드 원장 가져오기 실패: {exc}") from exc


@app.post("/api/v1/system/backup-nas")
async def backup_nas_endpoint(
    request: NasBackupRequest = Body(default_factory=NasBackupRequest),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Safely back up the active SQLite database and mirror receipt archives to NAS storage."""
    _verify_api_key(x_api_key, sololedger_api_key)
    target_dir: Optional[Path] = None
    if request.nas_dir:
        if settings.is_production:
            raw_dir = request.nas_dir.strip()
            if raw_dir.startswith("\\\\") or raw_dir.startswith("//"):
                raise HTTPException(
                    status_code=400,
                    detail="Arbitrary UNC path overrides are disabled in production.",
                )
            configured_root = settings.nas_backup_dir.resolve(strict=False)
            requested_root = Path(raw_dir).resolve(strict=False)
            if requested_root != configured_root and configured_root not in requested_root.parents:
                raise HTTPException(
                    status_code=400,
                    detail="NAS backup path override outside SOLOLEDGER_NAS_DIR is blocked in production.",
                )
        target_dir = Path(request.nas_dir)
    return sync_to_nas(target_nas_dir=target_dir)


@app.post("/api/v1/system/seed-demo")
async def seed_demo_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Seed realistic test/demo corporate card transactions and sample receipts."""
    _verify_api_key(x_api_key, sololedger_api_key)
    if settings.is_production:
        raise HTTPException(status_code=403, detail="Demo seeding is disabled in production.")
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        ym = payload.get("year_month") if isinstance(payload, dict) else None
        outcome = seed_demo_transactions(cursor, year_month=ym)
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.post("/api/v1/system/reset-test")
async def reset_test_endpoint(
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Clear all transactions, receipts, and cached merchants from the test ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    if settings.is_production:
        raise HTTPException(status_code=403, detail="Ledger reset is disabled in production.")
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        outcome = reset_test_ledger(cursor)
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.post("/api/v1/system/import-phone-sms")
async def import_phone_sms_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Fetch card SMS messages from connected USB Android phone via ADB and import into ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        limit = int(payload.get("limit", 30)) if isinstance(payload, dict) else 30
        serial = payload.get("device_serial") if isinstance(payload, dict) else None
        raw_adb = payload.get("raw_adb_output") if isinstance(payload, dict) else None
        outcome = import_phone_sms_to_ledger(
            cursor,
            limit=limit,
            device_serial=serial,
            raw_adb_output=raw_adb,
        )
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.post("/api/v1/system/reapply-rules")
@app.post("/api/v1/transactions/reapply-rules", include_in_schema=False)
async def reapply_rules_endpoint(
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Re-apply expanded Firefly III tax rules and Ledgerline smart default memos to ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        dedup_res = deduplicate_ledger_transactions(cursor)
        outcome = reapply_tax_rules_to_ledger(cursor)
        outcome["deduplicated_count"] = dedup_res["merged_count"]
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.get("/api/v1/system/corp-card-policy")
async def get_corp_card_policy_endpoint():
    """Return active corporate card dedicated mode policy and registered corporate cards."""
    _verify_read_access()
    policy = load_corp_card_policy()
    return {
        **policy,
        "issuer_presets": CORP_CARD_ISSUER_PREFIX,
    }


@app.post("/api/v1/system/corp-card-policy")
async def update_corp_card_policy_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Update corporate card mode settings and optionally register a corporate card."""
    _verify_api_key(x_api_key, sololedger_api_key)
    updates: Dict[str, Any] = {}
    for bool_key in (
        "corp_only_mode",
        "strict_registered_only",
        "block_unmatched_email_orders",
        "auto_register_on_statement_upload",
    ):
        if bool_key in payload:
            updates[bool_key] = bool(payload[bool_key])
    if "blocked_personal_cards" in payload and isinstance(payload["blocked_personal_cards"], list):
        updates["blocked_personal_cards"] = payload["blocked_personal_cards"]

    policy = save_corp_card_policy(updates) if updates else load_corp_card_policy()
    if payload.get("card_last4"):
        try:
            policy = register_corp_card(
                card_last4=str(payload["card_last4"]),
                issuer=str(payload.get("issuer") or "CORP"),
                label=str(payload.get("label") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "status": "updated",
        **policy,
        "issuer_presets": CORP_CARD_ISSUER_PREFIX,
    }


@app.delete("/api/v1/system/corp-cards/{card_last4}")
async def delete_corp_card_endpoint(
    card_last4: str,
    add_to_blocked: bool = Query(default=False),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Remove a registered corporate card from the allowlist."""
    _verify_api_key(x_api_key, sololedger_api_key)
    policy = remove_corp_card(card_last4, add_to_blocked=bool(add_to_blocked))
    return {
        "status": "removed",
        **policy,
        "issuer_presets": CORP_CARD_ISSUER_PREFIX,
    }


@app.get("/api/v1/system/engineering-graph")
async def engineering_graph_status_endpoint(full: bool = Query(default=False)):
    """Verify and return SoloLedger multi-layer code/runtime/schema/graph integrity."""
    _verify_read_access()
    report = verify_engineering_graph()
    payload: Dict[str, Any] = {
        "passed": report["passed"],
        "errors": report["errors"],
        "summary": report["summary"],
        "mermaid": report["mermaid"],
    }
    if full:
        payload["graph"] = report["graph"]
    return payload


@app.get("/api/v1/scraper/targets")
async def list_scraper_targets_endpoint():
    """List supported card issuer, Hometax, Credit Finance Assoc., and e-commerce scraper targets."""
    return {"count": len(SUPPORTED_SCRAPER_TARGETS), "targets": SUPPORTED_SCRAPER_TARGETS}


@app.get("/api/v1/scraper/coupang-script")
async def get_coupang_extractor_script_endpoint(request: Request):
    """Return 1-click browser console script for extracting Coupang order list & receipts."""
    _verify_read_access()
    base_url = str(request.base_url).rstrip("/") if request and request.base_url else "http://127.0.0.1:8000"
    if "testserver" in base_url:
        base_url = "http://127.0.0.1:8000"
    script = build_coupang_browser_extractor_script(
        api_url=base_url,
        api_key=settings.api_key,
    )
    return {
        "portal": "COUPANG",
        "target_url": SUPPORTED_SCRAPER_TARGETS["COUPANG"]["url"],
        "script": script,
    }


@app.post("/api/v1/scraper/coupang-auto-crawl")
async def coupang_auto_crawl_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Launch persistent local browser session via CDP, auto-collect Coupang orders, and match."""
    _verify_api_key(x_api_key, sololedger_api_key)
    max_wait = int(payload.get("max_wait_sec", 240)) if isinstance(payload, dict) else 240

    def _run_sync() -> Dict[str, Any]:
        init_db()
        conn = get_connection()
        cursor = conn.cursor()
        try:
            res = auto_crawl_coupang_orders(cursor, max_wait_sec=max_wait)
            conn.commit()
            return res
        finally:
            conn.close()

    return await asyncio.to_thread(_run_sync)


@app.post("/api/v1/scraper/coupang-reconcile-backup")
async def coupang_reconcile_backup_endpoint(
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Re-reconcile previously saved archive/coupang_orders_auto.json against the ledger."""
    _verify_api_key(x_api_key, sololedger_api_key)
    backup_path = settings.archive_dir / "coupang_orders_auto.json"
    if not backup_path.exists():
        return {
            "status": "not_found",
            "message": (
                "아직 저장된 쿠팡 자동수집 백업 파일(coupang_orders_auto.json)이 없습니다. "
                "먼저 자동 크롤링을 실행해 주세요."
            ),
            "matched_orders": 0,
        }
    raw_content = backup_path.read_text(encoding="utf-8", errors="replace")

    def _run_rematch() -> Dict[str, Any]:
        init_db()
        conn = get_connection()
        cursor = conn.cursor()
        try:
            res = ingest_scraped_payload(
                cursor,
                target_portal="COUPANG",
                raw_content=raw_content,
                auto_generate_slips=True,
            )
            conn.commit()
            return res
        finally:
            conn.close()

    return await asyncio.to_thread(_run_rematch)


@app.get("/api/v1/scraper/email-config")
async def get_email_watcher_config_endpoint():
    """Return current IMAP email watcher configuration (with password masked) and sync status."""
    _verify_read_access()
    init_db()
    conn = get_connection()
    cur = conn.cursor()
    try:
        return get_public_email_watcher_config(cursor=cur)
    finally:
        conn.close()


@app.post("/api/v1/scraper/email-config")
async def update_email_watcher_config_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Save IMAP email watcher configuration and optionally run an immediate sync."""
    _verify_api_key(x_api_key, sololedger_api_key)
    save_email_watcher_config(payload if isinstance(payload, dict) else {})
    sync_result: Optional[Dict[str, Any]] = None
    if isinstance(payload, dict) and payload.get("sync_now"):
        rescan_days = int(payload.get("recent_rescan_days", 7))

        def _run_sync() -> Dict[str, Any]:
            init_db()
            conn = get_connection()
            cur = conn.cursor()
            try:
                res = sync_imap_order_emails(
                    cur,
                    force_rescan=bool(payload.get("force_rescan", False)),
                    recent_rescan_days=rescan_days,
                )
                conn.commit()
                return res
            finally:
                conn.close()

        sync_result = await asyncio.to_thread(_run_sync)

    init_db()
    conn = get_connection()
    cur = conn.cursor()
    try:
        out = get_public_email_watcher_config(cursor=cur)
    finally:
        conn.close()
    if sync_result is not None:
        out["sync_result"] = sync_result
    return out


@app.patch("/api/v1/scraper/email-accounts/{account_id}")
async def patch_email_account_endpoint(
    account_id: str,
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Toggle enabled state or update settings for a specific registered email account."""
    _verify_api_key(x_api_key, sololedger_api_key)
    try:
        update_email_account_entry(account_id, payload if isinstance(payload, dict) else {})
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    init_db()
    conn = get_connection()
    cur = conn.cursor()
    try:
        return get_public_email_watcher_config(cursor=cur)
    finally:
        conn.close()


@app.delete("/api/v1/scraper/email-accounts/{account_id}")
async def delete_email_account_endpoint(
    account_id: str,
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Delete a registered IMAP email account by account_id."""
    _verify_api_key(x_api_key, sololedger_api_key)
    delete_email_account_entry(account_id)
    init_db()
    conn = get_connection()
    cur = conn.cursor()
    try:
        return get_public_email_watcher_config(cursor=cur)
    finally:
        conn.close()


@app.post("/api/v1/scraper/email-sync")
async def sync_email_orders_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Paginate-scroll enabled IMAP mailboxes across lookback_days (with Toss precision) and reconcile."""
    _verify_api_key(x_api_key, sololedger_api_key)
    body = payload if isinstance(payload, dict) else {}
    force = bool(body.get("force_rescan", False))
    max_msgs = int(body.get("max_messages", 0))
    acc_id = str(body.get("account_id") or "").strip()
    rescan_days = int(body.get("recent_rescan_days", 7))
    include_toss = bool(body.get("include_toss_scroll", True))
    verify_slips = bool(body.get("verify_toss_slips", True))
    req_lookback: Optional[int] = None
    if body.get("lookback_days") is not None:
        req_lookback = max(1, min(1095, int(body["lookback_days"])))
        save_email_watcher_config({"lookback_days": req_lookback})

    def _run_sync() -> Dict[str, Any]:
        init_db()
        conn = get_connection()
        cur = conn.cursor()
        try:
            res = sync_imap_order_emails(
                cur,
                max_messages=max_msgs,
                force_rescan=force,
                account_id=acc_id or None,
                recent_rescan_days=rescan_days,
                lookback_days=req_lookback,
                include_toss_scroll=include_toss,
                verify_toss_slips=verify_slips,
            )
            conn.commit()
            return res
        finally:
            conn.close()

    return await asyncio.to_thread(_run_sync)


@app.post("/api/v1/scraper/email-scroll")
async def scroll_corporate_card_emails_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Unified page-by-page IMAP scroller for corporate card usage across NaverPay, Toss, Coupang, PGs & cards."""
    _verify_api_key(x_api_key, sololedger_api_key)
    body = payload if isinstance(payload, dict) else {}
    acc_id = str(body.get("account_id") or "").strip()
    start_dt = str(body.get("start_date") or "").strip()
    end_dt = str(body.get("end_date") or "").strip()
    portal_filter = str(body.get("portal_filter") or "ALL").strip().upper()
    page_size = int(body.get("page_size", 50))
    max_pages = int(body.get("max_pages", 80))
    verify_slip = bool(body.get("verify_receipt_slip", True))
    auto_create = bool(body.get("auto_create_corp_tx", True))

    def _run_unified_scroll() -> Dict[str, Any]:
        init_db()
        conn = get_connection()
        cur = conn.cursor()
        try:
            res = scroll_imap_corporate_card_emails(
                cur,
                account_id=acc_id or None,
                start_date=start_dt or None,
                end_date=end_dt or None,
                portal_filter=portal_filter,
                page_size=page_size,
                max_pages=max_pages,
                verify_receipt_slip=verify_slip,
                auto_create_corp_tx=auto_create,
            )
            conn.commit()
            return res
        finally:
            conn.close()

    return await asyncio.to_thread(_run_unified_scroll)


@app.post("/api/v1/scraper/email-scroll-toss")
async def scroll_toss_payments_email_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Deep-scroll IMAP mailboxes page-by-page for corporate card Toss Payments purchases."""
    _verify_api_key(x_api_key, sololedger_api_key)
    body = payload if isinstance(payload, dict) else {}
    acc_id = str(body.get("account_id") or "").strip()
    start_dt = str(body.get("start_date") or "").strip()
    end_dt = str(body.get("end_date") or "").strip()
    page_size = int(body.get("page_size", 50))
    max_pages = int(body.get("max_pages", 50))
    verify_slip = bool(body.get("verify_receipt_slip", True))
    auto_create = bool(body.get("auto_create_corp_tx", True))

    def _run_scroll() -> Dict[str, Any]:
        init_db()
        conn = get_connection()
        cur = conn.cursor()
        try:
            res = scroll_imap_toss_payments_emails(
                cur,
                account_id=acc_id or None,
                start_date=start_dt or None,
                end_date=end_dt or None,
                page_size=page_size,
                max_pages=max_pages,
                verify_receipt_slip=verify_slip,
                auto_create_corp_tx=auto_create,
            )
            conn.commit()
            return res
        finally:
            conn.close()

    return await asyncio.to_thread(_run_scroll)


@app.post("/api/v1/scraper/email-scroll-coupang")
async def scroll_coupang_email_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Deep-scroll IMAP mailboxes (including All Mail & Promotions) for Coupang order emails."""
    _verify_api_key(x_api_key, sololedger_api_key)
    body = payload if isinstance(payload, dict) else {}
    acc_id = str(body.get("account_id") or "").strip()
    start_dt = str(body.get("start_date") or "").strip()
    end_dt = str(body.get("end_date") or "").strip()
    page_size = int(body.get("page_size", 50))
    max_pages = int(body.get("max_pages", 80))

    def _run_cp_scroll() -> Dict[str, Any]:
        init_db()
        conn = get_connection()
        cur = conn.cursor()
        try:
            res = scroll_imap_coupang_emails(
                cur,
                account_id=acc_id or None,
                start_date=start_dt or None,
                end_date=end_dt or None,
                page_size=page_size,
                max_pages=max_pages,
            )
            conn.commit()
            return res
        finally:
            conn.close()

    return await asyncio.to_thread(_run_cp_scroll)


@app.post("/api/v1/scraper/email-webhook")
async def email_order_webhook_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Ingest a forwarded order email (.eml base64 or HTML/text body) and generate statements."""
    _verify_api_key(x_api_key, sololedger_api_key)
    raw_input: bytes | str = ""
    if payload.get("content_b64"):
        raw_input = base64.b64decode(str(payload["content_b64"]))
    elif payload.get("raw_content"):
        raw_input = str(payload["raw_content"])
    if not raw_input:
        raise HTTPException(
            status_code=400,
            detail="Either raw_content or content_b64 must be provided.",
        )

    init_db()
    conn = get_connection()
    cur = conn.cursor()
    try:
        outcome = ingest_email_order_payload(
            cur,
            raw_content=raw_input,
            subject=str(payload.get("subject") or ""),
            date_str=str(payload.get("date_str") or ""),
            auto_create_tx=bool(payload.get("auto_create_tx", False)),
        )
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.post("/api/v1/scraper/ingest")
async def scraper_ingest_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Ingest scraped JSON/HTML(.xls)/CSV card statements or e-commerce order lists."""
    _verify_api_key(x_api_key, sololedger_api_key)
    portal = str(payload.get("portal") or "HOMETAX")
    raw_content = payload.get("raw_content") or ""
    if not raw_content and payload.get("content_b64"):
        raw_bytes = base64.b64decode(str(payload["content_b64"]))
        raw_content = decode_csv_bytes(raw_bytes)
    if not raw_content:
        raise HTTPException(
            status_code=400, detail="Either raw_content or content_b64 must be provided."
        )

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        outcome = ingest_scraped_payload(
            cursor,
            target_portal=portal,
            raw_content=str(raw_content),
            auto_generate_slips=bool(payload.get("auto_generate_slips", True)),
        )
        conn.commit()
        return outcome
    finally:
        conn.close()


@app.post("/api/v1/scraper/generate-slips")
async def generate_electronic_slips_endpoint(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_api_key: Optional[str] = Header(default=None),
    sololedger_api_key: Optional[str] = Header(default=None, alias="SOLOLEDGER_API_KEY"),
):
    """Batch-generate per-card electronic sales slip receipts (.html) under archive/by_card/."""
    _verify_api_key(x_api_key, sololedger_api_key)
    force = bool(payload.get("force_regenerate", False)) if isinstance(payload, dict) else False
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        outcome = generate_electronic_slips_for_ledger(cursor, force_regenerate=force)
        conn.commit()
        return outcome
    finally:
        conn.close()


def _render_company_dashboard_response(
    company_id: Optional[str],
    page_route: str,
    year_month: Optional[str] = None,
    year: Optional[int] = None,
    quarter: Optional[str] = None,
    card_last4: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    account_code: Optional[str] = None,
):
    if settings.require_auth and not _has_valid_auth():
        return RedirectResponse(url="/login", status_code=303)
    resolved_cid = normalize_company_id(company_id) if company_id else settings.active_company_id
    with company_scope(resolved_cid):
        init_db()
        conn = get_connection()
        cursor = conn.cursor()
        try:
            html_doc = render_dashboard_html(
                cursor,
                year_month=year_month,
                year=year,
                card_last4=card_last4,
                start_date=start_date,
                end_date=end_date,
                account_code=account_code,
                quarter=quarter,
                page_base_path=page_route,
                download_token=_create_session_token(),
            )
            return HTMLResponse(content=html_doc)
        finally:
            conn.close()


@app.get("/")
async def root_redirect_endpoint():
    """Redirect root URL directly to the management dashboard."""
    return RedirectResponse(url="/dashboard", status_code=302)


@app.get("/dashboard", response_class=HTMLResponse)
async def render_dashboard_page(
    company: Optional[str] = Query(default=None),
    year_month: Optional[str] = Query(default=None),
    year: Optional[int] = Query(default=None),
    quarter: Optional[str] = Query(default=None),
    card_last4: Optional[str] = Query(default=None),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    account_code: Optional[str] = Query(default=None),
):
    """Render the lightweight HTML5 management dashboard (defaults to corporate '디자인도하다')."""
    base_route = "/dashboard/personal" if (company and normalize_company_id(company) == "personal") else "/dashboard"
    return _render_company_dashboard_response(
        company_id=company,
        page_route=base_route,
        year_month=year_month,
        year=year,
        quarter=quarter,
        card_last4=card_last4,
        start_date=start_date,
        end_date=end_date,
        account_code=account_code,
    )


@app.get("/dashboard/corporate", response_class=HTMLResponse)
@app.get("/corporate", response_class=HTMLResponse)
async def render_corporate_dashboard_page(
    year_month: Optional[str] = Query(default=None),
    year: Optional[int] = Query(default=None),
    quarter: Optional[str] = Query(default=None),
    card_last4: Optional[str] = Query(default=None),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    account_code: Optional[str] = Query(default=None),
):
    """Render dedicated management dashboard page for Corporate Entity '디자인도하다'."""
    return _render_company_dashboard_response(
        company_id="corporate",
        page_route="/dashboard/corporate",
        year_month=year_month,
        year=year,
        quarter=quarter,
        card_last4=card_last4,
        start_date=start_date,
        end_date=end_date,
        account_code=account_code,
    )


@app.get("/dashboard/personal", response_class=HTMLResponse)
@app.get("/personal", response_class=HTMLResponse)
async def render_personal_dashboard_page(
    year_month: Optional[str] = Query(default=None),
    year: Optional[int] = Query(default=None),
    quarter: Optional[str] = Query(default=None),
    card_last4: Optional[str] = Query(default=None),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    account_code: Optional[str] = Query(default=None),
):
    """Render dedicated management dashboard page for Personal Business Entity '이스케이프디'."""
    return _render_company_dashboard_response(
        company_id="personal",
        page_route="/dashboard/personal",
        year_month=year_month,
        year=year,
        quarter=quarter,
        card_last4=card_last4,
        start_date=start_date,
        end_date=end_date,
        account_code=account_code,
    )


@app.get("/desktop-launch")
async def desktop_session_launch_endpoint(
    request: Request,
    token: str = Query(...),
    next_path: str = Query(default="/dashboard"),
):
    """Bootstrap local WebView2 desktop window session strictly on loopback."""
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="Desktop launch is restricted to loopback.")
    if not _verify_session_token(token):
        raise HTTPException(status_code=401, detail="Invalid or expired desktop launch token.")
    safe_target = (
        next_path
        if next_path.startswith("/") and not next_path.startswith("//")
        else "/dashboard"
    )
    resp = RedirectResponse(url=safe_target, status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_create_session_token(),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
    )
    return resp


@app.get("/manual", response_class=HTMLResponse)
async def render_user_manual_page():
    """Serve the standalone HTML5 User Manual page."""
    if settings.require_auth and not _has_valid_auth():
        return RedirectResponse(url="/login", status_code=303)
    manual_path = resolve_bundled_path("docs", "USER_MANUAL.html")
    if not manual_path.exists():
        raise HTTPException(status_code=404, detail="USER_MANUAL.html not found.")
    return HTMLResponse(content=manual_path.read_text(encoding="utf-8"))


@app.get("/manifest.json")
async def serve_pwa_manifest_endpoint(company: Optional[str] = Query(default=None)):
    """Serve W3C Web App Manifest for iOS Home-Screen & Android standalone installation."""
    resolved_cid = normalize_company_id(company) if company else settings.active_company_id
    manifest = build_pwa_manifest_dict(resolved_cid)
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json; charset=utf-8",
    )


@app.get("/sw.js")
async def serve_pwa_service_worker_endpoint():
    """Serve lightweight Service Worker for standalone PWA mode."""
    return Response(
        content=build_pwa_service_worker_js(),
        media_type="application/javascript; charset=utf-8",
    )


@app.get("/mobile-icon.svg")
async def serve_pwa_icon_svg_endpoint():
    """Serve scalable SVG app icon for PWA manifest."""
    return Response(content=build_pwa_icon_svg(), media_type="image/svg+xml")


@app.get("/mobile-icon.png")
async def serve_pwa_icon_png_endpoint():
    """Serve 192x192 PNG app icon required by iOS Safari `apple-touch-icon`."""
    return Response(content=build_pwa_icon_png(192), media_type="image/png")


def _render_mobile_app_response(company_id: Optional[str] = None) -> HTMLResponse:
    resolved_cid = normalize_company_id(company_id) if company_id else settings.active_company_id
    is_auth = _has_valid_auth() or (not settings.require_auth)
    tok = _create_session_token() if is_auth else None
    with company_scope(resolved_cid):
        html_doc = render_mobile_pwa_html(
            initial_company_id=resolved_cid,
            is_authenticated=is_auth,
            session_token=tok,
        )
    return HTMLResponse(content=html_doc)


@app.get("/mobile", response_class=HTMLResponse)
async def render_mobile_pwa_page(company: Optional[str] = Query(default=None)):
    """Render standalone mobile app (iOS Home-Screen PWA & Android browser)."""
    return _render_mobile_app_response(company_id=company)


@app.get("/mobile/corporate", response_class=HTMLResponse)
async def render_mobile_corporate_pwa_page():
    """Render standalone mobile app scoped to Corporate Entity '디자인도하다'."""
    return _render_mobile_app_response(company_id="corporate")


@app.get("/mobile/personal", response_class=HTMLResponse)
async def render_mobile_personal_pwa_page():
    """Render standalone mobile app scoped to Personal Business Entity '이스케이프디'."""
    return _render_mobile_app_response(company_id="personal")


@app.get("/download/apk")
async def download_android_apk_endpoint():
    """Serve the compiled SoloLedger Android native APK for 1-click phone installation."""
    _verify_read_access()
    candidates = [
        PROJECT_ROOT / "dist" / "SoloLedger-mobile.apk",
        PROJECT_ROOT
        / "android"
        / "app"
        / "build"
        / "outputs"
        / "apk"
        / "debug"
        / "app-debug.apk",
    ]
    apk_path = next((p for p in candidates if p.exists() and p.is_file()), None)
    apk_bytes: Optional[bytes] = None
    if apk_path is not None:
        apk_bytes = apk_path.read_bytes()
    elif settings.storage_backend_type == "gcs":
        try:
            with company_scope("corporate"):
                store = get_storage_backend()
                if store.exists("mobile/SoloLedger-mobile.apk"):
                    apk_bytes = store.get_bytes("mobile/SoloLedger-mobile.apk")
        except Exception:
            apk_bytes = None

    if apk_bytes is None:
        raise HTTPException(
            status_code=404,
            detail="Android APK file not found. Build android:assembleDebug first.",
        )
    return Response(
        content=apk_bytes,
        media_type="application/vnd.android.package-archive",
        headers={
            "Content-Disposition": f'attachment; filename="SoloLedger-v{__version__}.apk"'
        },
    )

