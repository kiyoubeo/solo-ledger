<#
.SYNOPSIS
    Package SoloLedger Windows Standalone Executable into Distributable ZIP Archive(s)
.DESCRIPTION
    Creates clean, zero-pollution ZIP distribution packages under dist/ using OS temp staging
    (never leaving .db or .env files inside dist/ or build/):
      1. Clean Install Package (Default, always generated):
         - dist\SoloLedger-v<Version>-win64.zip
         - dist\SoloLedger-win64-latest.zip
         Contains: SoloLedger\SoloLedger.exe, .env (clean template), .env.example,
                   USER_MANUAL.html, SoloLedger-mobile.apk (if present), README_설치안내.txt
      2. Full PC Migration Package (Optional via -IncludeMigrationZip):
         - dist\SoloLedger-v<Version>-win64-full-migration.zip
         Contains: SoloLedger\SoloLedger.exe, active .env, hot-backed-up sololedger_prod.db,
                   archive\ (normalized, original, exports, configs; excludes browser_profile & old backups),
                   USER_MANUAL.html, SoloLedger-mobile.apk, README_이전안내.txt
#>
param(
    [switch]$IncludeMigrationZip,
    [switch]$KeepOldVersions,
    [switch]$Json
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$DistDir = Join-Path $RepoRoot "dist"
$ExePath = Join-Path $DistDir "SoloLedger.exe"
$ApkPath = Join-Path $DistDir "SoloLedger-mobile.apk"
$ManualPath = Join-Path $RepoRoot "docs\USER_MANUAL.html"
$EnvExamplePath = Join-Path $RepoRoot ".env.example"
$EnvProdPath = Join-Path $RepoRoot ".env"
$ProdDbPath = Join-Path $RepoRoot "sololedger_prod.db"
$ArchiveDir = Join-Path $RepoRoot "archive"
$InitFile = Join-Path $RepoRoot "src\sololedger\__init__.py"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $ExePath)) {
    throw "Standalone executable not found at $ExePath. Run scripts/build_desktop.ps1 first."
}
if ((Get-Item $ExePath).Length -lt 10MB) {
    throw "Standalone executable at $ExePath is incomplete ($((Get-Item $ExePath).Length) bytes). Rebuild via scripts/build_desktop.ps1 first."
}

$Version = "0.0.0"
if (Test-Path $InitFile) {
    $initRaw = Get-Content -Raw -Encoding UTF8 $InitFile
    if ($initRaw -match '(?m)^__version__\s*=\s*["'']([^"'']+)["'']') {
        $Version = $Matches[1].Trim()
    }
}

if (-not (Test-Path $DistDir)) {
    New-Item -ItemType Directory -Force -Path $DistDir | Out-Null
}

function New-ZipFromStagingFolder([string]$StagingParentDir, [string]$DestZipPath) {
    $tmpZip = Join-Path ([System.IO.Path]::GetTempPath()) ("sololedger_zip_" + [guid]::NewGuid().ToString("N") + ".zip")
    try {
        if (Test-Path $tmpZip) {
            Remove-Item -LiteralPath $tmpZip -Force
        }
        [System.IO.Compression.ZipFile]::CreateFromDirectory(
            $StagingParentDir,
            $tmpZip,
            [System.IO.Compression.CompressionLevel]::Optimal,
            $false
        )
        Move-Item -LiteralPath $tmpZip -Destination $DestZipPath -Force
    } finally {
        if (Test-Path $tmpZip) {
            Remove-Item -LiteralPath $tmpZip -Force -ErrorAction SilentlyContinue
        }
    }
}

if (-not $KeepOldVersions) {
    $oldZips = @(Get-ChildItem -Path $DistDir -Filter "SoloLedger-v*-win64*.zip" -File -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -ne "SoloLedger-v$Version-win64.zip" -and $_.Name -ne "SoloLedger-v$Version-win64-full-migration.zip"
    })
    foreach ($old in $oldZips) {
        Remove-Item -LiteralPath $old.FullName -Force -ErrorAction SilentlyContinue
    }
}

$CleanZipName = "SoloLedger-v$Version-win64.zip"
$CleanZipPath = Join-Path $DistDir $CleanZipName
$LatestZipPath = Join-Path $DistDir "SoloLedger-win64-latest.zip"
$MigrationZipName = "SoloLedger-v$Version-win64-full-migration.zip"
$MigrationZipPath = Join-Path $DistDir $MigrationZipName

$utf8Bom = New-Object System.Text.UTF8Encoding($true)

# ---------------------------------------------------------------------------
# 1. Clean Distribution Package (No personal secrets or ledger data)
# ---------------------------------------------------------------------------
$CleanTempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("sololedger_clean_stage_" + [guid]::NewGuid().ToString("N"))
try {
    $AppFolder = Join-Path $CleanTempRoot "SoloLedger"
    New-Item -ItemType Directory -Force -Path $AppFolder | Out-Null

    Copy-Item -LiteralPath $ExePath -Destination (Join-Path $AppFolder "SoloLedger.exe") -Force
    if (Test-Path $EnvExamplePath) {
        Copy-Item -LiteralPath $EnvExamplePath -Destination (Join-Path $AppFolder ".env.example") -Force
        Copy-Item -LiteralPath $EnvExamplePath -Destination (Join-Path $AppFolder ".env") -Force
    }
    if (Test-Path $ManualPath) {
        Copy-Item -LiteralPath $ManualPath -Destination (Join-Path $AppFolder "USER_MANUAL.html") -Force
    }
    if (Test-Path $ApkPath) {
        Copy-Item -LiteralPath $ApkPath -Destination (Join-Path $AppFolder "SoloLedger-mobile.apk") -Force
    }

    $cleanReadme = @"
====================================================================
 SoloLedger v$Version — Windows 단독 실행형 포터블 패키지 안내
====================================================================

1. 설치 및 즉시 실행 방법
   - 이 압축파일을 원하는 위치(예: C:\SoloLedger)에 압축 해제합니다.
   - 폴더 안의 [SoloLedger.exe]를 더블클릭하면 별도 Python 설치 없이 즉시 실행됩니다.
   - 최초 실행 시 깨끗한 신규 원장(sololedger_prod.db)과 증빙 폴더(archive\)가 자동 생성됩니다.

2. 환경설정 (.env) 안내 (선택 사항)
   - 기본 동봉된 [.env]는 초기 템플릿 상태입니다(개인 보안키·기존 원장 미포함).
   - 외부 접근 보안 키 변경이나 국세청 사업자조회(NTS_API_SERVICE_KEY),
     영수증 AI 인식(GEMINI_API_KEY), 텔레그램 봇(TELEGRAM_BOT_TOKEN) 연동을 원하시면
     [.env] 파일을 메모장으로 열어 값을 입력한 뒤 프로그램을 다시 실행하세요.

3. 동봉 구성품
   - SoloLedger.exe        : Windows 데스크톱 독립 실행 프로그램 (내장 서버 + WebView2 UI)
   - .env / .env.example   : 초기 환경변수 설정 파일 및 예시 원본
   - USER_MANUAL.html      : 오프라인 사용자 매뉴얼 (브라우저로 열기 가능)
   - SoloLedger-mobile.apk : Android 스마트폰 연동 앱 설치 파일
====================================================================
"@
    [System.IO.File]::WriteAllText((Join-Path $AppFolder "README_설치안내.txt"), $cleanReadme, $utf8Bom)

    New-ZipFromStagingFolder -StagingParentDir $CleanTempRoot -DestZipPath $CleanZipPath
    Copy-Item -LiteralPath $CleanZipPath -Destination $LatestZipPath -Force
} finally {
    if (Test-Path $CleanTempRoot) {
        Remove-Item -LiteralPath $CleanTempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$cleanSizeMb = [Math]::Round((Get-Item $CleanZipPath).Length / 1MB, 2)
if (-not $Json) {
    Write-Host "[Package] Clean Release ZIP   : $CleanZipPath ($cleanSizeMb MB)" -ForegroundColor Green
    Write-Host "[Package] Latest Release Copy : $LatestZipPath ($cleanSizeMb MB)" -ForegroundColor Cyan
}

# ---------------------------------------------------------------------------
# 2. Full PC Migration Package (Optional: includes active .env + hot DB + archive)
# ---------------------------------------------------------------------------
$migCreated = $false
$migSizeMb = 0.0
if ($IncludeMigrationZip) {
    $MigOuterStage = Join-Path ([System.IO.Path]::GetTempPath()) ("sololedger_mig_outer_" + [guid]::NewGuid().ToString("N"))
    try {
        $MigAppFolder = Join-Path $MigOuterStage "SoloLedger"
        New-Item -ItemType Directory -Force -Path $MigAppFolder | Out-Null

        Copy-Item -LiteralPath $ExePath -Destination (Join-Path $MigAppFolder "SoloLedger.exe") -Force
        if (Test-Path $EnvProdPath) {
            Copy-Item -LiteralPath $EnvProdPath -Destination (Join-Path $MigAppFolder ".env") -Force
        } elseif (Test-Path $EnvExamplePath) {
            Copy-Item -LiteralPath $EnvExamplePath -Destination (Join-Path $MigAppFolder ".env") -Force
        }
        if (Test-Path $EnvExamplePath) {
            Copy-Item -LiteralPath $EnvExamplePath -Destination (Join-Path $MigAppFolder ".env.example") -Force
        }
        if (Test-Path $ManualPath) {
            Copy-Item -LiteralPath $ManualPath -Destination (Join-Path $MigAppFolder "USER_MANUAL.html") -Force
        }
        if (Test-Path $ApkPath) {
            Copy-Item -LiteralPath $ApkPath -Destination (Join-Path $MigAppFolder "SoloLedger-mobile.apk") -Force
        }

        if (Test-Path $ProdDbPath) {
            $DestDb = Join-Path $MigAppFolder "sololedger_prod.db"
            if (Test-Path $PythonExe) {
                $backupPy = @"
import sqlite3
src = sqlite3.connect(r'$ProdDbPath')
dst = sqlite3.connect(r'$DestDb')
src.backup(dst)
dst.close()
src.close()
"@
                & $PythonExe -c $backupPy
                if ($LASTEXITCODE -ne 0) {
                    throw "Hot SQLite backup failed while building migration ZIP."
                }
            } else {
                Copy-Item -LiteralPath $ProdDbPath -Destination $DestDb -Force
            }
        }

        if (Test-Path $ArchiveDir) {
            $DestArchive = Join-Path $MigAppFolder "archive"
            New-Item -ItemType Directory -Force -Path $DestArchive | Out-Null

            foreach ($jsonCfg in @("corp_card_policy.json", "email_watcher_config.json", "coupang_orders_auto.json")) {
                $srcCfg = Join-Path $ArchiveDir $jsonCfg
                if (Test-Path $srcCfg) {
                    Copy-Item -LiteralPath $srcCfg -Destination (Join-Path $DestArchive $jsonCfg) -Force
                }
            }

            foreach ($sub in @("normalized", "original", "exports", "by_card")) {
                $srcSub = Join-Path $ArchiveDir $sub
                if (Test-Path $srcSub) {
                    $dstSub = Join-Path $DestArchive $sub
                    $prevPref = $ErrorActionPreference
                    $ErrorActionPreference = "Continue"
                    & robocopy $srcSub $dstSub /E /NFL /NDL /NJH /NJS /NC /NS /NP /MT:8 | Out-Null
                    $rc = $LASTEXITCODE
                    $ErrorActionPreference = $prevPref
                    if ($rc -ge 8) {
                        throw "robocopy failed copying archive\$sub (exit=$rc)."
                    }
                }
            }
        }

        $migReadme = @"
====================================================================
 SoloLedger v$Version — 내 다른 PC 이전용 풀 패키지 (원장·증빙·보안키 포함)
====================================================================

[보안 주의사항]
본 압축파일에는 실제 법인 운영 원장(sololedger_prod.db), 영수증·거래명세서 증빙(archive\),
그리고 현재 운영 중인 보안 인증 키(.env)가 모두 포함되어 있습니다.
반드시 본인 소유 PC 이전 또는 오프라인 백업 용도로만 보관하시고 외부에 공유하지 마세요.

1. 다른 Windows PC에서 바로 이어서 사용하는 방법
   - 새 PC의 원하는 폴더(예: C:\SoloLedger)에 압축을 해제합니다.
   - 폴더 안의 [SoloLedger.exe]를 실행하면 기존 거래내역·카드정책·증빙 파일이
     100% 동일한 상태로 즉시 열립니다.
====================================================================
"@
        [System.IO.File]::WriteAllText((Join-Path $MigAppFolder "README_이전안내.txt"), $migReadme, $utf8Bom)

        New-ZipFromStagingFolder -StagingParentDir $MigOuterStage -DestZipPath $MigrationZipPath
        $migCreated = $true
        $migSizeMb = [Math]::Round((Get-Item $MigrationZipPath).Length / 1MB, 2)
        if (-not $Json) {
            Write-Host "[Package] Full Migration ZIP  : $MigrationZipPath ($migSizeMb MB)" -ForegroundColor Yellow
        }
    } finally {
        if (Test-Path $MigOuterStage) {
            Remove-Item -LiteralPath $MigOuterStage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($Json) {
    $result = [ordered]@{
        version            = $Version
        clean_zip          = "dist/$CleanZipName"
        latest_zip         = "dist/SoloLedger-win64-latest.zip"
        clean_size_mb      = $cleanSizeMb
        migration_created  = $migCreated
        migration_zip      = if ($migCreated) { "dist/$MigrationZipName" } else { $null }
        migration_size_mb  = $migSizeMb
    }
    Write-Output ($result | ConvertTo-Json -Depth 4)
}
