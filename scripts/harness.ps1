<#
.SYNOPSIS
    SoloLedger Harness Engineering CLI (verify | review-plan | graph | deploy-status | bump-version | log | commit-push | status)
.DESCRIPTION
    Unified development harness for SoloLedger:
    - review-plan   : Audits docs/DEVELOPMENT_PLAN.md against codebase modules, routes, tests, and version.
    - graph         : Audits multi-layer AST, runtime auto-wiring, SQLite FK, StateGraph, and BigQuery graph.
    - deploy-status : Audits deployed binaries (dist/SoloLedger.exe, SoloLedger-mobile.apk), version sync, shortcuts, dist/ isolation, and processes.
    - bump-version  : Increments semantic version (patch|minor|major) across __init__.py, pyproject.toml, deploy/cloudrun.yaml (and Android Gradle).
    - verify        : Runs 6-stage pipeline (plan_review -> compileall -> ruff -> schema_integrity -> graph_engineering -> pytest).
    - log           : Records a development change entry into CHANGELOG.md, CLAUDE.md, and logs/dev_changes.jsonl.
    - commit-push   : Auto-bumps version if runtime files changed -> runs verify -> records change logs -> git commit & push origin main.
    - status        : Prints repository sync status, version & deployment status, last verification result, and recent change logs.
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("verify", "review-plan", "graph", "deploy-status", "bump-version", "package", "log", "commit-push", "status")]
    [string]$Action = "status",

    [Parameter(Position = 1)]
    [Alias("Summary")]
    [string]$Message = "",

    [string]$Category = "feat",

    [ValidateSet("auto", "patch", "minor", "major", "none")]
    [string]$Bump = "auto",

    [switch]$IncludeAndroid,

    [switch]$IncludeMigrationZip,

    [switch]$Json
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

if ($env:Path -notlike "*\.local\bin*") {
    $env:Path = "$env:USERPROFILE\.local\bin;" + $env:Path
}

$LogsDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path $LogsDir)) {
    New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null
}

$LastVerifyFile = Join-Path $LogsDir "last_verification.json"
$VerifyHistoryFile = Join-Path $LogsDir "verification_history.jsonl"
$ArchGraphFile = Join-Path $LogsDir "architecture_graph.json"
$DevChangesFile = Join-Path $LogsDir "dev_changes.jsonl"
$ChangelogFile = Join-Path $RepoRoot "CHANGELOG.md"
$ClaudeFile = Join-Path $RepoRoot "CLAUDE.md"

function Get-ChangedFilesList {
    $ErrorActionPreference = "Continue"
    $raw = git status --porcelain 2>$null
    $ErrorActionPreference = "Stop"
    if (-not $raw) { return @() }
    $files = @()
    foreach ($line in ($raw -split "`r?`n")) {
        if ($line.Trim().Length -gt 3) {
            $f = $line.Substring(3).Trim()
            $files += $f
        }
    }
    return $files
}

function Invoke-PlanReview {
    Write-Host "==========================================================" -ForegroundColor Cyan
    Write-Host " [SoloLedger Harness] Development Plan & Spec Review" -ForegroundColor Cyan
    Write-Host "==========================================================" -ForegroundColor Cyan

    $ErrorActionPreference = "Continue"
    $pyCode = @"
import json
from sololedger.plan_verifier import parse_development_plan, verify_plan_traceability
plan = parse_development_plan()
rep = verify_plan_traceability()
print(json.dumps({'plan': plan, 'report': rep}, ensure_ascii=False))
"@
    $jsonOut = (uv run python -c $pyCode 2>&1 | Out-String).Trim()
    $exitCode = $LASTEXITCODE
    $ErrorActionPreference = "Stop"

    if ($exitCode -ne 0) {
        Write-Host "Failed to execute plan_verifier:" -ForegroundColor Red
        Write-Host $jsonOut
        exit 1
    }

    $data = $jsonOut | ConvertFrom-Json
    $rep = $data.report
    Write-Host "Package Version     : v$($rep.package_version)"
    Write-Host "Registered Endpoints: $($rep.registered_routes_count)"
    Write-Host "`nPhase Roadmap Status (docs/DEVELOPMENT_PLAN.md):" -ForegroundColor Yellow
    foreach ($p in $data.plan.phases) {
        $mark = if ($p.is_completed) { "[DONE]" } else { "[TODO]" }
        $color = if ($p.is_completed) { "Green" } else { "Cyan" }
        Write-Host "  $mark $($p.phase) (v$($p.version)) -> Deliverables: $($p.deliverables -join ', ')" -ForegroundColor $color
    }

    if ($rep.next_phase) {
        Write-Host "`nNext Target Phase:" -ForegroundColor Magenta
        Write-Host "  Phase       : $($rep.next_phase.phase) (v$($rep.next_phase.version))"
        Write-Host "  Deliverables: $($rep.next_phase.deliverables -join ', ')"
        Write-Host "  Endpoints   : $($rep.next_phase.documented_endpoints -join ', ')"
        Write-Host "  Tests       : $($rep.next_phase.expected_tests -join ', ')"
    }

    if (-not $rep.passed) {
        Write-Host "`n[PLAN REVIEW FAILED] Traceability Errors:" -ForegroundColor Red
        foreach ($err in $rep.errors) {
            Write-Host "  - $err" -ForegroundColor Red
        }
        exit 1
    } else {
        Write-Host "`n[PLAN REVIEW PASSED] All completed phases in DEVELOPMENT_PLAN.md match codebase & tests." -ForegroundColor Green
    }
}

function Invoke-GraphEngineeringReport {
    Write-Host "==========================================================" -ForegroundColor Cyan
    Write-Host " [SoloLedger Graph] Multi-Layer Engineering Graph Audit" -ForegroundColor Cyan
    Write-Host "==========================================================" -ForegroundColor Cyan

    $ErrorActionPreference = "Continue"
    $graphPy = @'
import json
from pathlib import Path
from sololedger.graph_engineering import verify_engineering_graph

rep = verify_engineering_graph()
out_path = Path("logs/architecture_graph.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
snapshot = {
    "passed": rep["passed"],
    "errors": rep["errors"],
    "summary": rep["summary"],
    "mermaid": rep["mermaid"],
    "graph": rep["graph"],
}
out_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({"passed": rep["passed"], "errors": rep["errors"], "summary": rep["summary"]}, ensure_ascii=False))
'@
    $graphOut = ($graphPy | uv run python - 2>&1 | Out-String).Trim()
    $graphExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"

    if ($graphExit -ne 0) {
        Write-Host "Failed to execute graph_engineering:" -ForegroundColor Red
        Write-Host $graphOut
        exit 1
    }

    $data = $graphOut | ConvertFrom-Json
    $sm = $data.summary
    Write-Host "Modules / Edges      : $($sm.module_count) modules / $($sm.module_edge_count) import edges"
    Write-Host "Circular Imports     : $($sm.cycle_count)"
    Write-Host "Untested Modules     : $($sm.untested_module_count)"
    Write-Host "Runtime Auto-Wires   : $($sm.autowire_verified_count)/5 verified"
    Write-Host "SQLite Tables / FKs  : $($sm.sqlite_table_count) tables / $($sm.fk_edge_count) foreign keys"
    Write-Host "StateGraph Nodes     : $($sm.state_graph_node_count) nodes"
    Write-Host "BigQuery Graph       : $($sm.bq_table_count) tables / $($sm.gql_query_count) GQL queries"
    Write-Host "Snapshot Saved       : $ArchGraphFile"

    if (-not $data.passed) {
        Write-Host "`n[GRAPH ENGINEERING FAILED] Invariant Violations:" -ForegroundColor Red
        foreach ($err in $data.errors) {
            Write-Host "  - $err" -ForegroundColor Red
        }
        exit 1
    }
    Write-Host "`n[GRAPH ENGINEERING PASSED] All 6 architectural & runtime graph invariants satisfied." -ForegroundColor Green
}

function Invoke-HarnessVerify {
    Write-Host "==========================================================" -ForegroundColor Cyan
    Write-Host " [SoloLedger Harness] Running 6-Stage Verification..." -ForegroundColor Cyan
    Write-Host "==========================================================" -ForegroundColor Cyan

    $startTime = Get-Date
    $steps = @()
    $overallPassed = $true
    $ErrorActionPreference = "Continue"

    # 1. Development Plan & Spec Traceability Review
    Write-Host "`n[1/6] Development Plan & Spec Traceability Check (plan_review)..." -ForegroundColor Yellow
    $planCheckCode = "from sololedger.plan_verifier import verify_plan_traceability; r = verify_plan_traceability(); assert r['passed'], 'Plan errors: ' + '; '.join(r['errors']); nxt = r['next_phase']['phase'] if r['next_phase'] else 'NONE'; print('Completed=' + ','.join(r['completed_phases']) + ', Next=' + nxt + ', Version=v' + r['package_version'])"
    $planOut = (uv run python -c $planCheckCode 2>&1 | Out-String)
    $planExit = $LASTEXITCODE
    $steps += [ordered]@{
        step   = "plan_review"
        passed = ($planExit -eq 0)
        output = $planOut.Trim()
    }
    if ($planExit -ne 0) {
        $overallPassed = $false
        Write-Host "  -> FAILED: Development plan traceability check failed." -ForegroundColor Red
        Write-Host $planOut
    } else {
        Write-Host "  -> PASSED ($($planOut.Trim()))" -ForegroundColor Green
    }

    # 2. Python Bytecode & Syntax Compilation Check
    Write-Host "`n[2/6] Syntax & Bytecode Compilation Check (compileall)..." -ForegroundColor Yellow
    $compileOut = (uv run python -m compileall -q src tests 2>&1 | Out-String)
    $compileExit = $LASTEXITCODE
    $steps += [ordered]@{
        step   = "compileall"
        passed = ($compileExit -eq 0)
        output = $compileOut.Trim()
    }
    if ($compileExit -ne 0) {
        $overallPassed = $false
        Write-Host "  -> FAILED: Syntax check failed." -ForegroundColor Red
        Write-Host $compileOut
    } else {
        Write-Host "  -> PASSED" -ForegroundColor Green
    }

    # 3. Static Analysis (Ruff Linter)
    Write-Host "`n[3/6] Static Code Analysis (ruff check)..." -ForegroundColor Yellow
    $ruffOut = (uv run ruff check src tests 2>&1 | Out-String)
    $ruffExit = $LASTEXITCODE
    $steps += [ordered]@{
        step   = "ruff_lint"
        passed = ($ruffExit -eq 0)
        output = $ruffOut.Trim()
    }
    if ($ruffExit -ne 0) {
        $overallPassed = $false
        Write-Host "  -> FAILED: Ruff linter reported issues." -ForegroundColor Red
        Write-Host $ruffOut
    } else {
        Write-Host "  -> PASSED" -ForegroundColor Green
    }

    # 4. SQLite DDL & Seed Rules Integrity Check
    Write-Host "`n[4/6] SQLite Schema & Seed Rules Integrity Check..." -ForegroundColor Yellow
    $schemaOut = (uv run python -c "from sololedger.db import init_db, get_connection; import tempfile, os; fd, p = tempfile.mkstemp(suffix='.db'); os.close(fd); init_db(p); c = get_connection(p); cur = c.cursor(); cur.execute('SELECT name, type FROM sqlite_master'); t_cnt = len([row for row in cur.fetchall() if row[1] == 'table' and not row[0].startswith('sqlite_')]); cur.execute('SELECT COUNT(*) FROM tax_classification_rules WHERE is_active=1'); r = cur.fetchone()[0]; c.close(); os.remove(p); assert t_cnt >= 5 and r >= 4; print(f'Tables={t_cnt}, ActiveSeedRules={r}')" 2>&1 | Out-String)
    $schemaExit = $LASTEXITCODE
    $steps += [ordered]@{
        step   = "schema_integrity"
        passed = ($schemaExit -eq 0)
        output = $schemaOut.Trim()
    }
    if ($schemaExit -ne 0) {
        $overallPassed = $false
        Write-Host "  -> FAILED: Schema integrity check failed." -ForegroundColor Red
        Write-Host $schemaOut
    } else {
        Write-Host "  -> PASSED ($($schemaOut.Trim()))" -ForegroundColor Green
    }

    # 5. Multi-Layer Graph Engineering Integrity Check
    Write-Host "`n[5/6] Multi-Layer Code, Runtime & Domain Graph Check (graph_engineering)..." -ForegroundColor Yellow
    $graphCheckPy = @'
import json
from pathlib import Path
from sololedger.graph_engineering import verify_engineering_graph
rep = verify_engineering_graph()
p = Path("logs/architecture_graph.json")
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps({"passed": rep["passed"], "errors": rep["errors"], "summary": rep["summary"], "mermaid": rep["mermaid"], "graph": rep["graph"]}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
assert rep["passed"], "Graph errors: " + "; ".join(rep["errors"])
s = rep["summary"]
print(f"Modules={s['module_count']}, Cycles={s['cycle_count']}, Untested={s['untested_module_count']}, AutoWires={s['autowire_verified_count']}/5, StateNodes={s['state_graph_node_count']}, BqTables={s['bq_table_count']}")
'@
    $graphOut = ($graphCheckPy | uv run python - 2>&1 | Out-String)
    $graphExit = $LASTEXITCODE
    $steps += [ordered]@{
        step   = "graph_engineering"
        passed = ($graphExit -eq 0)
        output = $graphOut.Trim()
    }
    if ($graphExit -ne 0) {
        $overallPassed = $false
        Write-Host "  -> FAILED: Graph engineering invariant check failed." -ForegroundColor Red
        Write-Host $graphOut
    } else {
        Write-Host "  -> PASSED ($($graphOut.Trim()))" -ForegroundColor Green
    }

    # 6. Automated Unit & Integration Tests (Pytest)
    Write-Host "`n[6/6] Automated Unit & Integration Test Suite (pytest)..." -ForegroundColor Yellow
    $pytestOut = (uv run pytest -q 2>&1 | Out-String)
    $pytestExit = $LASTEXITCODE
    $steps += [ordered]@{
        step   = "pytest"
        passed = ($pytestExit -eq 0)
        output = $pytestOut.Trim()
    }
    if ($pytestExit -ne 0) {
        $overallPassed = $false
        Write-Host "  -> FAILED: Pytest suite failed." -ForegroundColor Red
        Write-Host $pytestOut
    } else {
        $summaryLine = ($pytestOut.Trim() -split "`r?`n")[-1]
        Write-Host "  -> PASSED ($summaryLine)" -ForegroundColor Green
    }

    $ErrorActionPreference = "Stop"
    $durationMs = [int]((Get-Date) - $startTime).TotalMilliseconds
    $timestamp = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ssK")
    $statusStr = if ($overallPassed) { "PASSED" } else { "FAILED" }

    $reportObj = [ordered]@{
        timestamp   = $timestamp
        status      = $statusStr
        duration_ms = $durationMs
        steps       = $steps
    }

    $reportJson = $reportObj | ConvertTo-Json -Depth 6
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($LastVerifyFile, $reportJson + "`n", $utf8NoBom)

    $compactHistory = ($reportObj | ConvertTo-Json -Depth 6 -Compress)
    [System.IO.File]::AppendAllText($VerifyHistoryFile, $compactHistory + "`n", $utf8NoBom)

    Write-Host "`n==========================================================" -ForegroundColor Cyan
    if ($overallPassed) {
        Write-Host " [SoloLedger Harness] VERIFICATION PASSED (${durationMs}ms)" -ForegroundColor Green
    } else {
        Write-Host " [SoloLedger Harness] VERIFICATION FAILED (${durationMs}ms)" -ForegroundColor Red
    }
    Write-Host "==========================================================" -ForegroundColor Cyan

    if (-not $overallPassed) {
        exit 1
    }
}

function Add-DevelopmentLogEntry {
    param(
        [string]$LogSummary,
        [string]$LogCategory = "feat"
    )
    if ([string]::IsNullOrWhiteSpace($LogSummary)) {
        throw "Log summary (-Message / -Summary) is required."
    }

    $now = Get-Date
    $dateStr = $now.ToString("yyyy-MM-dd")
    $isoStr = $now.ToString("yyyy-MM-ddTHH:mm:ssK")
    $changedFiles = Get-ChangedFilesList
    $filesDisplay = if ($changedFiles.Count -gt 0) {
        if ($changedFiles.Count -le 4) {
            ($changedFiles -join ", ")
        } else {
            (($changedFiles | Select-Object -First 4) -join ", ") + " (+$($changedFiles.Count - 4) files)"
        }
    } else {
        "(working-tree)"
    }

    $parentCommit = "INITIAL"
    $ErrorActionPreference = "Continue"
    $revOut = git rev-parse --short HEAD 2>$null
    $revExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($revExit -eq 0 -and $revOut) {
        $parentCommit = ($revOut | Out-String).Trim()
    }

    $verifyStatus = "UNKNOWN"
    if (Test-Path $LastVerifyFile) {
        try {
            $vObj = Get-Content -Raw -Encoding UTF8 $LastVerifyFile | ConvertFrom-Json
            $verifyStatus = $vObj.status
        } catch {}
    }

    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $bt = [char]0x60

    # 1. Append to logs/dev_changes.jsonl
    $entryObj = [ordered]@{
        timestamp           = $isoStr
        date                = $dateStr
        category            = $LogCategory
        summary             = $LogSummary
        changed_files       = $changedFiles
        parent_commit       = $parentCommit
        verification_status = $verifyStatus
    }
    $entryJsonLine = ($entryObj | ConvertTo-Json -Depth 4 -Compress)
    [System.IO.File]::AppendAllText($DevChangesFile, $entryJsonLine + "`n", $utf8NoBom)

    # 2. Append row to CHANGELOG.md
    $rowLine = "| $dateStr | ${bt}${LogCategory}${bt} | ${bt}${filesDisplay}${bt} | $LogSummary | ${bt}${verifyStatus}${bt} |"
    if (Test-Path $ChangelogFile) {
        $existingChangelog = [System.IO.File]::ReadAllText($ChangelogFile, $utf8NoBom).TrimEnd()
        if (-not $existingChangelog.Contains($LogSummary)) {
            [System.IO.File]::WriteAllText($ChangelogFile, $existingChangelog + "`n" + $rowLine + "`n", $utf8NoBom)
        }
    }

    # 3. Append row to CLAUDE.md if present
    $claudeRow = "| $dateStr | $filesDisplay | [$LogCategory] $LogSummary |"
    if (Test-Path $ClaudeFile) {
        $existingClaude = [System.IO.File]::ReadAllText($ClaudeFile, $utf8NoBom).TrimEnd()
        if (-not $existingClaude.Contains($LogSummary)) {
            [System.IO.File]::WriteAllText($ClaudeFile, $existingClaude + "`n" + $claudeRow + "`n", $utf8NoBom)
        }
    }

    Write-Host "[SoloLedger Harness] Recorded development log: [$LogCategory] $LogSummary" -ForegroundColor Green
}

function Get-CurrentCodeVersion {
    $initFile = Join-Path $RepoRoot "src\sololedger\__init__.py"
    if (Test-Path $initFile) {
        $raw = Get-Content -Raw -Encoding UTF8 $initFile
        if ($raw -match '(?m)^__version__\s*=\s*["'']([^"'']+)["'']') {
            return $Matches[1].Trim()
        }
    }
    return "0.0.0"
}

function Get-HeadCodeVersion {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $raw = (git show HEAD:src/sololedger/__init__.py 2>$null | Out-String)
    $code = $LASTEXITCODE
    $ErrorActionPreference = $prev
    if ($code -eq 0 -and ($raw -match '(?m)^__version__\s*=\s*["'']([^"'']+)["'']')) {
        return $Matches[1].Trim()
    }
    return $null
}

function Get-RuntimeChangeFlags {
    $changed = Get-ChangedFilesList
    $hasRuntime = $false
    $hasAndroid = $false
    foreach ($f in $changed) {
        $norm = ($f -replace '\\', '/').Trim('"')
        if ($norm -match '^(src/sololedger/|scripts/desktop_entry\.py$|sql/|docs/USER_MANUAL\.html$|assets/sololedger\.ico$|Dockerfile$|docker-compose\.yml$|deploy/cloudrun\.yaml$|pyproject\.toml$)') {
            $hasRuntime = $true
        }
        if ($norm -match '^android/(app/src/|app/build\.gradle\.kts$|build\.gradle\.kts$|gradle/libs\.versions\.toml$)') {
            $hasAndroid = $true
        }
    }
    return [ordered]@{
        has_runtime = $hasRuntime
        has_android = $hasAndroid
    }
}

function Invoke-BumpVersion([string]$BumpLevel = "patch", [bool]$Android = $false, [bool]$AsJson = $false) {
    $pyBool = if ($Android) { "True" } else { "False" }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $pyCode = "import json; from sololedger.plan_verifier import bump_project_version; print(json.dumps(bump_project_version(bump='$BumpLevel', include_android=$pyBool), ensure_ascii=False))"
    $out = (uv run python -c $pyCode 2>&1 | Out-String).Trim()
    $exitCode = $LASTEXITCODE
    $ErrorActionPreference = $prev
    if ($exitCode -ne 0) {
        throw "Failed to bump project version ($BumpLevel):`n$out"
    }
    $res = $out | ConvertFrom-Json
    if ($AsJson) {
        Write-Output ($res | ConvertTo-Json -Depth 4)
        return
    }
    Write-Host "[SoloLedger Version] Bumped v$($res.previous_version) -> v$($res.new_version) ($($res.bump)) [$($res.updated_files -join ', ')]" -ForegroundColor Green
}

function Invoke-AutoVersionBumpIfNeeded([string]$BumpMode = "auto", [bool]$ForceAndroid = $false, [bool]$AsJson = $false) {
    if ($BumpMode -eq "none") {
        return
    }
    $currVer = Get-CurrentCodeVersion
    $headVer = Get-HeadCodeVersion
    $alreadyBumped = ($headVer -and ([version]$currVer -gt [version]$headVer))

    if ($BumpMode -eq "auto") {
        if ($alreadyBumped) {
            if ($AsJson) {
                Write-Output (@{ bumped = $false; reason = "already_bumped"; version = $currVer; head_version = $headVer } | ConvertTo-Json -Compress)
            } else {
                Write-Host "[Auto-Version] Version already incremented in working tree (v$headVer -> v$currVer)." -ForegroundColor Cyan
            }
            return
        }
        $flags = Get-RuntimeChangeFlags
        if ($flags.has_runtime -or $flags.has_android) {
            Invoke-BumpVersion -BumpLevel "patch" -Android ($ForceAndroid -or $flags.has_android) -AsJson $AsJson
        } elseif ($AsJson) {
            Write-Output (@{ bumped = $false; reason = "no_runtime_changes"; version = $currVer } | ConvertTo-Json -Compress)
        }
        return
    }

    Invoke-BumpVersion -BumpLevel $BumpMode -Android $ForceAndroid -AsJson $AsJson
}

function Get-DeploymentStatusReport {
    $DistDir = Join-Path $RepoRoot "dist"
    $ExePath = Join-Path $DistDir "SoloLedger.exe"
    $ApkPath = Join-Path $DistDir "SoloLedger-mobile.apk"
    $SmokeFile = Join-Path $RepoRoot "build\desktop_smoke_check.json"
    $RootShortcut = Join-Path $RepoRoot "SoloLedger.lnk"
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $DesktopShortcut = if ($DesktopDir) { Join-Path $DesktopDir "SoloLedger.lnk" } else { "" }
    $codeVersion = Get-CurrentCodeVersion
    $builtExeVersion = $null
    if (Test-Path $SmokeFile) {
        try {
            $smokeObj = Get-Content -Raw -Encoding UTF8 $SmokeFile | ConvertFrom-Json
            if ($smokeObj.version) { $builtExeVersion = [string]$smokeObj.version }
        } catch {}
    }

    $bundleCandidates = @()
    $srcDir = Join-Path $RepoRoot "src\sololedger"
    if (Test-Path $srcDir) {
        $bundleCandidates += @(Get-ChildItem -Path $srcDir -Recurse -File -Filter "*.py" -ErrorAction SilentlyContinue)
    }
    foreach ($rel in @("scripts\desktop_entry.py", "sql\schema.sql", "sql\bigquery_property_graph.sql", "docs\USER_MANUAL.html", "assets\sololedger.ico")) {
        $full = Join-Path $RepoRoot $rel
        if (Test-Path $full) {
            $bundleCandidates += (Get-Item $full)
        }
    }

    $exeExists = (Test-Path $ExePath)
    $exeStatus = "MISSING"
    $exeSizeMb = 0.0
    $exeLastWrite = $null
    $staleDesktopFiles = @()
    if ($exeExists) {
        $exeItem = Get-Item $ExePath
        $exeSizeMb = [Math]::Round($exeItem.Length / 1MB, 2)
        $exeLastWrite = $exeItem.LastWriteTime.ToString("yyyy-MM-ddTHH:mm:ssK")
        $staleDesktopFiles = @($bundleCandidates | Where-Object { $_.LastWriteTime -gt $exeItem.LastWriteTime } | ForEach-Object {
            $_.FullName.Substring($RepoRoot.Length + 1) -replace '\\', '/'
        })
        if ($builtExeVersion -and ($builtExeVersion -ne $codeVersion)) {
            $staleDesktopFiles += "version_mismatch(exe=v$builtExeVersion,code=v$codeVersion)"
        }
        if ($exeItem.Length -lt 10MB) {
            $staleDesktopFiles += "incomplete_binary(${exeSizeMb}MB)"
        }
        $exeStatus = if ($staleDesktopFiles.Count -eq 0) { "FRESH" } else { "STALE" }
    }

    $androidCandidates = @()
    $androidSrc = Join-Path $RepoRoot "android\app\src"
    if (Test-Path $androidSrc) {
        $androidCandidates += @(Get-ChildItem -Path $androidSrc -Recurse -File -ErrorAction SilentlyContinue)
    }
    foreach ($relA in @("android\app\build.gradle.kts", "android\build.gradle.kts", "android\gradle\libs.versions.toml")) {
        $fullA = Join-Path $RepoRoot $relA
        if (Test-Path $fullA) {
            $androidCandidates += (Get-Item $fullA)
        }
    }

    $apkExists = (Test-Path $ApkPath)
    $apkStatus = "MISSING"
    $apkSizeMb = 0.0
    $apkLastWrite = $null
    $staleApkFiles = @()
    if ($apkExists) {
        $apkItem = Get-Item $ApkPath
        $apkSizeMb = [Math]::Round($apkItem.Length / 1MB, 2)
        $apkLastWrite = $apkItem.LastWriteTime.ToString("yyyy-MM-ddTHH:mm:ssK")
        $staleApkFiles = @($androidCandidates | Where-Object { $_.LastWriteTime -gt $apkItem.LastWriteTime } | ForEach-Object {
            $_.FullName.Substring($RepoRoot.Length + 1) -replace '\\', '/'
        })
        $apkStatus = if ($staleApkFiles.Count -eq 0) { "FRESH" } else { "STALE" }
    }

    $distPollution = @()
    if (Test-Path $DistDir) {
        $distPollution = @(Get-ChildItem -Path $DistDir -Recurse -Force -File -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -match '\.(db|db-wal|db-shm|db-journal)$' -or $_.Name -like '.env*'
        } | ForEach-Object {
            $_.FullName.Substring($RepoRoot.Length + 1) -replace '\\', '/'
        })
    }

    $prodDbPath = Join-Path $RepoRoot "sololedger_prod.db"
    $prodDbExists = (Test-Path $prodDbPath)
    $prodDbKb = if ($prodDbExists) { [Math]::Round((Get-Item $prodDbPath).Length / 1KB, 1) } else { 0.0 }
    $EnvFilePath = Join-Path $RepoRoot ".env"
    $envExists = (Test-Path $EnvFilePath)

    $cloudUrl = ""
    $cloudApiKey = ""
    if ($envExists) {
        foreach ($ln in (Get-Content -Encoding UTF8 $EnvFilePath -ErrorAction SilentlyContinue)) {
            $trimmed = $ln.Trim()
            if (-not $trimmed -or $trimmed.StartsWith("#") -or -not $trimmed.Contains("=")) { continue }
            $eqIdx = $trimmed.IndexOf("=")
            $ek = $trimmed.Substring(0, $eqIdx).Trim()
            $ev = $trimmed.Substring($eqIdx + 1).Trim().Trim('"').Trim("'")
            if ($ek -eq "SOLOLEDGER_CLOUD_URL") { $cloudUrl = $ev.TrimEnd("/") }
            elseif ($ek -eq "SOLOLEDGER_API_KEY") { $cloudApiKey = $ev }
        }
    }

    $cloudStatus = "NOT_CONFIGURED"
    $cloudLiveVersion = $null
    if (-not [string]::IsNullOrWhiteSpace($cloudUrl)) {
        $prevErr = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $hdrs = @{}
            if ($cloudApiKey) { $hdrs["X-API-Key"] = $cloudApiKey }
            $crHealth = Invoke-RestMethod -Uri "$cloudUrl/health" -Method Get -Headers $hdrs -TimeoutSec 5 -ErrorAction Stop
            if ($crHealth -and $crHealth.version) {
                $cloudLiveVersion = [string]$crHealth.version
                $cloudStatus = if ($cloudLiveVersion -eq $codeVersion) { "FRESH" } else { "STALE" }
            } else {
                $cloudStatus = "UNREACHABLE"
            }
        } catch {
            $cloudStatus = "UNREACHABLE"
        } finally {
            $ErrorActionPreference = $prevErr
        }
    }

    $runningAppPids = @(Get-Process -Name "SoloLedger" -ErrorAction SilentlyContinue | ForEach-Object { [int]$_.Id })
    $PidFile = Join-Path $LogsDir "server.pid"
    $bgServerPid = $null
    $bgServerRunning = $false
    if (Test-Path $PidFile) {
        $rawPid = (Get-Content $PidFile -Raw -ErrorAction SilentlyContinue).Trim()
        if ($rawPid) {
            $bgServerPid = $rawPid
            $bgServerRunning = ($null -ne (Get-Process -Id $rawPid -ErrorAction SilentlyContinue))
        }
    }

    $RelZipName = "SoloLedger-v$codeVersion-win64.zip"
    $RelZipPath = Join-Path $DistDir $RelZipName
    $LatestZipPath = Join-Path $DistDir "SoloLedger-win64-latest.zip"
    $MigZipName = "SoloLedger-v$codeVersion-win64-full-migration.zip"
    $MigZipPath = Join-Path $DistDir $MigZipName

    $relZipExists = (Test-Path $RelZipPath)
    $latestZipExists = (Test-Path $LatestZipPath)
    $migZipExists = (Test-Path $MigZipPath)
    $relZipSizeMb = if ($relZipExists) { [Math]::Round((Get-Item $RelZipPath).Length / 1MB, 2) } else { 0.0 }
    $migZipSizeMb = if ($migZipExists) { [Math]::Round((Get-Item $MigZipPath).Length / 1MB, 2) } else { 0.0 }
    $relZipLastWrite = if ($relZipExists) { (Get-Item $RelZipPath).LastWriteTime.ToString("yyyy-MM-ddTHH:mm:ssK") } else { $null }
    $relZipStatus = "MISSING"
    if ($relZipExists) {
        if (-not $latestZipExists) {
            $relZipStatus = "STALE"
        } elseif ($exeExists -and ((Get-Item $RelZipPath).LastWriteTime -lt (Get-Item $ExePath).LastWriteTime.AddSeconds(-2))) {
            $relZipStatus = "STALE"
        } elseif ($exeStatus -eq "STALE") {
            $relZipStatus = "STALE"
        } else {
            $relZipStatus = "FRESH"
        }
    }

    return [ordered]@{
        version = $codeVersion
        desktop_exe = [ordered]@{
            path          = "dist/SoloLedger.exe"
            exists        = $exeExists
            status        = $exeStatus
            code_version  = $codeVersion
            built_version = $builtExeVersion
            size_mb       = $exeSizeMb
            last_write    = $exeLastWrite
            stale_files   = $staleDesktopFiles
        }
        release_zip = [ordered]@{
            path                  = "dist/$RelZipName"
            latest_path           = "dist/SoloLedger-win64-latest.zip"
            exists                = $relZipExists
            latest_exists         = $latestZipExists
            status                = $relZipStatus
            size_mb               = $relZipSizeMb
            last_write            = $relZipLastWrite
            migration_zip_path    = "dist/$MigZipName"
            migration_zip_exists  = $migZipExists
            migration_zip_size_mb = $migZipSizeMb
        }
        shortcuts = [ordered]@{
            workspace_lnk = (Test-Path $RootShortcut)
            desktop_lnk   = ([bool]$DesktopShortcut -and (Test-Path $DesktopShortcut))
        }
        android_apk = [ordered]@{
            path        = "dist/SoloLedger-mobile.apk"
            exists      = $apkExists
            status      = $apkStatus
            size_mb     = $apkSizeMb
            last_write  = $apkLastWrite
            stale_files = $staleApkFiles
        }
        cloud_run = [ordered]@{
            configured   = (-not [string]::IsNullOrWhiteSpace($cloudUrl))
            url          = $cloudUrl
            status       = $cloudStatus
            live_version = $cloudLiveVersion
            code_version = $codeVersion
        }
        isolation = [ordered]@{
            dist_clean     = ($distPollution.Count -eq 0)
            polluted_files = $distPollution
            prod_db_exists = $prodDbExists
            prod_db_kb     = $prodDbKb
            dotenv_exists  = $envExists
        }
        processes = [ordered]@{
            desktop_running      = ($runningAppPids.Count -gt 0)
            desktop_pids         = $runningAppPids
            bg_server_running    = $bgServerRunning
            bg_server_pid        = $bgServerPid
        }
    }
}

function Invoke-DeployStatus([bool]$AsJson = $false) {
    $rep = Get-DeploymentStatusReport
    if ($AsJson) {
        Write-Output ($rep | ConvertTo-Json -Depth 6)
        return
    }

    Write-Host "==========================================================" -ForegroundColor Cyan
    Write-Host " [SoloLedger Deploy] Deployment Program & Isolation Audit" -ForegroundColor Cyan
    Write-Host "==========================================================" -ForegroundColor Cyan

    $exeColor = if ($rep.desktop_exe.status -eq "FRESH") { "Green" } else { "Yellow" }
    $verNote = if ($rep.desktop_exe.built_version) { "v$($rep.desktop_exe.built_version)" } else { "v$($rep.version)" }
    Write-Host "Package Version                   : v$($rep.version)" -ForegroundColor Cyan
    Write-Host "Desktop App (dist/SoloLedger.exe) : $($rep.desktop_exe.status) ($verNote, $($rep.desktop_exe.size_mb) MB, Built=$($rep.desktop_exe.last_write))" -ForegroundColor $exeColor
    if ($rep.desktop_exe.stale_files.Count -gt 0) {
        Write-Host "  -> Newer runtime files ($($rep.desktop_exe.stale_files.Count)): $($rep.desktop_exe.stale_files -join ', ')" -ForegroundColor Yellow
        Write-Host "  -> Action required: powershell -ExecutionPolicy Bypass -File scripts/build_desktop.ps1" -ForegroundColor Yellow
    }

    Write-Host "Shortcuts (Workspace / Desktop)   : Workspace=$($rep.shortcuts.workspace_lnk), Desktop=$($rep.shortcuts.desktop_lnk)"

    $zipColor = if ($rep.release_zip.status -eq "FRESH") { "Green" } else { "Yellow" }
    $migNote = if ($rep.release_zip.migration_zip_exists) { "Present ($($rep.release_zip.migration_zip_size_mb) MB)" } else { "None" }
    Write-Host "Release ZIP ($($rep.release_zip.path)) : $($rep.release_zip.status) ($($rep.release_zip.size_mb) MB, Latest=$($rep.release_zip.latest_exists), Migration=$migNote)" -ForegroundColor $zipColor
    if ($rep.release_zip.status -ne "FRESH") {
        Write-Host "  -> Action required: powershell -ExecutionPolicy Bypass -File scripts/package_release.ps1" -ForegroundColor Yellow
    }

    $apkColor = if ($rep.android_apk.status -eq "FRESH") { "Green" } else { "Yellow" }
    Write-Host "Android APK (SoloLedger-mobile)   : $($rep.android_apk.status) ($($rep.android_apk.size_mb) MB, Built=$($rep.android_apk.last_write))" -ForegroundColor $apkColor
    if ($rep.android_apk.stale_files.Count -gt 0) {
        Write-Host "  -> Newer android files ($($rep.android_apk.stale_files.Count)): $(($rep.android_apk.stale_files | Select-Object -First 4) -join ', ')" -ForegroundColor DarkYellow
    }

    if ($rep.cloud_run.configured) {
        $crColor = if ($rep.cloud_run.status -eq "FRESH") { "Green" } else { "Yellow" }
        $crVerNote = if ($rep.cloud_run.live_version) { "live=v$($rep.cloud_run.live_version), code=v$($rep.cloud_run.code_version)" } else { "unreachable" }
        Write-Host "Cloud Run ($($rep.cloud_run.url)) : $($rep.cloud_run.status) ($crVerNote)" -ForegroundColor $crColor
        if ($rep.cloud_run.status -eq "STALE") {
            Write-Host "  -> Action required: powershell -ExecutionPolicy Bypass -File scripts/deploy_cloudrun.ps1 -SeedFromLocal" -ForegroundColor Yellow
        }
    }

    $isoColor = if ($rep.isolation.dist_clean) { "Green" } else { "Red" }
    $isoLabel = if ($rep.isolation.dist_clean) { "CLEAN" } else { "POLLUTED ($($rep.isolation.polluted_files -join ', '))" }
    Write-Host "dist/ Runtime Isolation           : $isoLabel" -ForegroundColor $isoColor
    Write-Host "Production Assets (Root)          : sololedger_prod.db=$($rep.isolation.prod_db_exists) ($($rep.isolation.prod_db_kb) KB), .env=$($rep.isolation.dotenv_exists)"

    $procDesc = if ($rep.processes.desktop_running) { "RUNNING (PID=$($rep.processes.desktop_pids -join ','))" } else { "STOPPED" }
    $bgDesc = if ($rep.processes.bg_server_running) { "RUNNING (PID=$($rep.processes.bg_server_pid))" } else { "NONE" }
    Write-Host "Active Processes                  : Desktop=$procDesc, BackgroundServer=$bgDesc"
}

switch ($Action) {
    "review-plan" {
        Invoke-PlanReview
    }
    "graph" {
        Invoke-GraphEngineeringReport
    }
    "deploy-status" {
        Invoke-DeployStatus -AsJson $Json
    }
    "bump-version" {
        Invoke-AutoVersionBumpIfNeeded -BumpMode $Bump -ForceAndroid $IncludeAndroid -AsJson $Json
    }
    "package" {
        $pkgScript = Join-Path $RepoRoot "scripts\package_release.ps1"
        $pkgArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $pkgScript)
        if ($IncludeMigrationZip) { $pkgArgs += "-IncludeMigrationZip" }
        if ($Json) { $pkgArgs += "-Json" }
        & powershell @pkgArgs
        if ($LASTEXITCODE -ne 0) {
            throw "Release packaging failed with exit code $LASTEXITCODE."
        }
    }
    "verify" {
        Invoke-HarnessVerify
    }
    "log" {
        Add-DevelopmentLogEntry -LogSummary $Message -LogCategory $Category
    }
    "commit-push" {
        if ([string]::IsNullOrWhiteSpace($Message)) {
            throw "Commit message (-Message) is required for commit-push."
        }
        # Step 0: Auto-bump semantic version if runtime files changed and version was not bumped yet
        Invoke-AutoVersionBumpIfNeeded -BumpMode $Bump -ForceAndroid $IncludeAndroid

        # Step 1: Run full 6-stage verification pipeline (includes plan_review & graph_engineering)
        Invoke-HarnessVerify

        # Step 2: Log changes to CHANGELOG.md, CLAUDE.md, and logs/dev_changes.jsonl
        Add-DevelopmentLogEntry -LogSummary $Message -LogCategory $Category

        # Step 3: Stage all files, commit, and push to origin main
        Write-Host "`n[SoloLedger Harness] Staging, committing, and pushing to origin/main..." -ForegroundColor Cyan
        $ErrorActionPreference = "Continue"
        git add -A
        $commitTitle = "[$Category] $Message"
        git commit -m $commitTitle
        if ($LASTEXITCODE -ne 0) {
            throw "git commit failed."
        }
        $newSha = (git rev-parse --short HEAD | Out-String).Trim()
        Write-Host "  -> Created commit: $newSha ($commitTitle)" -ForegroundColor Green

        git push -u origin main
        if ($LASTEXITCODE -ne 0) {
            throw "git push origin main failed."
        }
        $ErrorActionPreference = "Stop"
        Write-Host "  -> Successfully pushed $newSha to https://github.com/kiyoubeo/solo-ledger.git (main)" -ForegroundColor Green

        $depCheck = Get-DeploymentStatusReport
        if ($depCheck.desktop_exe.status -eq "STALE") {
            Write-Host "`n[Deploy Warning] dist/SoloLedger.exe is STALE ($($depCheck.desktop_exe.stale_files -join ', ')). Run scripts/build_desktop.ps1 now!" -ForegroundColor Yellow
        }
    }
    "status" {
        Write-Host "==========================================================" -ForegroundColor Cyan
        Write-Host " [SoloLedger Harness] Status Overview" -ForegroundColor Cyan
        Write-Host "==========================================================" -ForegroundColor Cyan
        $ErrorActionPreference = "Continue"
        $branch = (git branch --show-current 2>$null | Out-String).Trim()
        $remotes = (git remote -v 2>$null | Out-String).Trim()
        $ErrorActionPreference = "Stop"
        Write-Host "Branch : $branch"
        Write-Host "Remote :`n$remotes"

        $dirty = Get-ChangedFilesList
        if ($dirty.Count -eq 0) {
            Write-Host "Working Tree : CLEAN" -ForegroundColor Green
        } else {
            Write-Host "Working Tree : DIRTY ($($dirty.Count) modified/untracked files)" -ForegroundColor Yellow
            $dirty | ForEach-Object { Write-Host "  - $_" }
        }

        if (Test-Path $LastVerifyFile) {
            $v = Get-Content -Raw -Encoding UTF8 $LastVerifyFile | ConvertFrom-Json
            $color = if ($v.status -eq "PASSED") { "Green" } else { "Red" }
            Write-Host "Last Verify  : $($v.status) at $($v.timestamp) ($($v.duration_ms)ms)" -ForegroundColor $color
        } else {
            Write-Host "Last Verify  : NONE" -ForegroundColor Yellow
        }

        $depSummary = Get-DeploymentStatusReport
        $depColor = if ($depSummary.desktop_exe.status -eq "FRESH" -and $depSummary.isolation.dist_clean) { "Green" } else { "Yellow" }
        $isoTag = if ($depSummary.isolation.dist_clean) { "CLEAN" } else { "POLLUTED" }
        Write-Host "Deploy App   : Desktop=$($depSummary.desktop_exe.status) ($($depSummary.desktop_exe.size_mb)MB), APK=$($depSummary.android_apk.status), dist=$isoTag" -ForegroundColor $depColor

        if (Test-Path $DevChangesFile) {
            Write-Host "`nRecent Development Logs (logs/dev_changes.jsonl):" -ForegroundColor Cyan
            Get-Content -Encoding UTF8 $DevChangesFile | Select-Object -Last 5 | ForEach-Object {
                $item = $_ | ConvertFrom-Json
                Write-Host "  [$($item.timestamp)] [$($item.category)] $($item.summary) (verify=$($item.verification_status))"
            }
        }
    }
}
