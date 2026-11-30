"""Pydantic data models for SoloLedger."""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class SmsWebhookPayload(BaseModel):
    """Payload sent by Android MacroDroid / Tasker or iOS Shortcuts."""

    sender: Optional[str] = Field(default="UNKNOWN", description="SMS sender phone number")
    raw_message: str = Field(..., description="Full raw text of the SMS notification")
    received_at: Optional[str] = Field(
        default=None, description="ISO timestamp from mobile device"
    )


class ParsedSmsResult(BaseModel):
    """Structured result extracted from a Korean corporate card SMS."""

    card_last4: str
    transacted_at: str
    total_amount: int
    raw_merchant_name: str
    is_cancel: bool
    approval_no: Optional[str] = None


class RuleEvaluationResult(BaseModel):
    """Accounting and VAT deduction classification output from the rule engine."""

    account_code: str
    account_name: str
    vat_deduction_type: str
    non_deduct_reason: Optional[str] = None
    is_vehicle_expense: bool = False
    require_memo_prompt: bool = True


class ReconcileItem(BaseModel):
    """Single row from Hometax / card issuer purchase history or OCR result."""

    card_last4: str = "0000"
    card_issuer: Optional[str] = None
    approval_no: Optional[str] = None
    transacted_at: str
    merchant_name: str
    biz_reg_no: Optional[str] = None
    total_amount: int
    supply_value: Optional[int] = None
    vat_amount: Optional[int] = None
    tax_type_code: str = "GENERAL"
    biz_status: str = "ACTIVE"
    biz_category: Optional[str] = None
    biz_item: Optional[str] = None
    hometax_deduct_decision: Optional[str] = None
    hometax_remark: Optional[str] = None
    reconcile_source: str = "HOMETAX_VERIFIED"
    is_cancel: bool = False


class ReconcileBatchRequest(BaseModel):
    """Batch request for reconciling transactions."""

    items: List[ReconcileItem]


class NtsStatusResult(BaseModel):
    """Normalized result from NTS business registration status lookup or cache."""

    biz_reg_no: str
    merchant_name: Optional[str] = None
    tax_type_code: str = "UNKNOWN"  # GENERAL, SIMPLIFIED, EXEMPT, UNREGISTERED, UNKNOWN
    biz_status: str = "ACTIVE"  # ACTIVE, SUSPENDED, CLOSED
    is_valid_checksum: bool = False
    is_pg_provider: bool = False
    default_account_code: Optional[str] = None
    raw_tax_type_msg: Optional[str] = None
    closed_dt: Optional[str] = None
    from_cache: bool = False
    nts_verified_at: Optional[str] = None


class MerchantVerifyRequest(BaseModel):
    """Request payload for verifying and caching a merchant's NTS tax status."""

    biz_reg_no: str = Field(
        ..., description="10-digit business registration number (with or without hyphens)"
    )
    merchant_name: str = Field(default="미상가맹점", description="Merchant display name")
    default_account_code: Optional[str] = Field(
        default=None, description="Optional default account code for recurring visits"
    )
    force_refresh: bool = Field(
        default=False, description="Force NTS API lookup even if 30-day cache is valid"
    )


class OcrLineItem(BaseModel):
    """Single purchased item extracted from a receipt or online order capture."""

    item: str
    qty: int = 1
    price: int = 0


class OcrExtractionResult(BaseModel):
    """Structured receipt metadata extracted by Multimodal Vision LLM."""

    biz_reg_no: Optional[str] = None
    merchant_name: str = "미상가맹점"
    approval_no: Optional[str] = None
    card_last4: Optional[str] = None
    transacted_at: str
    total_amount: int
    supply_value: Optional[int] = None
    vat_amount: Optional[int] = None
    line_items: List[OcrLineItem] = Field(default_factory=list)
    confidence: float = 0.95
    raw_response: Dict[str, Any] = Field(default_factory=dict)


class ReceiptUploadRequest(BaseModel):
    """Request payload for uploading a receipt image and linking it to the ledger."""

    file_name: str = Field(default="receipt.jpg", description="Original file name")
    file_content_b64: str = Field(..., description="Base64-encoded image or PDF content")
    source_channel: str = Field(
        default="WEB_UPLOAD",
        description="TELEGRAM_BOT, WEB_UPLOAD, ANDROID_APP, or IOS_PWA",
    )
    tx_id: Optional[int] = Field(default=None, description="Optional explicit transaction ID")
    card_last4: Optional[str] = Field(
        default=None, description="Optional payment card last 4 digits hint"
    )
    manual_merchant_name: Optional[str] = Field(
        default=None, description="Optional manual merchant name when OCR is unavailable"
    )
    manual_total_amount: Optional[int] = Field(
        default=None, description="Optional manual payment amount (>0) when OCR is unavailable"
    )
    manual_transacted_at: Optional[str] = Field(
        default=None, description="Optional manual transaction datetime (YYYY-MM-DD HH:MM:SS)"
    )
    manual_account_code: Optional[str] = Field(
        default=None, description="Optional manual accounting code (e.g. 811, 813, 830)"
    )
    manual_memo: Optional[str] = Field(
        default=None, description="Optional manual memo, attendee, or item summary"
    )
    ocr_override: Optional[OcrExtractionResult] = Field(
        default=None, description="Optional pre-parsed OCR payload"
    )


class ReceiptLinkRequest(BaseModel):
    """Request payload for linking a pending unlinked receipt to an existing or manual transaction."""

    tx_id: Optional[int] = Field(
        default=None, description="Existing card_transactions.tx_id to attach this receipt to"
    )
    merchant_name: Optional[str] = Field(
        default=None, description="Manual merchant name when creating/reconciling a transaction"
    )
    total_amount: Optional[int] = Field(
        default=None, description="Manual payment amount (>0) when creating/reconciling"
    )
    transacted_at: Optional[str] = Field(
        default=None, description="Transaction datetime (YYYY-MM-DD HH:MM:SS)"
    )
    card_last4: Optional[str] = Field(default=None, description="Card last 4 digits")
    biz_reg_no: Optional[str] = Field(default=None, description="Optional 10-digit biz reg no")
    approval_no: Optional[str] = Field(default=None, description="Optional card approval no")
    account_code: Optional[str] = Field(
        default=None, description="Optional target account code (e.g. 811, 813, 830)"
    )
    counterparty_info: Optional[str] = Field(
        default=None, description="Optional item summary or meeting attendee memo"
    )


class HometaxCsvImportRequest(BaseModel):
    """Request payload for importing Hometax or card issuer CSV data."""

    csv_content_b64: Optional[str] = Field(
        default=None, description="Base64-encoded CSV file bytes (UTF-8 or CP949)"
    )
    csv_text: Optional[str] = Field(
        default=None, description="Direct plain-text CSV content"
    )


class TaxPackExportRequest(BaseModel):
    """Request payload for generating a monthly tax accountant CSV + ZIP bundle."""

    year_month: str = Field(
        ..., pattern=r"^\d{6}$", description="Target归属 year-month in YYYYMM format (e.g., 202610)"
    )
    force_reexport: bool = Field(
        default=False,
        description="Include transactions that were already exported in a previous run",
    )
    run_pre_audit: bool = Field(
        default=True,
        description="Automatically run pre-export parallel tax audit graph",
    )
    strict_audit: bool = Field(
        default=False,
        description="Block export with HTTP 409 when pre-audit finds ERROR-level issues",
    )


class TransactionUpdateRequest(BaseModel):
    """Request payload for manual or inline dashboard update of a transaction."""

    account_code: Optional[str] = Field(default=None, description="Target account code (e.g., 811, 813, 830, 900)")
    account_name: Optional[str] = Field(default=None, description="Target account name")
    vat_deduction_type: Optional[str] = Field(
        default=None, description="DEDUCTIBLE, NON_DEDUCTIBLE, EXEMPT, or PENDING_CHECK"
    )
    non_deduct_reason: Optional[str] = Field(default=None, description="Reason code if non-deductible")
    counterparty_info: Optional[str] = Field(
        default=None, description="Item summary or meeting attendee memo"
    )
    apply_to_same_merchant: bool = Field(
        default=True,
        description="Propagate account classification and learned rule to identical merchants",
    )


class BulkTransactionUpdateRequest(BaseModel):
    """Request payload for batch updating multiple transactions from the dashboard."""

    tx_ids: List[int] = Field(..., min_length=1, description="Target transaction IDs to update")
    account_code: str = Field(..., description="Target account code (e.g., 900, 811, 813, 501, 830)")
    account_name: Optional[str] = Field(default=None, description="Optional account name override")
    vat_deduction_type: Optional[str] = Field(default=None, description="Optional VAT deduction type")
    non_deduct_reason: Optional[str] = Field(default=None, description="Optional non-deductible reason")
    counterparty_info: Optional[str] = Field(
        default=None, description="Optional shared item/attendee memo (auto-generated if omitted)"
    )
    apply_to_same_merchant: bool = Field(
        default=False,
        description="Propagate classification to other unclassified rows of the same merchant",
    )


class BulkTransactionDeleteRequest(BaseModel):
    """Request payload for deleting test, duplicate, or invalid transactions."""

    tx_ids: List[int] = Field(..., min_length=1, description="Transaction IDs to delete")


class AutoProcessCancellationsRequest(BaseModel):
    """Request payload for automatically matching and classifying negative ('- 금액') card cancellations."""

    year_month: Optional[str] = Field(
        default=None,
        description="Optional YYYYMM target month filter (None or 'ALL' scans all periods)",
    )
    unmatched_fallback_policy: str = Field(
        default="auto_offset",
        description=(
            "Policy for unclassified 999 pairs or standalone refunds without a classified counterpart: "
            "'auto_offset' (830 소모품비 상계), 'exclude_900' (900 경비제외 상계), or 'matched_only'"
        ),
    )
    lookback_days: int = Field(
        default=180,
        ge=1,
        le=730,
        description="Maximum days prior to search for original positive approval transactions",
    )
    force_resync: bool = Field(
        default=False,
        description="Re-synchronize already auto-processed unexported negative cancellation rows",
    )


class NasBackupRequest(BaseModel):
    """Request payload for backing up SQLite DB and evidence archive to NAS drive."""

    nas_dir: Optional[str] = Field(
        default=None, description="Optional override path for NAS backup root (defaults to Z:\\SoloLedger)"
    )


class MobileLoginRequest(BaseModel):
    """Request payload for SoloLedger Android app or remote web session login."""

    credential: str = Field(..., description="Admin password or SOLOLEDGER_API_KEY")
    device_name: Optional[str] = Field(
        default="Android", description="Client device name for session context"
    )


class AppPushWebhookPayload(BaseModel):
    """Payload sent by SoloLedger Android NotificationListenerService (e.g. Woori WON Card)."""

    package_name: str = Field(
        default="com.wooricard.smartapp",
        description="Android package name of the card issuer app",
    )
    title: Optional[str] = Field(default="", description="Notification title")
    body: str = Field(..., description="Notification text / bigText body")
    received_at: Optional[str] = Field(
        default=None, description="ISO timestamp from mobile device"
    )
    card_hint: Optional[str] = Field(
        default=None,
        description="Fallback card last4 code (e.g. 6534) when push omits card digits",
    )


class WorkflowRunRequest(BaseModel):
    """Request payload for executing the Phase 8 transaction resolution state graph."""

    max_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Max LLM retry cycles when arithmetic/checksum validation fails",
    )
    confidence_threshold: float = Field(
        default=0.80,
        ge=0.0,
        le=1.0,
        description="Minimum AI confidence required to auto-commit",
    )
    force_llm: bool = Field(
        default=False,
        description="Force AI inference node even when deterministic rules match",
    )
    item_hint: Optional[str] = Field(
        default=None,
        description="Optional line-item text or order memo hint",
    )
    llm_override: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional structured AI output override for deterministic testing",
    )


class WorkflowResumeRequest(BaseModel):
    """Request payload for resuming an interrupted human-in-the-loop workflow checkpoint."""

    account_code: Optional[str] = Field(
        default=None,
        description="Confirmed account code (e.g. 811, 813, 501, 830)",
    )
    account_name: Optional[str] = Field(
        default=None,
        description="Confirmed account name",
    )
    vat_deduction_type: Optional[str] = Field(
        default=None,
        description="DEDUCTIBLE, NON_DEDUCTIBLE, or EXEMPT",
    )
    non_deduct_reason: Optional[str] = Field(
        default=None,
        description="Reason code when NON_DEDUCTIBLE",
    )
    counterparty_info: Optional[str] = Field(
        default=None,
        description="Confirmed meeting attendee or item memo",
    )
    learn_rule: bool = Field(
        default=False,
        description="Persist priority-5 learned rule for single-purpose merchant",
    )


class TaxAuditRequest(BaseModel):
    """Request payload for running the pre-export parallel tax audit graph."""

    include_exported: bool = Field(
        default=False,
        description="Include already-exported rows in the audit",
    )
    auto_revert_unverified_to_queue: bool = Field(
        default=False,
        description="Mark rows with critical errors as PENDING_CHECK",
    )


class CloudEmailSyncJobRequest(BaseModel):
    """Request payload for Cloud Scheduler triggered IMAP email sync job."""

    lookback_days: int = Field(default=14, ge=1, le=365)
    max_messages: int = Field(default=200, ge=1, le=1000)
    backup_after_sync: bool = Field(default=True)


class CloudSnapshotBackupRequest(BaseModel):
    """Request payload for Cloud Scheduler triggered SQLite snapshot backup job."""

    verify_archive_keys: bool = Field(default=True)


class CloudSyncApplySnapshotRequest(BaseModel):
    """Request payload for applying a consistent SQLite snapshot and runtime configs."""

    sqlite_base64: str = Field(..., min_length=16, description="Base64-encoded SQLite database snapshot")
    sha256: Optional[str] = Field(default=None, description="Optional SHA-256 hex digest for verification")
    configs: Optional[Dict[str, str]] = Field(
        default=None,
        description="Optional runtime JSON config contents keyed by filename",
    )
    persist_to_storage: bool = Field(
        default=True,
        description="Also persist applied snapshot to GCS when running on GCS storage backend",
    )
    create_safety_backup: bool = Field(
        default=True,
        description="Save a local pre-sync SQLite backup before replacing active ledger",
    )


class CloudSyncActionRequest(BaseModel):
    """Request payload for pulling Cloud Run ledger data into local PC debug environment."""

    cloud_url: Optional[str] = Field(
        default=None,
        description="Optional Cloud Run base URL override (defaults to SOLOLEDGER_CLOUD_URL)",
    )
    sync_configs: bool = Field(
        default=True,
        description="Include corp_card_policy.json and email_watcher_config.json",
    )
    company_scope: str = Field(
        default="current",
        description="Target company scope: current, corporate (디자인도하다), personal (이스케이프디), or all",
    )


class BigQueryGraphExportRequest(BaseModel):
    """Request payload for Phase 10 BigQuery Property Graph export and GQL analytics."""

    project_id: Optional[str] = Field(default=None, description="GCP Project ID")
    dataset_id: Optional[str] = Field(default=None, description="BigQuery Dataset ID")
    year: Optional[int] = Field(
        default=None,
        ge=2000,
        le=2100,
        description="Optional 4-digit tax year filter",
    )
    year_month: Optional[str] = Field(
        default=None,
        description="Optional YYYYMM filter",
    )
    execute_bigquery_load: bool = Field(
        default=False,
        description="Stream NDJSON rows to BigQuery REST API v2",
    )
    run_gql_audit: bool = Field(
        default=True,
        description="Execute GQL risk query when execute_bigquery_load is True",
    )


class BigQueryProvisionRequest(BaseModel):
    """Request payload for provisioning BigQuery dataset and Property Graph DDL."""

    project_id: Optional[str] = Field(default=None, description="GCP Project ID")
    dataset_id: Optional[str] = Field(default=None, description="BigQuery Dataset ID")
    location: str = Field(default="asia-northeast3", description="BigQuery dataset region")


class MerchantBatchClassifyRequest(BaseModel):
    """Request payload for batch merchant-based AI/rule tax classification across 999 clusters."""

    apply_policy: str = Field(
        default="auto_high_confidence",
        description=(
            "Application policy: 'auto_high_confidence' (auto-apply safe high-confidence general "
            "expenses and queue ambiguous/900/813/PG), 'queue_only' (stage all in review queue), "
            "or 'deterministic_only' (rules + Hometax industry + offline heuristics without LLM)"
        ),
    )
    use_search_grounding: bool = Field(
        default=True,
        description="Enable Google Search Grounding when querying Gemini for unknown merchants",
    )
    confidence_threshold: float = Field(
        default=0.85,
        ge=0.0,
        le=1.0,
        description="Minimum confidence score required for auto_high_confidence ledger updates",
    )
    max_clusters: int = Field(
        default=100,
        ge=1,
        le=300,
        description="Maximum distinct unclassified merchant clusters to evaluate in one batch",
    )
    year_month: Optional[str] = Field(
        default=None,
        description="Optional YYYYMM target month filter (None or 'ALL' scans all periods)",
    )
    force_reanalyze: bool = Field(
        default=False,
        description="Re-run inference even for clusters already in PENDING_REVIEW or DISMISSED",
    )


class MerchantClusterReviewRequest(BaseModel):
    """Request payload for approving, excluding (900), or dismissing merchant review queue items."""

    cluster_keys: List[str] = Field(
        ...,
        min_length=1,
        description="Target merchant cluster_key identifiers (e.g. ['CORENAME:오앤콩'])",
    )
    action: str = Field(
        default="approve",
        description="Review decision: 'approve', 'exclude_900', or 'dismiss'",
    )
    account_code: Optional[str] = Field(
        default=None,
        description="Optional override account code when approving (defaults to suggested_account_code)",
    )
    vat_deduction_type: Optional[str] = Field(
        default=None,
        description="Optional override VAT deduction type (DEDUCTIBLE, NON_DEDUCTIBLE, EXEMPT)",
    )
    non_deduct_reason: Optional[str] = Field(
        default=None,
        description="Optional override non-deductible reason code",
    )
    counterparty_info: Optional[str] = Field(
        default=None,
        description="Optional override accounting memo / attendee note",
    )
    learn_rule: bool = Field(
        default=True,
        description="Persist priority-5 learned merchant rule for single-purpose merchants",
    )
