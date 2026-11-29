# Stop hook: Ensures all edits are verified, logged, committed, pushed, version-synced, and deployed binaries are kept fresh & isolated
$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

try {
    $rawInput = [Console]::In.ReadToEnd()
    $RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    Set-Location $RepoRoot

    if (-not [string]::IsNullOrWhiteSpace($rawInput)) {
        $payload = $rawInput | ConvertFrom-Json
        if ($payload.terminationReason -and $payload.terminationReason -ne "NO_TOOL_CALL") {
            Write-Output '{"decision":"allow"}'
            exit 0
        }
    }

    $dirty = git status --porcelain 2>$null
    $branchStatus = git status -sb 2>$null | Select-Object -First 1

    $hasUncommitted = (-not [string]::IsNullOrWhiteSpace(($dirty | Out-String)))
    $hasUnpushed = ($branchStatus -match "\[ahead\s+\d+\]")

    # Read active source version
    $InitFile = Join-Path $RepoRoot "src\sololedger\__init__.py"
    $codeVersion = ""
    if (Test-Path $InitFile) {
        $initRaw = Get-Content -Raw -Encoding UTF8 $InitFile
        if ($initRaw -match '(?m)^__version__\s*=\s*["'']([^"'']+)["'']') {
            $codeVersion = $Matches[1].Trim()
        }
    }

    # Deployment Program Guard:
    # 1) No stray .db / .env runtime state files inside dist/
    $DistDir = Join-Path $RepoRoot "dist"
    $strayDistFiles = @()
    if (Test-Path $DistDir) {
        $strayDistFiles = @(Get-ChildItem -Path $DistDir -Recurse -Force -File -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -match '\.(db|db-wal|db-shm|db-journal)$' -or $_.Name -like '.env*'
        } | ForEach-Object { $_.Name })
    }

    # 2) dist/SoloLedger.exe AND dist/SoloLedger-v<Version>-win64.zip must be fresh & version-matched
    $ExePath = Join-Path $DistDir "SoloLedger.exe"
    $staleExeSources = @()
    $exeVersionMismatch = ""
    $staleReleaseZip = ""
    if (Test-Path $ExePath) {
        $exeItem = Get-Item $ExePath
        $exeTime = $exeItem.LastWriteTime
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
        $staleExeSources = @($bundleCandidates | Where-Object { $_.LastWriteTime -gt $exeTime } | ForEach-Object { $_.Name } | Select-Object -Unique)

        $SmokeFile = Join-Path $RepoRoot "build\desktop_smoke_check.json"
        if ($codeVersion -and (Test-Path $SmokeFile)) {
            try {
                $smokeObj = Get-Content -Raw -Encoding UTF8 $SmokeFile | ConvertFrom-Json
                if ($smokeObj.version -and ($smokeObj.version -ne $codeVersion)) {
                    $exeVersionMismatch = "exe=v$($smokeObj.version) != source=v$codeVersion"
                }
            } catch {}
        }

        if ($codeVersion) {
            $VerZip = Join-Path $DistDir "SoloLedger-v$codeVersion-win64.zip"
            $LatestZip = Join-Path $DistDir "SoloLedger-win64-latest.zip"
            if (-not (Test-Path $VerZip) -or -not (Test-Path $LatestZip)) {
                $staleReleaseZip = "missing SoloLedger-v$codeVersion-win64.zip"
            } elseif ((Get-Item $VerZip).LastWriteTime -lt $exeTime.AddSeconds(-2)) {
                $staleReleaseZip = "SoloLedger-v$codeVersion-win64.zip older than SoloLedger.exe"
            }
        }
    }

    # 3) If HEAD commit touched android/, dist/SoloLedger-mobile.apk must be up to date with those files
    $staleApkFiles = @()
    $headFiles = @(git diff-tree --no-commit-id --name-only -r HEAD 2>$null)
    $androidHeadFiles = @($headFiles | Where-Object { $_ -like "android/*" })
    if ($androidHeadFiles.Count -gt 0) {
        $ApkPath = Join-Path $DistDir "SoloLedger-mobile.apk"
        if (-not (Test-Path $ApkPath)) {
            $staleApkFiles = $androidHeadFiles
        } else {
            $apkTime = (Get-Item $ApkPath).LastWriteTime
            foreach ($relAndroid in $androidHeadFiles) {
                $fullAndroid = Join-Path $RepoRoot ($relAndroid -replace '/', '\')
                if ((Test-Path $fullAndroid) -and ((Get-Item $fullAndroid).LastWriteTime -gt $apkTime)) {
                    $staleApkFiles += $relAndroid
                }
            }
        }
    }

    $guardReason = ""
    if ($hasUncommitted -or $hasUnpushed) {
        $guardReason = "[SoloLedger Harness Guard] Uncommitted changes or unpushed commits detected. Run: powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 commit-push -Message '<summary>' -Category '<feat|fix|docs|chore>' to verify, log changes, commit, and push to origin/main before ending the turn."
    } elseif ($strayDistFiles.Count -gt 0) {
        $joinedStray = ($strayDistFiles -join ", ")
        $guardReason = "[SoloLedger Deploy Guard] Stray runtime DB/.env file(s) detected inside dist/ ($joinedStray). Remove stray files in dist/ or run scripts/build_desktop.ps1 so dist/ remains isolated from production ledger."
    } elseif ($staleExeSources.Count -gt 0 -or (-not [string]::IsNullOrWhiteSpace($exeVersionMismatch))) {
        $detail = if ($exeVersionMismatch) { $exeVersionMismatch } else { (($staleExeSources | Select-Object -First 5) -join ", ") }
        $guardReason = "[SoloLedger Deploy Guard] Deployed desktop binary dist/SoloLedger.exe is STALE ($detail). Run: powershell -ExecutionPolicy Bypass -File scripts/build_desktop.ps1 to rebuild v$codeVersion, smoke-check, package ZIP, and sync shortcuts before ending the turn."
    } elseif (-not [string]::IsNullOrWhiteSpace($staleReleaseZip)) {
        $guardReason = "[SoloLedger Deploy Guard] Release ZIP package in dist/ is missing or stale ($staleReleaseZip). Run: powershell -ExecutionPolicy Bypass -File scripts/package_release.ps1 (or scripts/build_desktop.ps1) before ending the turn."
    } elseif ($staleApkFiles.Count -gt 0) {
        $joinedApk = (($staleApkFiles | Select-Object -First 4) -join ", ")
        $guardReason = "[SoloLedger Deploy Guard] Android sources changed ($joinedApk) without updating dist/SoloLedger-mobile.apk. Build assembleDebug via .\android\gradlew.bat -p android assembleDebug and copy APK to dist/SoloLedger-mobile.apk before ending the turn."
    }

    if (-not [string]::IsNullOrWhiteSpace($guardReason)) {
        $LogsDir = Join-Path $RepoRoot "logs"
        $StateFile = Join-Path $LogsDir "stop_guard_state.json"
        $retryCount = 0
        if (Test-Path $StateFile) {
            try {
                $st = Get-Content -Raw -Encoding UTF8 $StateFile | ConvertFrom-Json
                $retryCount = [int]$st.retryCount
            } catch {}
        }

        if ($retryCount -lt 2) {
            $newState = @{ retryCount = ($retryCount + 1); timestamp = (Get-Date).ToString("o") } | ConvertTo-Json -Compress
            $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
            [System.IO.File]::WriteAllText($StateFile, $newState, $utf8NoBom)

            $resp = [ordered]@{
                decision = "continue"
                reason   = $guardReason
            } | ConvertTo-Json -Compress
            Write-Output $resp
            exit 0
        }
    } else {
        $StateFile = Join-Path $RepoRoot "logs\stop_guard_state.json"
        if (Test-Path $StateFile) {
            Remove-Item -Force $StateFile -ErrorAction SilentlyContinue
        }
    }
} catch {
    # Fallback allow on unexpected script errors
}

Write-Output '{"decision":"allow"}'
