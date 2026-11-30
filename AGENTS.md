# AGENTS.md — SoloLedger 에이전트 하네스 엔지니어링 규칙

## 1. 프로젝트 정체성 및 네임스페이스 기준

- **프로젝트명**: `SoloLedger` (법인 **'디자인도하다'** 및 개인 **'이스케이프디'** 전용 회계·경비 원장 및 세무증빙 자동화 시스템)
- **Git 원격 저장소**: `https://github.com/kiyoubeo/solo-ledger.git` (`main` 브랜치)
- **설계 기준 문서**: [docs/ARCHITECTURE_SPEC.md](./docs/ARCHITECTURE_SPEC.md) · [docs/FEATURE_VERIFICATION_PLAN.md](./docs/FEATURE_VERIFICATION_PLAN.md)
- **표준 식별자**:
  - Python 패키지: `sololedger` (`src/sololedger/`)
  - 기본 SQLite DB: 법인('디자인도하다') `sololedger_prod.db` (`SOLOLEDGER_DB_PATH`), 개인('이스케이프디') `sololedger_personal.db`
  - 인증 헤더 / 환경변수: `SOLOLEDGER_API_KEY` (또는 `X-API-Key`), 회사 컨텍스트 `X-SoloLedger-Company` (`corporate` / `personal`)
  - 텔레그램 봇: `법인전표봇 (@SoloLedgerBot)`
  - 운영 아키텍처: **본프로그램은 클라우드(`Cloud Run`)에서 단독 운영**, PC 배포본(`dist/SoloLedger-v<버전>-win64.zip`, `dist/SoloLedger-win64-latest.zip`, `dist/SoloLedger.exe`, `SoloLedger.lnk` / 바탕화면 `SoloLedger.lnk`)은 **디버깅 및 클라우드→PC 단방향 동기화 전용**으로 운영(클라우드에서 PC 데이터 수신 차단), 모바일 `dist/SoloLedger-mobile.apk`

---

## 2. 필수 하네스 엔지니어링 수칙 (절대 준수)

이 작업 공간에서 코드를 생성, 수정, 리팩토링하거나 문서를 변경하는 모든 에이전트는 **반드시** 아래 4단계 프로토콜을 준수해야 합니다.

### 수칙 1: 개발 계획서 사전 검토 (`review-plan`), 그래프 점검 (`graph`) 및 6단계 하네스 검증 (`verify`)
- 새로운 Phase 또는 기능 개발을 시작하기 전, 개발 계획서([docs/DEVELOPMENT_PLAN.md](./docs/DEVELOPMENT_PLAN.md))의 목표 산출물·API 엔드포인트·테스트 대상을 검토합니다:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 review-plan
  ```
- 파일 편집 완료 후 반드시 6단계 하네스 검증 파이프라인을 실행하여 정합성을 확인합니다:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 verify
  ```
- 아키텍처·런타임 자동 직결 그래프만 단독 감사할 때는 다음을 실행합니다:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 graph
  ```
- 새로운 기능을 추가하거나 버그를 수정할 때는 반드시 `tests/` 하위에 해당 동작을 검증하는 `pytest` 테스트 케이스를 함께 추가해야 합니다.
- 검증 파이프라인(`plan_review` → `compileall` → `ruff check` → `schema_integrity` → `graph_engineering` → `pytest`)의 모든 6단계가 `PASSED`여야만 다음 단계로 진행할 수 있습니다.

### 수칙 2: 모든 개발 변경사항 로그 기록 (`log`)
- 모든 개발 변경사항은 다음 3곳에 동기화되어 기록되어야 합니다:
  1. `CHANGELOG.md` (변경 이력 마스터 테이블)
  2. `CLAUDE.md` (변경 이력 섹션)
  3. `logs/dev_changes.jsonl` (타임스탬프, 카테고리, 변경 파일 목록, 검증 상태가 포함된 구조화 JSONL 로그)

### 수칙 3: 편집 이후 항상 커밋 및 푸시 (`commit-push`)
- 파일 편집이 발생한 작업 턴을 종료하기 전에는 **항상** 검증, 로그 기록, Git 커밋, 원격 저장소(`origin main`) 푸시를 완료해야 합니다.
- 아래 단일 명령어로 검증 + 로그 기록 + 커밋 + 푸시를 원자적(Atomic)으로 수행할 수 있습니다:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 commit-push -Message "변경 내용 요약" -Category "feat"
  ```
  *(Category 값 예시: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`)*
- 작업 종료 시점에 `git status --porcelain`은 비어 있어야 하며(Working Tree Clean), 로컬 `main` 브랜치와 `origin/main`이 완전히 동기화되어 있어야 합니다.

### 수칙 4: 배포프로그램 자동 버전업·최신화, 프로세스 동기화 및 운영 원장 보호 (`bump-version` / `build_desktop.ps1` / `deploy-status`)
- **프로그램 자동 버전업 및 매니페스트 동기화 (`SemVer Auto-Bump`)**:
  - 런타임 대상 파일(`src/sololedger/`, `scripts/desktop_entry.py`, `sql/`, `docs/USER_MANUAL.html`, `assets/sololedger.ico`, `Dockerfile`, `docker-compose.yml`, `deploy/cloudrun.yaml`, `pyproject.toml`, `android/`)을 수정한 경우, 작업 사이클(`HEAD` 기준)당 버전 번호를 자동 증가시킵니다(`build_desktop.ps1` 및 `harness.ps1 commit-push`가 미증가 상태를 감지해 패치 버전 `X.Y.Z` → `X.Y.(Z+1)` 자동 반영).
  - 버전 변경 시 `src/sololedger/__init__.py`(`__version__`), `pyproject.toml`, `deploy/cloudrun.yaml` 이미지 태그(`:vX.Y.Z`), 데스크톱 창 제목(`SoloLedger vX.Y.Z`) 및 `android/` 수정 시 `android/app/build.gradle.kts`(`versionCode` +1, `versionName`)가 단일 버전으로 일괄 동기화되어야 합니다.
  - 마이너/메이저 기능 업그레이드가 필요한 경우 빌드 전에 아래 명령으로 명시적 버전업을 먼저 수행합니다(문서·테스트 전용 변경 시에는 불필요한 재빌드 방지를 위해 버전을 유지):
    ```powershell
    powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 bump-version -Bump minor
    ```
- **데스크톱 배포본(`dist/SoloLedger.exe`) 및 압축 패키지(`.zip`) 즉시 재빌드 의무**: `dist/`는 `.gitignore` 대상이므로 소스 커밋만으로는 실행 파일이 갱신되지 않습니다. 배포프로그램은 **압축 파일(`.zip`) 형식**(`dist/SoloLedger-vX.Y.Z-win64.zip`, `dist/SoloLedger-win64-latest.zip`)으로 배포하며, 번들 대상 파일(`src/sololedger/`, `scripts/desktop_entry.py`, `sql/`, `docs/USER_MANUAL.html`, `assets/sololedger.ico`)을 수정한 경우 반드시 작업 종료 전 아래 명령으로 자동 버전업·재빌드·헤드리스 스모크 검증(`--check-only` 버전 일치 확인)·ZIP 압축 패키징(`scripts/package_release.ps1`) 및 바로가기(`SoloLedger.lnk` / 바탕화면 `SoloLedger.lnk`) 동기화를 완료해야 합니다(원장·`.env` 포함 PC 이전용 ZIP이 함께 필요하면 `-IncludeMigrationZip` 옵션 추가):
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/build_desktop.ps1
  ```
- **모바일·서버·클라우드 배포 산출물 동기화**:
  - `android/` 하위 코드 수정 시 `.\android\gradlew.bat -p android assembleDebug` 빌드 후 `dist/SoloLedger-mobile.apk`(`GET /download/apk` 배포 경로)를 최신화합니다.
  - `SoloLedger.exe`는 `127.0.0.1:8000`의 기존 서버를 우선 재사용(`reuse_existing`)하므로, 별도 백그라운드 서버(`scripts/server_service.ps1` / `logs/server.pid`)가 기동 중일 때 백엔드를 수정했다면 반드시 백그라운드 서버도 재기동합니다.
  - 의존성(`pyproject.toml`), 환경변수, 포트(`8000`), 정적 리소스 경로 변경 시 `Dockerfile`, `docker-compose.yml`, `deploy/cloudrun.yaml`, `scripts/deploy_cloudrun.ps1` 정합성을 함께 유지하며, `.env`에 `SOLOLEDGER_CLOUD_URL`이 설정된 경우 런타임 변경 시 `scripts/deploy_cloudrun.ps1`로 Cloud Run 서비스 버전도 PC 버전과 일치하도록 최신화합니다.
- **운영 원장(`sololedger_prod.db`)·증빙(`archive/`) 절대 보호 및 `dist/` 격리**:
  - 사용자의 명시적 승인 및 사전 백업(`backup-nas` 또는 스냅샷 복사) 없이 루트 운영 자산(`sololedger_prod.db`, `archive/`, `.env`, `company/`)을 삭제, 초기화(`reset-test`), 덮어쓰기, 임의 변조하는 행위를 엄격히 금지합니다.
  - 모든 `pytest` 테스트는 격리된 임시 경로(`tests/conftest.py`)에서만 실행되어야 하며, `dist/` 및 `build/` 내부에 `.db`, `.db-wal`, `.db-shm`, `.env` 파일을 생성·방치해서는 안 됩니다.
- **배포 상태 점검**: 작업 전후 `powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 deploy-status`로 배포 바이너리 최신성(`FRESH`/`STALE`), `dist/` 격리 상태, 실행 프로세스를 점검합니다(상세 정책: [.agents/rules/deployment-policy.md](./.agents/rules/deployment-policy.md)).

### 수칙 5: 기능 검증 계획·체크리스트 만족 감사, 모든 선택지 전수 테스트 및 비회귀 보장 (`FEATURE_VERIFICATION_PLAN.md`)
- **기능 검증 계획서 및 체크리스트 의무화**: 모든 신규·수정 기능은 반드시 [docs/FEATURE_VERIFICATION_PLAN.md](./docs/FEATURE_VERIFICATION_PLAN.md)에 검증 계획과 체크리스트(`[x]`)를 수립하고, 각 항목을 실제 `tests/test_*.py::test_*` 함수에 1:1 매핑해야 합니다(`plan_verifier.py`가 미체크 항목 및 누락 테스트를 자동 차단).
- **모든 선택지(Option) 전수 테스트**: 드롭다운·파라미터·모드 등 선택지가 여러 개인 기능(예: 법인 `'디자인도하다'` vs 개인 `'이스케이프디'`, 세무팩 `ZIP` vs `CSV` vs `경비제외 CSV` vs `이력 재다운로드`, 동기화 범위 `all`/`corporate`/`personal`, 감사·기간 필터 옵션 등)은 `@pytest.mark.parametrize` 등을 통해 **모든 선택지를 빠짐없이 테스트**하여 오류 없음을 확인해야 합니다.
- **전 기능 진행사항 및 완료 메시지 표시**: 대시보드·UI의 모든 실행 기능은 실행 즉시 진행 상태(스피너·진행률·단계 메시지)와 완료 후 결과 요약 메시지(성공/실패 사유 및 후속 다운로드 액션)를 사용자에게 명확히 표시해야 합니다.
- **클라우드 본프로그램 보호 및 단방향 동기화 강제**: 클라우드(`SOLOLEDGER_CLOUD_MODE=true`)는 본프로그램이므로 PC 데이터를 동기화(덮어쓰기) 받지 않도록 차단(`403 Forbidden`)하며, PC 디버깅 버전에서만 클라우드 데이터를 가져오는(`Cloud → PC`) 단방향 동기화만 허용합니다(`deploy_cloudrun.ps1` 실행 시에도 로컬 DB로 클라우드 원장을 덮어쓰지 않음).
- **신규 기능 추가 시 기존 기능 회귀 방지 대안책 적용**: 기본 컨텍스트 하위 호환(`corporate` 기본값), 코어 5대 테이블 무변형 가산 확장, 기존 UI DOM 계약 보존, 그리고 Phase 1~11 전체 회귀 테스트 전수 통과를 확인한 뒤에만 배포·푸시합니다.
