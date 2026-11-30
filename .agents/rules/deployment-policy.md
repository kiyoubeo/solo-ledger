# SoloLedger Deployment Program & Production Ledger Management Policy

이 규칙은 `SoloLedger`의 배포 실행 프로그램(`dist/SoloLedger.exe`, `dist/SoloLedger-mobile.apk`, 백그라운드 서버, 컨테이너 매니페스트)과 실제 법인 운영 원장(`sololedger_prod.db`, `archive/`)을 관리할 때 모든 에이전트가 반드시 준수해야 하는 강제 정책입니다.

## 1. 프로그램 자동 버전업 및 매니페스트 일괄 동기화 (Auto SemVer Policy)

- 런타임 파일(`src/sololedger/`, `scripts/desktop_entry.py`, `sql/`, `docs/USER_MANUAL.html`, `assets/sololedger.ico`, `Dockerfile`, `docker-compose.yml`, `deploy/cloudrun.yaml`, `pyproject.toml`, `android/`)이 변경되면 `HEAD` 대비 버전 번호가 자동 증가됩니다:
  - 기본 동작(`-Bump auto`): `scripts/build_desktop.ps1` 및 `scripts/harness.ps1 commit-push` 실행 시 현재 작업 트리의 버전이 `HEAD`와 동일하면 패치 버전(`X.Y.Z` → `X.Y.(Z+1)`)을 **1회 자동 증가**시킵니다(이미 증가된 경우 중복 증가 방지).
  - 명시적 마이너/메이저 버전업이 필요한 경우 빌드 전에 아래 명령을 실행합니다:
    ```powershell
    powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 bump-version -Bump minor
    ```
  - 버전 증가 시 `src/sololedger/__init__.py`, `pyproject.toml`, `deploy/cloudrun.yaml`(`:vX.Y.Z`)이 동시 갱신되며(`plan_review` 단계에서 불일치 시 검증 실패), `android/` 변경 시 `android/app/build.gradle.kts`의 `versionCode`(+1)와 `versionName`도 함께 갱신됩니다.
  - 문서(`README.md`, `AGENTS.md`)나 테스트(`tests/`)만 변경된 비런타임 커밋에서는 실행파일 재빌드 낭비를 막기 위해 버전을 유지합니다.

## 2. 배포 산출물 최신성 및 버전 일치 유지 (No Stale Binary)

- `dist/` 디렉토리는 `.gitignore`에 포함되어 있으므로 Git 커밋만으로는 사용자 실행 파일에 변경사항이 반영되지 않습니다.
- **Windows 데스크톱 앱 및 배포용 ZIP 패키지 (`dist/SoloLedger.exe`, `dist/SoloLedger-vX.Y.Z-win64.zip`, `dist/SoloLedger-win64-latest.zip`)**:
  - 모든 데스크톱 배포프로그램은 **압축 파일(`.zip`) 형식**을 표준 배포 산출물로 생성합니다(`scripts/package_release.ps1` 자동 호출).
  - 기본 클린 배포 패키지(`dist/SoloLedger-vX.Y.Z-win64.zip` 및 `dist/SoloLedger-win64-latest.zip`)는 OS 임시 폴더 스테이징을 통해 `SoloLedger.exe`, 초기 `.env` 템플릿(`.env.example` 기반, 개인 보안키·원장 제외), `USER_MANUAL.html`, `SoloLedger-mobile.apk`, `README_설치안내.txt`를 묶어 생성하며, 다른 PC로 원장·보안키를 통째로 이전할 때는 `-IncludeMigrationZip` 옵션으로 `dist/SoloLedger-vX.Y.Z-win64-full-migration.zip`(핫 백업 `sololedger_prod.db` + `.env` + `archive/` 포함)을 함께 생성합니다.
  - 번들 입력 파일(`src/sololedger/**/*.py`, `scripts/desktop_entry.py`, `sql/schema.sql`, `sql/bigquery_property_graph.sql`, `docs/USER_MANUAL.html`, `assets/sololedger.ico`) 중 하나라도 수정한 경우, 작업 턴 종료 전 반드시 아래 스크립트를 실행하여 자동 버전업·재빌드·헤드리스 자가진단(`--check-only`) 및 배포 ZIP 패키징 통과를 확인합니다:
    ```powershell
    powershell -ExecutionPolicy Bypass -File scripts/build_desktop.ps1
    ```
  - 루트 `SoloLedger.lnk` 및 기존 바탕화면 `SoloLedger.lnk`가 최신 `dist/SoloLedger.exe`(작업 디렉토리: 저장소 루트)를 가리키도록 유지합니다.
- **Android 모바일 앱 (`dist/SoloLedger-mobile.apk`)**:
  - `android/` 하위 소스·리소스·Gradle 설정을 수정한 경우 `.\android\gradlew.bat -p android assembleDebug` 빌드 후 생성된 APK를 `dist/SoloLedger-mobile.apk`로 복사하여 `/download/apk` 배포 엔드포인트와 동기화합니다.
- **컨테이너 및 Cloud Run 매니페스트 (`Dockerfile`, `docker-compose.yml`, `deploy/cloudrun.yaml`, `scripts/deploy_cloudrun.ps1`)**:
  - **본프로그램은 Cloud Run 클라우드 환경에서 운영**하며, PC 데스크톱 앱(`dist/SoloLedger.exe`)은 로컬 디버깅 및 클라우드 데이터 단방향 가져오기(`Cloud → PC`) 전용으로 동작합니다. 클라우드 서버에서는 PC 데이터를 동기화(덮어쓰기) 받지 않도록 원천 차단(`403 Forbidden`)합니다.
  - 의존성(`pyproject.toml`), 필수 정적 파일, 환경변수, 포트(`8000`), 스케줄러/헬스체크 경로 변경 시 배포 매니페스트 및 Cloud Run 배포 스크립트를 함께 갱신합니다.
  - `.env`에 `SOLOLEDGER_CLOUD_URL`이 연결되어 운영 중인 경우 런타임 버전업 시 `powershell -ExecutionPolicy Bypass -File scripts/deploy_cloudrun.ps1`을 실행해(로컬 DB 시드 덮어쓰기 없이 컨테이너 코드만 배포) PC 디버깅 버전과 Cloud Run 본프로그램 버전(`GET /health`)을 동일하게 유지합니다.

## 3. 실행 중 배포 프로세스 및 백그라운드 서버 동기화

- `SoloLedger.exe`가 실행 중일 때는 임의로 `Stop-Process`만 호출해 창을 닫아 둔 채 방치하지 않고, `scripts/build_desktop.ps1`의 표준 절차(실행 감지 → 안전 종료 → PyInstaller 빌드 → `--check-only` 검증 → 기존 실행 상태였을 경우 자동 재기동)를 사용합니다.
- `SoloLedger.exe`는 기동 시 `127.0.0.1:8000`에서 동작 중인 기존 `sololedger-api` 서버가 있으면 내장 서버 대신 기존 서버에 연결(`reuse_existing`)합니다. 별도 백그라운드 서버(`scripts/server_service.ps1` / `logs/server.pid`)가 실행 중일 때 백엔드 코드를 수정했다면 반드시 백그라운드 서버도 재시작하여 구버전 API 응답을 방지합니다.

## 4. 운영 원장·증빙 보호 및 배포 디렉토리 격리 (Zero Production Pollution)

- 저장소 루트의 `sololedger_prod.db`, `archive/`, `.env`, `company/`는 실제 법인 회계·세무 운영 데이터입니다. 사용자의 명시적 요청과 사전 백업(`uv run python -m sololedger.cli backup-nas` 또는 스냅샷 복사) 없이 운영 데이터를 삭제, 초기화(`reset-test`), 덮어쓰기, 임의 변조하는 행위를 **엄격히 금지**합니다.
- 모든 `pytest` 테스트 및 검증 코드는 임시 격리 환경(`tmp_path` / `tests/conftest.py`)에서만 수행되어야 하며 운영 원장을 오염시켜서는 안 됩니다.
- `dist/` 및 `build/` 폴더 내부에 `.db`, `.db-wal`, `.db-shm`, `.env` 등 런타임 데이터/설정 파일을 생성하거나 방치하지 않습니다(`dist/SoloLedger.exe`가 항상 상위 저장소 루트의 `sololedger_prod.db`와 `.env`를 참조하도록 격리 유지).

## 5. 배포 상태 및 버전 정합성 감사 (`deploy-status`)

- 배포 산출물 최신 여부, 바로가기 유효성, `dist/` 격리 상태, 실행 중인 프로세스 상태는 아래 명령으로 점검합니다:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 deploy-status
  ```
