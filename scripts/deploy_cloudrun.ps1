<#
.SYNOPSIS
    One-click Google Cloud Run + Cloud Storage + Secret Manager + Cloud Scheduler Deployer for SoloLedger
.DESCRIPTION
    Provisions GCP APIs, creates/configures a private GCS bucket, rotates dev secrets if requested,
    seeds initial SQLite ledger snapshot & receipt evidence from local PC, builds container via Cloud Build,
    deploys SoloLedger to Cloud Run (max-instances=1, asia-northeast3), configures Cloud Scheduler jobs,
    and performs live HTTPS health & ledger verification.
#>
param(
    [string]$ProjectId = "",
    [string]$Region = "asia-northeast3",
    [string]$ServiceName = "sololedger-api",
    [string]$BucketName = "",
    [string]$Prefix = "sololedger",
    [switch]$RotateDevSecrets,
    [switch]$SeedFromLocal,
    [switch]$SkipScheduler
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

function Resolve-GcloudCmd {
    $candidates = @(
        "$env:LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
        "C:\Program Files (x86)\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
        "C:\Program Files\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"
    )
    foreach ($exe in $candidates) {
        if (Test-Path $exe) {
            $binDir = Split-Path -Parent $exe
            if ($env:Path -notlike "*$binDir*") {
                $env:Path = "$binDir;$env:Path"
            }
            return $exe
        }
    }
    $cmd = Get-Command gcloud.cmd -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "Google Cloud SDK (gcloud.cmd) not found. Install via 'winget install -e --id Google.CloudSDK'."
}

function Invoke-Gcloud {
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [Parameter(Mandatory = $true)][string[]]$ArgsList,
        [switch]$Quiet,
        [switch]$AllowFailure
    )
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if ($Quiet) {
            $out = & $Exe @ArgsList 2>&1
        } else {
            $out = & $Exe @ArgsList 2>&1 | ForEach-Object { "$_" }
        }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    if (-not $AllowFailure -and $code -ne 0) {
        $joined = ($out | Out-String).Trim()
        throw "gcloud failed (exit=$code): gcloud $($ArgsList -join ' ')`n$joined"
    }
    return @{ Code = $code; Output = ($out | Out-String).Trim() }
}

function Read-EnvMap([string]$EnvPath) {
    $map = @{}
    if (-not (Test-Path $EnvPath)) { return $map }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    foreach ($raw in [System.IO.File]::ReadAllLines($EnvPath, $utf8)) {
        $line = $raw.Trim()
        if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { continue }
        $idx = $line.IndexOf("=")
        $k = $line.Substring(0, $idx).Trim()
        $v = $line.Substring($idx + 1).Trim().Trim('"').Trim("'")
        if ($k) { $map[$k] = $v }
    }
    return $map
}

function Set-EnvFileKey([string]$EnvPath, [string]$Key, [string]$Value) {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $lines = @()
    if (Test-Path $EnvPath) {
        $lines = [System.IO.File]::ReadAllLines($EnvPath, $utf8NoBom)
    }
    $found = $false
    $updated = @()
    foreach ($ln in $lines) {
        if ($ln -match "^\s*$([regex]::Escape($Key))\s*=") {
            $updated += "$Key=$Value"
            $found = $true
        } else {
            $updated += $ln
        }
    }
    if (-not $found) {
        $updated += "$Key=$Value"
    }
    [System.IO.File]::WriteAllText($EnvPath, ($updated -join "`n") + "`n", $utf8NoBom)
}

function New-RandomToken([int]$ByteLength = 24) {
    $bytes = New-Object byte[] $ByteLength
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return ([System.BitConverter]::ToString($bytes) -replace "-", "").ToLowerInvariant()
}

function Upsert-SecretValue([string]$Exe, [string]$Proj, [string]$SecretName, [string]$SecretValue) {
    $check = Invoke-Gcloud -Exe $Exe -ArgsList @("secrets", "describe", $SecretName, "--project=$Proj", "--quiet") -Quiet -AllowFailure
    if ($check.Code -ne 0) {
        Invoke-Gcloud -Exe $Exe -ArgsList @(
            "secrets", "create", $SecretName,
            "--replication-policy=automatic",
            "--project=$Proj",
            "--quiet"
        ) -Quiet | Out-Null
    }
    $tmpFile = [System.IO.Path]::GetTempFileName()
    try {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllBytes($tmpFile, $utf8NoBom.GetBytes($SecretValue))
        Invoke-Gcloud -Exe $Exe -ArgsList @(
            "secrets", "versions", "add", $SecretName,
            "--data-file=$tmpFile",
            "--project=$Proj",
            "--quiet"
        ) -Quiet | Out-Null
    } finally {
        if (Test-Path $tmpFile) { Remove-Item $tmpFile -Force -ErrorAction SilentlyContinue }
    }
}

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " [SoloLedger Cloud] Google Cloud Run Hybrid Hub Deployer" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

$GcloudExe = Resolve-GcloudCmd
$EnvFile = Join-Path $RepoRoot ".env"
$EnvMap = Read-EnvMap -EnvPath $EnvFile

if ([string]::IsNullOrWhiteSpace($ProjectId)) {
    if ($EnvMap.ContainsKey("SOLOLEDGER_BQ_PROJECT_ID") -and -not [string]::IsNullOrWhiteSpace($EnvMap["SOLOLEDGER_BQ_PROJECT_ID"])) {
        $ProjectId = $EnvMap["SOLOLEDGER_BQ_PROJECT_ID"]
    } else {
        $projRes = Invoke-Gcloud -Exe $GcloudExe -ArgsList @("config", "get-value", "project", "--quiet") -Quiet -AllowFailure
        if ($projRes.Code -eq 0 -and $projRes.Output -and $projRes.Output -ne "(unset)") {
            $ProjectId = $projRes.Output
        }
    }
}
if ([string]::IsNullOrWhiteSpace($ProjectId)) {
    throw "GCP ProjectId could not be resolved. Pass -ProjectId <YOUR_PROJECT_ID>."
}

if ([string]::IsNullOrWhiteSpace($BucketName)) {
    if ($EnvMap.ContainsKey("SOLOLEDGER_GCS_BUCKET") -and -not [string]::IsNullOrWhiteSpace($EnvMap["SOLOLEDGER_GCS_BUCKET"])) {
        $BucketName = $EnvMap["SOLOLEDGER_GCS_BUCKET"]
    } else {
        $BucketName = "$ProjectId-sololedger"
    }
}

Write-Host "[1/8] Target Project : $ProjectId ($Region)" -ForegroundColor Green
Write-Host "      Target Bucket  : gs://$BucketName/$Prefix" -ForegroundColor Green
Write-Host "      Target Service : $ServiceName" -ForegroundColor Green

# 1. Enable required Google Cloud APIs
Write-Host "[2/8] Enabling required Google Cloud APIs..." -ForegroundColor Cyan
$RequiredApis = @(
    "run.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "secretmanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "storage.googleapis.com"
)
Invoke-Gcloud -Exe $GcloudExe -ArgsList (@("services", "enable") + $RequiredApis + @("--project=$ProjectId", "--quiet")) | Out-Null

# 2. Ensure GCS bucket & IAM permissions for runtime service account
Write-Host "[3/8] Provisioning private GCS bucket & IAM bindings..." -ForegroundColor Cyan
$bCheck = Invoke-Gcloud -Exe $GcloudExe -ArgsList @("storage", "buckets", "describe", "gs://$BucketName", "--project=$ProjectId", "--quiet") -Quiet -AllowFailure
if ($bCheck.Code -ne 0) {
    Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
        "storage", "buckets", "create", "gs://$BucketName",
        "--project=$ProjectId",
        "--location=$Region",
        "--uniform-bucket-level-access",
        "--public-access-prevention",
        "--quiet"
    ) | Out-Null
    Write-Host "      -> Created bucket gs://$BucketName" -ForegroundColor Green
} else {
    Write-Host "      -> Bucket gs://$BucketName already exists" -ForegroundColor Green
}
Set-EnvFileKey -EnvPath $EnvFile -Key "SOLOLEDGER_GCS_BUCKET" -Value $BucketName
Set-EnvFileKey -EnvPath $EnvFile -Key "SOLOLEDGER_GCS_PREFIX" -Value $Prefix

$projNumRes = Invoke-Gcloud -Exe $GcloudExe -ArgsList @("projects", "describe", $ProjectId, "--format=value(projectNumber)", "--quiet") -Quiet
$ProjectNumber = $projNumRes.Output.Trim()
$RuntimeSa = "${ProjectNumber}-compute@developer.gserviceaccount.com"

foreach ($iamRole in @(
    "roles/secretmanager.secretAccessor",
    "roles/cloudbuild.builds.builder",
    "roles/artifactregistry.writer",
    "roles/logging.logWriter",
    "roles/storage.objectAdmin"
)) {
    Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
        "projects", "add-iam-policy-binding", $ProjectId,
        "--member=serviceAccount:$RuntimeSa",
        "--role=$iamRole",
        "--quiet"
    ) -Quiet | Out-Null
}

Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
    "storage", "buckets", "add-iam-policy-binding", "gs://$BucketName",
    "--member=serviceAccount:$RuntimeSa",
    "--role=roles/storage.objectAdmin",
    "--quiet"
) -Quiet | Out-Null

# 3. Rotate dev secrets if requested & sync to Secret Manager
Write-Host "[4/8] Syncing credentials to Secret Manager..." -ForegroundColor Cyan
$EnvMap = Read-EnvMap -EnvPath $EnvFile
$apiKey = if ($EnvMap.ContainsKey("SOLOLEDGER_API_KEY")) { $EnvMap["SOLOLEDGER_API_KEY"] } else { "" }
if ($RotateDevSecrets -or [string]::IsNullOrWhiteSpace($apiKey) -or $apiKey -eq "dev-sololedger-secret-key" -or $apiKey -eq "sololedger-dev-secret-key") {
    $apiKey = "slk_" + (New-RandomToken -ByteLength 20)
    Set-EnvFileKey -EnvPath $EnvFile -Key "SOLOLEDGER_API_KEY" -Value $apiKey
    Write-Host "      -> Generated new production SOLOLEDGER_API_KEY in .env" -ForegroundColor Yellow
}

$schedSecret = if ($EnvMap.ContainsKey("SOLOLEDGER_SCHEDULER_SECRET")) { $EnvMap["SOLOLEDGER_SCHEDULER_SECRET"] } else { "" }
if ($RotateDevSecrets -or [string]::IsNullOrWhiteSpace($schedSecret)) {
    $schedSecret = "sls_" + (New-RandomToken -ByteLength 20)
    Set-EnvFileKey -EnvPath $EnvFile -Key "SOLOLEDGER_SCHEDULER_SECRET" -Value $schedSecret
    Write-Host "      -> Generated new production SOLOLEDGER_SCHEDULER_SECRET in .env" -ForegroundColor Yellow
}

Upsert-SecretValue -Exe $GcloudExe -Proj $ProjectId -SecretName "sololedger-api-key" -SecretValue $apiKey
Upsert-SecretValue -Exe $GcloudExe -Proj $ProjectId -SecretName "sololedger-scheduler-secret" -SecretValue $schedSecret

$SecretBindings = @(
    "SOLOLEDGER_API_KEY=sololedger-api-key:latest",
    "SOLOLEDGER_SCHEDULER_SECRET=sololedger-scheduler-secret:latest"
)

$OptionalSecretSpecs = @(
    @{ EnvKey = "SOLOLEDGER_ADMIN_PASSWORD"; SecretName = "sololedger-admin-password" },
    @{ EnvKey = "TELEGRAM_BOT_TOKEN";        SecretName = "sololedger-telegram-bot-token" },
    @{ EnvKey = "NTS_API_SERVICE_KEY";       SecretName = "sololedger-nts-api-key" },
    @{ EnvKey = "GEMINI_API_KEY";            SecretName = "sololedger-gemini-api-key" }
)
foreach ($spec in $OptionalSecretSpecs) {
    $k = $spec.EnvKey
    $val = if ($EnvMap.ContainsKey($k)) { $EnvMap[$k] } else { "" }
    if (-not [string]::IsNullOrWhiteSpace($val) -and $val -notmatch "^YOUR_") {
        Upsert-SecretValue -Exe $GcloudExe -Proj $ProjectId -SecretName $spec.SecretName -SecretValue $val
        $SecretBindings += "$k=$($spec.SecretName):latest"
    }
}

# 4. Seed initial local SQLite snapshot, configs, receipts, and mobile APK to GCS
if ($SeedFromLocal) {
    Write-Host "[5/8] Uploading initial local ledger snapshot, configs & receipts to GCS..." -ForegroundColor Cyan
    $PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    $LocalDb = Join-Path $RepoRoot "sololedger_prod.db"
    if (Test-Path $LocalDb) {
        $TmpSnap = Join-Path ([System.IO.Path]::GetTempPath()) "sololedger_seed_latest.db"
        try {
            $snapPy = @"
import sqlite3
src = sqlite3.connect(r'$LocalDb')
dst = sqlite3.connect(r'$TmpSnap')
src.backup(dst)
dst.close()
src.close()
"@
            & $PythonExe -c $snapPy
            if ($LASTEXITCODE -ne 0) { throw "Failed to create consistent SQLite backup." }
            $DateTag = (Get-Date).ToString("yyyyMMdd")
            Invoke-Gcloud -Exe $GcloudExe -ArgsList @("storage", "cp", $TmpSnap, "gs://$BucketName/$Prefix/backups/sololedger_prod_latest.db", "--project=$ProjectId", "--quiet") -Quiet | Out-Null
            Invoke-Gcloud -Exe $GcloudExe -ArgsList @("storage", "cp", $TmpSnap, "gs://$BucketName/$Prefix/backups/sololedger_prod_${DateTag}.db", "--project=$ProjectId", "--quiet") -Quiet | Out-Null
            Write-Host "      -> Uploaded SQLite snapshot (sololedger_prod_latest.db)" -ForegroundColor Green
        } finally {
            if (Test-Path $TmpSnap) { Remove-Item $TmpSnap -Force -ErrorAction SilentlyContinue }
        }
    }

    foreach ($cfgName in @("corp_card_policy.json", "email_watcher_config.json")) {
        $cfgPath = Join-Path $RepoRoot "archive\$cfgName"
        if (Test-Path $cfgPath) {
            Invoke-Gcloud -Exe $GcloudExe -ArgsList @("storage", "cp", $cfgPath, "gs://$BucketName/$Prefix/configs/$cfgName", "--project=$ProjectId", "--quiet") -Quiet | Out-Null
            Write-Host "      -> Uploaded runtime config ($cfgName)" -ForegroundColor Green
        }
    }

    foreach ($subDir in @("normalized", "original", "exports")) {
        $localSub = Join-Path $RepoRoot "archive\$subDir"
        if (Test-Path $localSub) {
            Invoke-Gcloud -Exe $GcloudExe -ArgsList @("storage", "rsync", $localSub, "gs://$BucketName/$Prefix/$subDir", "--recursive", "--project=$ProjectId", "--quiet") -Quiet | Out-Null
            Write-Host "      -> Synced archive/$subDir to gs://$BucketName/$Prefix/$subDir" -ForegroundColor Green
        }
    }

    $LocalApk = Join-Path $RepoRoot "dist\SoloLedger-mobile.apk"
    if (Test-Path $LocalApk) {
        Invoke-Gcloud -Exe $GcloudExe -ArgsList @("storage", "cp", $LocalApk, "gs://$BucketName/$Prefix/mobile/SoloLedger-mobile.apk", "--project=$ProjectId", "--quiet") -Quiet | Out-Null
        Write-Host "      -> Uploaded Android APK (SoloLedger-mobile.apk)" -ForegroundColor Green
    }
} else {
    Write-Host "[5/8] Skipping local seed upload (-SeedFromLocal not specified)." -ForegroundColor DarkGray
}

# 5. Ensure Artifact Registry & build image via Cloud Build
Write-Host "[6/8] Building container image via Google Cloud Build..." -ForegroundColor Cyan
$arCheck = Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
    "artifacts", "repositories", "describe", "sololedger",
    "--location=$Region",
    "--project=$ProjectId",
    "--quiet"
) -Quiet -AllowFailure
if ($arCheck.Code -ne 0) {
    Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
        "artifacts", "repositories", "create", "sololedger",
        "--repository-format=docker",
        "--location=$Region",
        "--description=SoloLedger Cloud Run Container Repository",
        "--project=$ProjectId",
        "--quiet"
    ) | Out-Null
}

$VersionTag = (& (Join-Path $RepoRoot ".venv\Scripts\python.exe") -c "import sololedger; print(sololedger.__version__)").Trim()
$ImageUri = "$Region-docker.pkg.dev/$ProjectId/sololedger/${ServiceName}:v$VersionTag"
Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
    "builds", "submit",
    "--tag=$ImageUri",
    "--project=$ProjectId",
    "--quiet",
    "."
) | Out-Null
Write-Host "      -> Built & pushed $ImageUri" -ForegroundColor Green

# 6. Deploy Cloud Run service (max-instances=1 for SQLite safety)
Write-Host "[7/8] Deploying Cloud Run service ($ServiceName)..." -ForegroundColor Cyan
$EnvVarsList = @(
    "SOLOLEDGER_HOME=/app",
    "SOLOLEDGER_ENV=production",
    "SOLOLEDGER_CLOUD_MODE=true",
    "SOLOLEDGER_STORAGE_BACKEND=gcs",
    "SOLOLEDGER_GCS_BUCKET=$BucketName",
    "SOLOLEDGER_GCS_PREFIX=$Prefix",
    "SOLOLEDGER_DB_PATH=/tmp/sololedger_prod.db",
    "SOLOLEDGER_ARCHIVE_DIR=/tmp/archive",
    "SOLOLEDGER_BQ_PROJECT_ID=$ProjectId"
)
if ($EnvMap.ContainsKey("TELEGRAM_CHAT_ID") -and -not [string]::IsNullOrWhiteSpace($EnvMap["TELEGRAM_CHAT_ID"]) -and $EnvMap["TELEGRAM_CHAT_ID"] -notmatch "^YOUR_") {
    $EnvVarsList += "TELEGRAM_CHAT_ID=$($EnvMap['TELEGRAM_CHAT_ID'])"
}

Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
    "run", "deploy", $ServiceName,
    "--image=$ImageUri",
    "--region=$Region",
    "--project=$ProjectId",
    "--platform=managed",
    "--allow-unauthenticated",
    "--port=8000",
    "--cpu=1",
    "--memory=512Mi",
    "--min-instances=0",
    "--max-instances=1",
    "--concurrency=20",
    "--timeout=300",
    "--cpu-boost",
    "--set-env-vars=$($EnvVarsList -join ',')",
    "--set-secrets=$($SecretBindings -join ',')",
    "--quiet"
) | Out-Null

Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
    "run", "services", "add-iam-policy-binding", $ServiceName,
    "--region=$Region",
    "--project=$ProjectId",
    "--member=serviceAccount:$RuntimeSa",
    "--role=roles/run.invoker",
    "--quiet"
) -Quiet | Out-Null

$publicBind = Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
    "run", "services", "add-iam-policy-binding", $ServiceName,
    "--region=$Region",
    "--project=$ProjectId",
    "--member=allUsers",
    "--role=roles/run.invoker",
    "--quiet"
) -Quiet -AllowFailure
$isPublicInvoker = ($publicBind.Code -eq 0)
if (-not $isPublicInvoker) {
    Write-Host "      -> Note: Organization Policy restricts 'allUsers'. IAM/OIDC Invoker auth is active." -ForegroundColor Yellow
}

$urlRes = Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
    "run", "services", "describe", $ServiceName,
    "--region=$Region",
    "--project=$ProjectId",
    "--format=value(status.url)",
    "--quiet"
) -Quiet
$ServiceUrl = $urlRes.Output.Trim()
Set-EnvFileKey -EnvPath $EnvFile -Key "SOLOLEDGER_CLOUD_URL" -Value $ServiceUrl
Write-Host "      -> Cloud Run URL: $ServiceUrl" -ForegroundColor Green

# 7. Configure Cloud Scheduler jobs
if (-not $SkipScheduler) {
    Write-Host "[8/8] Configuring Cloud Scheduler jobs ($Region)..." -ForegroundColor Cyan
    $Jobs = @(
        @{
            Name     = "sololedger-email-sync"
            Schedule = "*/10 * * * *"
            Uri      = "$ServiceUrl/api/v1/cloud/jobs/email-sync"
            Body     = '{"lookback_days":14,"max_messages":200,"backup_after_sync":true}'
        },
        @{
            Name     = "sololedger-snapshot-backup"
            Schedule = "0 3 * * *"
            Uri      = "$ServiceUrl/api/v1/cloud/jobs/snapshot-backup"
            Body     = '{"verify_archive_keys":true}'
        }
    )
    foreach ($job in $Jobs) {
        $jCheck = Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
            "scheduler", "jobs", "describe", $job.Name,
            "--location=$Region",
            "--project=$ProjectId",
            "--quiet"
        ) -Quiet -AllowFailure

        $bodyTmp = [System.IO.Path]::GetTempFileName()
        try {
            $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
            [System.IO.File]::WriteAllBytes($bodyTmp, $utf8NoBom.GetBytes($job.Body))
            if ($jCheck.Code -eq 0) {
                Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
                    "scheduler", "jobs", "update", "http", $job.Name,
                    "--location=$Region",
                    "--project=$ProjectId",
                    "--schedule=$($job.Schedule)",
                    "--time-zone=Asia/Seoul",
                    "--uri=$($job.Uri)",
                    "--http-method=POST",
                    "--oidc-service-account-email=$RuntimeSa",
                    "--oidc-token-audience=$ServiceUrl",
                    "--update-headers=Content-Type=application/json,X-CloudScheduler-Secret=$schedSecret",
                    "--message-body-from-file=$bodyTmp",
                    "--quiet"
                ) -Quiet | Out-Null
                Write-Host "      -> Updated scheduler job: $($job.Name)" -ForegroundColor Green
            } else {
                Invoke-Gcloud -Exe $GcloudExe -ArgsList @(
                    "scheduler", "jobs", "create", "http", $job.Name,
                    "--location=$Region",
                    "--project=$ProjectId",
                    "--schedule=$($job.Schedule)",
                    "--time-zone=Asia/Seoul",
                    "--uri=$($job.Uri)",
                    "--http-method=POST",
                    "--oidc-service-account-email=$RuntimeSa",
                    "--oidc-token-audience=$ServiceUrl",
                    "--headers=Content-Type=application/json,X-CloudScheduler-Secret=$schedSecret",
                    "--message-body-from-file=$bodyTmp",
                    "--quiet"
                ) -Quiet | Out-Null
                Write-Host "      -> Created scheduler job: $($job.Name)" -ForegroundColor Green
            }
        } finally {
            if (Test-Path $bodyTmp) { Remove-Item $bodyTmp -Force -ErrorAction SilentlyContinue }
        }
    }
} else {
    Write-Host "[8/8] Skipping Cloud Scheduler setup." -ForegroundColor DarkGray
}

# Live HTTPS Verification & Post-Deploy Atomic Snapshot Sync
if ($SeedFromLocal) {
    Write-Host "`n[Sync] Pushing consistent local SQLite snapshot to live Cloud Run revision..." -ForegroundColor Cyan
    $PythonExeSync = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    $syncPy = "from sololedger.cloud_sync import push_local_snapshot_to_cloud; r = push_local_snapshot_to_cloud(cloud_url=r'$ServiceUrl', api_key=r'$apiKey'); print(r['cloud_response']['fingerprint']['tx_count'])"
    $syncedTxCnt = (& $PythonExeSync -c $syncPy).Trim()
    if ($LASTEXITCODE -eq 0) {
        Write-Host "      -> Live container + GCS snapshot synchronized ($syncedTxCnt transactions)" -ForegroundColor Green
    }
}

Write-Host "`n[Verify] Probing live Cloud Run service..." -ForegroundColor Yellow
$probeHeaders = @{ "X-API-Key" = $apiKey }
if (-not $isPublicInvoker) {
    $tokRes = Invoke-Gcloud -Exe $GcloudExe -ArgsList @("auth", "print-identity-token", "--quiet") -Quiet
    $probeHeaders["Authorization"] = "Bearer $($tokRes.Output.Trim())"
}
$healthResp = Invoke-RestMethod -Uri "$ServiceUrl/health" -Method Get -Headers $probeHeaders -TimeoutSec 30
$summaryResp = Invoke-RestMethod -Uri "$ServiceUrl/api/v1/dashboard/summary" -Method Get -Headers $probeHeaders -TimeoutSec 30
$restoredTotal = 0
if ($summaryResp.monthly_periods) {
    $restoredTotal = ($summaryResp.monthly_periods | Measure-Object -Property tx_count -Sum).Sum
}

Write-Host "==========================================================" -ForegroundColor Green
Write-Host " [DEPLOYMENT COMPLETE]" -ForegroundColor Green
Write-Host " Cloud Run URL      : $ServiceUrl" -ForegroundColor Cyan
Write-Host " Dashboard Login    : $ServiceUrl/dashboard" -ForegroundColor Cyan
Write-Host " Android APK URL    : $ServiceUrl/download/apk" -ForegroundColor Cyan
Write-Host " Health Check       : $($healthResp.status) (v$($healthResp.version))" -ForegroundColor Green
Write-Host " Restored Tx Count  : $restoredTotal transactions" -ForegroundColor Green
Write-Host " Credentials Saved  : $EnvFile (SOLOLEDGER_API_KEY & SOLOLEDGER_CLOUD_URL)" -ForegroundColor Yellow
Write-Host "==========================================================" -ForegroundColor Green
