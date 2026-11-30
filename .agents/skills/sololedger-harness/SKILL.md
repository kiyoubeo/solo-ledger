---
name: sololedger-harness
description: >-
  Runbook for SoloLedger Harness Engineering. Use this skill whenever developing,
  modifying, testing, logging, or committing code in the SoloLedger repository to
  verify build/test health, record structured change logs, and commit/push changes.
---

# SoloLedger Harness Engineering Skill

Use `scripts/harness.ps1` to verify changes, record development logs, and commit/push to GitHub (`https://github.com/kiyoubeo/solo-ledger.git`).

## Standard Development Loop

0. **Review Development Plan (`review-plan`)**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 review-plan
   ```
   - Audits `docs/DEVELOPMENT_PLAN.md` and `docs/ARCHITECTURE_SPEC.md` against the codebase (`src/sololedger/`, `tests/`, registered FastAPI routes, and `sololedger.__version__`).

1. **Implement & Add Tests**:
   - Implement domain logic under `src/sololedger/` and SQL changes in `sql/schema.sql`.
   - Add or update unit/integration tests in `tests/`.
   - Update `docs/DEVELOPMENT_PLAN.md` when completing a Phase.

2. **Run 6-Stage Harness Verification**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 verify
   ```
   - Checks:
     1. `plan_review` (Plan-to-Code traceability + `docs/FEATURE_VERIFICATION_PLAN.md` checklist completion, AST test function verification, `@pytest.mark.parametrize` option-matrix check, and non-regression suite check)
     2. `compileall` (Python syntax & bytecode check)
     3. `ruff check src tests` (Static lint analysis)
     4. `schema_integrity` (SQLite DDL & seed rules verification)
     5. `graph_engineering` (Code AST dependency cycles, test reachability, runtime auto-wiring, SQLite FK graph, StateGraph topology & BigQuery Property Graph verification -> saves `logs/architecture_graph.json`)
     6. `pytest` (Unit & FastAPI integration test suite)
   - Inspect `logs/last_verification.json` or `logs/architecture_graph.json` if any check fails.
   - Run `powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 graph` to audit the engineering graph standalone.

3. **Auto-Bump Version, Rebuild & Sync Deployed Programs When Runtime Inputs Change**:
   - `dist/` is gitignored, so source commits alone do **not** update user-facing executables.
   - Whenever runtime files (`src/sololedger/`, `scripts/desktop_entry.py`, `sql/`, `docs/USER_MANUAL.html`, `assets/sololedger.ico`, `Dockerfile`, `deploy/cloudrun.yaml`, `android/`) change, `scripts/build_desktop.ps1` and `scripts/harness.ps1 commit-push` automatically bump the patch version (`X.Y.Z` → `X.Y.(Z+1)`) once per commit cycle across `src/sololedger/__init__.py`, `pyproject.toml`, and `deploy/cloudrun.yaml` (use `powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 bump-version -Bump minor` before building for minor/major bumps).
   - Rebuild `dist/SoloLedger.exe`, verify the compiled version via `--check-only` (`build/desktop_smoke_check.json`), package the distributable `.zip` archive (`dist/SoloLedger-vX.Y.Z-win64.zip` & `dist/SoloLedger-win64-latest.zip` via `scripts/package_release.ps1`), and refresh shortcuts:
     ```powershell
     powershell -ExecutionPolicy Bypass -File scripts/build_desktop.ps1
     ```
   - Whenever `android/` files change, run `.\android\gradlew.bat -p android assembleDebug` and copy the resulting APK to `dist/SoloLedger-mobile.apk`.
   - Never delete, reset (`reset-test`), or pollute root production assets (`sololedger_prod.db`, `archive/`, `.env`, `company/`), and never place `.db`/`.env` files inside `dist/` or `build/`.
   - Audit deployment freshness & isolation anytime with:
     ```powershell
     powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 deploy-status
     ```

4. **Log, Commit, and Push (Atomic Execution)**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 commit-push -Message "구현 및 변경 내용 요약" -Category "feat"
   ```
   - Automatically runs `verify`, appends entries to `CHANGELOG.md`, `CLAUDE.md`, and `logs/dev_changes.jsonl`, creates the Git commit, and pushes to `origin main`.

5. **Check Harness Status**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 status
   ```
