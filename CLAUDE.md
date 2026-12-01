# CLAUDE.md — SoloLedger 작업 컨텍스트 및 하네스 규칙

## 개요

1인 법인 전용 회계·경비 원장 및 실시간 법인카드 세무증빙 자동화 시스템(`SoloLedger`) 개발 저장소.
- 설계 원본: https://share.gemini.google/M28P4cajbzfH (`docs/ARCHITECTURE_SPEC.md`)
- GitHub 저장소: https://github.com/kiyoubeo/solo-ledger.git (`main` 브랜치)

## 작업 및 하네스 엔지니어링 규칙

1. **하네스 검증 필수**: 모든 코드/문서 수정 후 `powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 verify`를 통해 구문 검사(`compileall`), 정적 분석(`ruff`), DB 스키마 무결성, 자동화 테스트(`pytest`) 통과 여부를 확인한다.
2. **모든 개발 변경사항 로그 기록**: 변경사항 발생 시 반드시 아래 `[변경 이력]`과 `CHANGELOG.md`, `logs/dev_changes.jsonl`에 기록을 남긴다.
3. **항상 편집 이후 커밋·푸시**: 편집 및 검증이 끝나면 `powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 commit-push -Message "변경 내용" -Category "feat"`를 실행하여 변경 로그 기록 + 커밋 + `origin/main` 푸시를 완료한다.
4. **배포프로그램 자동 버전업·ZIP 압축 패키징·최신화 및 운영 원장 보호**: 런타임 소스(`src/sololedger/`, `scripts/desktop_entry.py`, `sql/`, `docs/USER_MANUAL.html`, `assets/sololedger.ico`, `Dockerfile`, `deploy/cloudrun.yaml`, `android/`) 수정 시 `scripts/build_desktop.ps1` 및 `scripts/harness.ps1 commit-push`(`bump-version`)를 통해 패치 버전(`X.Y.Z`)이 자동 증가·동기화(`__init__.py`, `pyproject.toml`, `deploy/cloudrun.yaml`, Android Gradle)되며, 반드시 PC 디버깅용 `dist/SoloLedger.exe` 재빌드·자가진단(`--check-only` 버전 일치 검증)·배포용 압축파일(`dist/SoloLedger-vX.Y.Z-win64.zip`, `dist/SoloLedger-win64-latest.zip`, `scripts/package_release.ps1`) 생성 및 `android/` 수정 시 `dist/SoloLedger-mobile.apk` 동기화를 수행한다. 루트 운영 데이터(`sololedger_prod.db`, `sololedger_personal.db`, `archive/`, `archive_personal/`, `.env`, `company/`) 오염·초기화 및 `dist/` 내 `.db`/`.env` 방치를 엄격히 금지한다(`scripts/harness.ps1 deploy-status`로 점검).
5. **기능 검증 체크리스트 만족 감사·선택지 전수 테스트·비회귀 및 클라우드 단방향 보호 규칙**: 모든 기능 구현 시 `docs/FEATURE_VERIFICATION_PLAN.md` 체크리스트를 갱신·만족시켜야 하며(`plan_verifier.py` 자동 검증), 선택지가 존재하는 모든 기능(법인 `'디자인도하다'` / 개인 `'이스케이프디'`, ZIP/CSV/이력 개별 다운로드, 클라우드→PC 동기화 범위, 조회·감사 옵션 등)은 전 선택지를 테스트하고, 모든 UI 기능은 진행사항과 완료 메시지를 표시하며, 본프로그램인 클라우드는 PC 데이터 동기화 수신을 원천 차단(`403`)하고 기존 Phase 1~10 기능 회귀가 발생하지 않도록 보장한다.

## 변경 이력 (Change Log)

| 날짜 | 파일 | 변경 내용 |
|------|------|-----------|
| 2026-10-27 | .agents/, .env.example, .githooks/, .gitignore (+13 files) | [feat] SoloLedger 초기 아키텍처, 코어 모듈(SMS 파서·세무 규칙·3단계 대사·FastAPI) 및 하네스 엔지니어링(자동 검증·변경 로깅·커밋/푸시 가드) 구축 |
| 2026-10-27 | README.md, logs/last_verification.json, logs/verification_history.jsonl, docs/DEVELOPMENT_PLAN.md | [docs] SoloLedger 5단계(Phase 1~5) 마스터 개발 계획서(docs/DEVELOPMENT_PLAN.md) 작성 및 README 목차 갱신 |
| 2026-10-27 | .env.example, docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl (+8 files) | [feat] Phase 2(v0.2.0) 국세청 사업자 상태조회 API 연동, 사업자번호 체크섬 검증 및 30일 TTL 캐시 엔진 구현 |
| 2026-10-29 | .env.example, .gitignore, docs/DEVELOPMENT_PLAN.md, logs/last_verification.json (+11 files) | [feat] Phase 3(v0.3.0) 텔레그램 법인전표봇 양방향 연동, 멀티모달 Vision OCR 및 SHA-256 정규화 아카이빙 구현 |
| 2026-10-29 | .agents/skills/sololedger-harness/SKILL.md, AGENTS.md, README.md, logs/last_verification.json (+4 files) | [feat] 하네스 엔지니어링에 개발 계획서 추적성 및 정합성 검토(review-plan / plan_verifier) 단계 추가 |
| 2026-10-29 | docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/__init__.py (+8 files) | [feat] Phase 4(v0.4.0) 홈택스 CSV 배치 대사 파서, 업무용승용차 1500만원 한도 트래커 및 세무대리인 제출 패키지(CSV+ZIP) 생성기 구현 |
| 2026-10-29 | docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/__init__.py (+7 files) | [feat] Phase 5(v1.0.0) 경량 웹 대시보드, 운영 CLI, Docker Compose 배포 구성 및 전 주기 E2E 통합 테스트 완성 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/ocr_engine.py, src/sololedger/plan_verifier.py (+4 files) | [test] 한국형 영수증 8대 변칙 케이스 골든 데이터셋(receipt_dataset.json) 구축 및 복합과세·번호노이즈·품목분류 엔진 고도화 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl | [chore] 전 주기 통합 검증(하네스 5단계, 실서버 HTTP/대시보드, CLI 및 세무패키지 CSV+ZIP) 실행 완료 기록 |
| 2026-10-29 | docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py (+7 files) | [feat] ipDISK NAS(Z:\HDD1\Data\SoloLedger) 원장 온라인 백업 및 증빙 아카이브 자동 동기화(nas_sync.py) 구현 |
| 2026-10-29 | .gitignore, logs/last_verification.json, logs/verification_history.jsonl, tests/test_nas_sync.py (+2 files) | [feat] 중고 노트북·미니PC 24시간 무인 서버 자동 시작 및 일일 NAS 백업 프로비저닝 스크립트(server_service.ps1) 및 가이드 추가 |
| 2026-10-29 | .env.example, .gitignore, logs/last_verification.json, logs/verification_history.jsonl (+5 files) | [feat] 테스트 전용 샌드박스 환경(.env test 모드, sololeger_test.db, SoloLedger_Test NAS 분리) 및 샘플 시드·초기화 기능 추가 |
| 2026-10-29 | README.md, logs/last_verification.json, logs/verification_history.jsonl, tests/test_nas_sync.py (+1 files) | [docs] SoloLedger(v1.0.0) 사용자 사용 매뉴얼 가이드(docs/USER_MANUAL.md) 작성 및 테스트 검증 반영 |
| 2026-10-29 | README.md, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py (+3 files) | [docs] HTML 사용자 매뉴얼(docs/USER_MANUAL.html) 및 웹 대시보드 매뉴얼 뷰어(/manual) 추가 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, sql/schema.sql, src/sololedger/api.py (+5 files) | [feat] 갤럭시 S26+ 실기기 USB ADB 카드 문자 추출기(phone_adb.py) 및 7개 카드사 실제 문자 파싱 고도화 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/archiver.py (+5 files) | [feat] 카드별 전표·영수증 분류 현황 대시보드, 카드별 필터링 및 by_card/ 보관 폴더 자동 분류 구현 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, src/sololedger/phone_adb.py (+2 files) | [feat] 갤럭시 RCS(채팅+ content://im/chat) 오픈리치카드 메시지 통합 추출 및 2026년 전 기간 연속 조회 지원 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/phone_adb.py | [fix] 월별 카드대금 출금완료 안내 필터링 정교화 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+1 files) | [feat] 대시보드 조회 기간을 시작일~종료일(start_date~end_date) 날짜 범위 선택 방식으로 변경 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, sql/schema.sql, src/sololedger/api.py (+5 files) | [feat] Firefly III 확장 규칙·자동학습, Ledgerline 스마트 소명큐, Bigcapital 계정별 집계표 및 웹 파일 업로드 기능 적용 |
| 2026-10-29 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+1 files) | [feat] 거래일시 클릭 시 전자 신용카드 매출전표 및 실물 영수증 팝업 모달 표시 기능 추가 |
| 2026-10-30 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 자체 스크래핑 수집 엔진(7대 카드사·홈택스·쇼핑몰) 및 카드별 전자 매출전표 영수증 일괄 생성기 구현 |
| 2026-10-30 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, tests/test_sms_parser.py | [fix] 영수증 팝업 모달 인쇄 시 배경 대시보드 숨김 및 1페이지 단독 출력(@media print) 수정 |
| 2026-10-30 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/archiver.py (+3 files) | [feat] 영수증 PDF 인쇄 시 전표별 고유 식별 파일명(매출전표_일시_카드_가맹점_계정_금액_TX번호) 자동 지정 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, src/sololedger/importers.py (+5 files) | [feat] 우리카드 실명세서 CSV(국내 이용내역 배너·줄바꿈 헤더·MM.DD 일시·취소금액) 파싱 및 10월 15건 원장 대사 반영 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/importers.py, src/sololedger/reconciler.py (+3 files) | [feat] 현대카드 이용대금명세서 HTML(.xls) 파싱(한글날짜·비정형 닫힘태그·소계제외·네이버현대카드 매핑) 및 10월 11건 반영 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, src/sololedger/importers.py (+4 files) | [feat] KB국민카드 바이너리 XLS(BIFF8) 및 이용내역 120건(쿠팡와우·하이패스·마이위시) 파서 보강 및 원장 대사 반영 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/importers.py, src/sololedger/scraper_service.py (+3 files) | [feat] 롯데카드 다중 테이블 HTML(.xls) 및 부분취소 파싱 지원, 117건 이용내역 원장 대사 반영 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, tests/test_sms_parser.py | [feat] 대시보드 카드별 지출 및 영수증 분류 현황을 카드 이름순(오름차순)으로 정렬 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 쿠팡 주문목록 원클릭 브라우저 수집 스크립트 및 화면복사(DOM/SSR) 자동매칭 구현 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 대시보드 전용 브라우저 세션(CDP) 기반 쿠팡 주문내역 원클릭 자동 크롤러(방법 B) 구현 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, tests/test_sms_parser.py | [feat] 대시보드 조회 기간에 달별 기간 조회(월 선택 드롭다운, 이전/다음달 이동, 월별 바로가기 버튼) 추가 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py | [fix] 대시보드 상단 조회 기간 및 달별 조회 필터 바 줄넘김·가독성 레이아웃 정리 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 소명 필요 전표 및 원장에 전자 거래명세서 발급·첨부·PDF 인쇄 기능 추가 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 쿠팡 자동 크롤링 및 스크롤 수집 내역 기반 다품목 전자 거래명세서 자동 작성 구현 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, src/sololedger/scraper_service.py (+1 files) | [feat] 거래명세서 합계 영역에 VAT 제외 가격, VAT 가격, 합계 가격 명시적 표시 |
| 2026-11-02 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+3 files) | [feat] 실시간 이메일 주문·결제내역 IMAP 자동 감지 및 웹훅 연동, 전자 거래명세서 자동 작성 구현 |
| 2026-11-03 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 다중 이메일 계정(네이버, Gmail, 회사메일 등 무제한) 등록·관리 및 통합 실시간 스캔 지원 |
| 2026-11-03 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, tests/test_sms_parser.py | [fix] 대시보드 다중 이메일 연동 모달 스크립트 따옴표 이스케이프 구문 오류 수정 |
| 2026-11-03 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/email_watcher.py, tests/test_sms_parser.py | [fix] Gmail 16자리 앱 비밀번호 공백 자동 제거 및 IMAP 인증 오류 한국어 안내 보강 |
| 2026-11-03 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+3 files) | [fix] 이메일 주문 파서 중복 품목 제거 및 연동 결과 확인 UI 추가 |
| 2026-11-03 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+5 files) | [feat] 신규 이메일 주문 실시간 전표 자동생성 및 수동 스캔 최신구간 재탐색 적용 |
| 2026-11-03 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+3 files) | [feat] 쿠팡 직매입·직영몰 사업자번호 자동추출 및 오픈마켓 입점판매자 분리 적용 |
| 2026-11-03 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/scraper_service.py | [fix] 거래명세서 갱신 시 기존 다품목 상세내역 보존 보강 |
| 2026-11-04 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, src/sololedger/scraper_service.py (+1 files) | [refactor] 매출전표·거래명세서에서 적격증빙 및 공급받는자 보관용 문구 제거 |
| 2026-11-04 | .gitignore, logs/last_verification.json, logs/verification_history.jsonl | [chore] 로컬 참고 매뉴얼 폴더(references/) .gitignore 추가 |
| 2026-11-05 | .gitignore, docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl (+11 files) | [feat] 순수 Android 전용 앱(v1.1.0) 구축 및 원격 세무증빙 ZIP 다운로드·모바일 인증·우리카드 푸시 API 추가 |
| 2026-11-08 | .gitignore, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/importers.py (+3 files) | [feat] 법인카드 전용 필터링 정책(corp_card_policy) 및 개인카드 분리 백업·차단 기능 추가 |
| 2026-11-08 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 개인카드 데이터 백업·초기화 및 법인카드 전용 테스트 모드(개인카드·미매칭 메일 차단 및 법인카드 등록 관리) 전환 |
| 2026-11-09 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/exporters.py, src/sololedger/importers.py (+6 files) | [feat] 2026년 1분기 홈택스 사업용신용카드(333건) 정밀 파싱·업태업종 세무분류 고도화 및 원장·매출전표·세무패키지 반영 |
| 2026-11-10 | .gitignore, logs/last_verification.json, logs/verification_history.jsonl | [chore] 로컬 법인 세무신고서 및 사업자등록증 보관 폴더(company/) .gitignore 추가 |
| 2026-11-10 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, src/sololedger/merchant_service.py (+4 files) | [feat] 주식회사 디자인도하다(인테리어·내장목공사 및 디자인업) 맞춤 공사원가 계정코드(501·511) 및 자동 소명 적요 규칙 적용 |
| 2026-11-10 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+1 files) | [feat] 대시보드 계정과목 요약표 클릭 시 분류된 전표 목록 펼침 및 필터 기능 추가 |
| 2026-11-11 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+3 files) | [feat] 이메일 내역 법인카드 토스페이먼츠 구매내역 페이지 연속 스크롤링·매출전표 카드번호 검증 및 거래명세서 자동반영 구현 |
| 2026-11-11 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py, src/sololedger/dashboard.py (+2 files) | [feat] 이메일 1년치(365일) 무제한 페이지 스크롤 및 토스페이먼츠 매출전표 정밀정리 통합 |
| 2026-11-12 | .gitignore, README.md, docs/DEVELOPMENT_PLAN.md, logs/last_verification.json (+15 files) | [feat] 독립 창 Windows 데스크톱 앱(v1.2.0 SoloLedger.exe, pywebview + 내장 FastAPI) 및 원클릭 빌드 스크립트 구축 |
| 2026-11-12 | android/app/src/main/kotlin/kr/sololedger/mobile/data/SoloLedgerApiClient.kt, android/app/src/main/kotlin/kr/sololedger/mobile/data/SoloLedgerModels.kt, android/app/src/main/kotlin/kr/sololedger/mobile/ui/SoloLedgerApp.kt, android/app/src/main/kotlin/kr/sololedger/mobile/ui/SoloLedgerViewModel.kt (+8 files) | [feat] 조회 기간에 분기별 조회(이번/지난 분기, 분기 선택 드롭다운, 이전/다음 분기 이동, 분기별 바로가기 및 API·CLI·모바일 연동) 추가 |
| 2026-11-12 | docs/USER_MANUAL.html, docs/USER_MANUAL.md, logs/last_verification.json, logs/verification_history.jsonl (+3 files) | [feat] 데스크톱 앱(WebView2) 및 대시보드·매뉴얼에 Ctrl+F 빠른 검색 및 전표 실시간 필터 기능 추가 |
| 2026-11-12 | docs/USER_MANUAL.html, docs/USER_MANUAL.md, logs/last_verification.json, logs/verification_history.jsonl (+2 files) | [feat] 대시보드 및 데스크톱 원장 스크롤 시 상단 항목 헤더 고정 및 엑셀식 기준행 고정 기능 구현 |
| 2026-11-12 | logs/last_verification.json, logs/verification_history.jsonl, sql/schema.sql, src/sololedger/dashboard.py (+7 files) | [fix] 거래품목 불확실 가맹점(마트·백화점·PG 등) 미분류 전환 및 주유소 등 특정 사업장 자동분류 정교화 |
| 2026-11-21 | README.md, docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl (+3 files) | [docs] 그래프 엔지니어링 및 Google Cloud 하이브리드 전환 설계서(CLOUD_AND_GRAPH_PLAN.md) 작성 및 Phase 8~10 로드맵 반영 |
| 2026-11-21 | docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl, pyproject.toml (+11 files) | [feat] Phase 8(v1.3.0) 코어 경량 상태 그래프 엔진(workflow_graph) 및 세무 마감 사전 감사 병렬 그래프(audit_graph) 구현 |
| 2026-11-21 | .env.example, docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl (+15 files) | [feat] Phase 9(v1.4.0) Google Cloud 서버리스 하이브리드 전환(스토리지 추상화·SQLite 스냅샷 복제·스케줄러 잡·Cloud Run 배포구성) 구현 |
| 2026-11-21 | deploy/cloudrun.yaml, logs/last_verification.json, logs/verification_history.jsonl, scripts/pull_from_gcs_to_nas.ps1 | [fix] Cloud Run 포트(8000) 정합성 및 NAS Pull 스크립트 버킷 접두어 파싱 보완 |
| 2026-11-21 | .env.example, docs/DEVELOPMENT_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl (+11 files) | [feat] Phase 10(v1.5.0) BigQuery Property Graph 다년도 세무·공사원가 지식 그래프 적재기 및 GQL 분석 구현 |
| 2026-11-21 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/dashboard.py, tests/test_desktop_app.py | [feat] 데스크톱·웹 대시보드에 v1.5 세무감사·상태그래프·BigQuery 지식그래프 통합 모달 추가 |
| 2026-11-21 | .agents/rules/harness-policy.md, .agents/skills/sololedger-harness/SKILL.md, AGENTS.md, README.md (+17 files) | [feat] 런타임 그래프 자동 직결, 6단계 하네스 그래프 엔지니어링 구축 및 BigQuery ADC 프로비저닝 완성 |
| 2026-11-21 | logs/last_verification.json, logs/verification_history.jsonl, scripts/setup_gcp_bigquery.ps1, src/sololedger/bq_graph_exporter.py (+1 files) | [fix] 신규 PC 환경 GCP CLI·ADC 통합 인증 및 BigQuery 프로비저닝 스크립트 안정화 |
| 2026-11-21 | logs/last_verification.json, logs/verification_history.jsonl, scripts/setup_gcp_bigquery.ps1, src/sololedger/bq_graph_exporter.py (+1 files) | [fix] GCP 조직 정책(allowedPolicyMemberDomains) 호환 BigQuery 데이터셋 ACL 및 PowerShell 호출 보완 |
| 2026-11-21 | logs/last_verification.json, logs/verification_history.jsonl, sql/bigquery_property_graph.sql, src/sololedger/bq_graph_exporter.py (+1 files) | [fix] BigQuery GQL 서브쿼리 변수 바인딩 수정, 중복 적재 방지 및 조직 정책 쿼리 폴백 구현 |
| 2026-11-22 | logs/architecture_graph.json, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/email_watcher.py (+5 files) | [fix] 이메일 주문 파서 고도화(네이버 스마트메일함·포인트복합결제·쿠팡6열·KSNET·날짜정규화) 및 개인카드 오탐 방지 |
| 2026-11-23 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/config.py, src/sololedger/desktop_app.py (+2 files) | [fix] 데스크톱 앱 루프백 HTTP_PROXY 우회 및 Windows 포트 충돌·경합 폴백 수정 |
| 2026-11-23 | logs/architecture_graph.json, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py (+4 files) | [fix] 쿠팡 페이지·주문상세 크롤링, 쿠팡 이메일 스크롤링 및 할인·배송비·와우멤버십 정밀 자동매칭 고도화 |
| 2026-11-23 | docs/USER_MANUAL.html, docs/USER_MANUAL.md, logs/architecture_graph.json, logs/last_verification.json (+3 files) | [fix] Ctrl+F 찾기 실행 시 페이지 최상단(1/N) 대신 현재 스크롤된 화면(뷰포트) 위치부터 검색하도록 수정 |
| 2026-11-28 | logs/architecture_graph.json, logs/last_verification.json, logs/verification_history.jsonl, sql/schema.sql (+13 files) | [feat] 경비제외(900) 계정·분리출력, PG 덮어쓰기 방지·일괄편집 UI, 분류오탐·면세정합성 보정 및 가사경비 세무감사 추가 |
| 2026-11-28 | logs/architecture_graph.json, logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/api.py (+4 files) | [feat] 이메일 주문·법인카드 내역 기능 통합 및 네이버페이·카드결제 메일 본문 법인카드 판별 스크롤링 고도화 |
| 2026-11-28 | docs/USER_MANUAL.html, docs/USER_MANUAL.md, logs/last_verification.json, logs/verification_history.jsonl (+2 files) | [refactor] 대시보드 불필요 테스트·중복 기능 제거 및 조회 필터 2줄 압축 정리 |
| 2026-11-29 | .env.example, docs/USER_MANUAL.html, docs/USER_MANUAL.md, logs/architecture_graph.json (+6 files) | [feat] 배포(production) 모드 기본 전환, CLI 원장 초기화 보호 가드 추가 및 매뉴얼 갱신 |
| 2026-11-29 | logs/last_verification.json, logs/verification_history.jsonl, src/sololedger/config.py, tests/test_desktop_app.py | [fix] 데스크톱 빌드 폴더(dist) 실행 시에도 루트 운영 원장(sololedger_prod.db)으로 고정되도록 경로 해석 보강 |
| 2026-11-29 | logs/last_verification.json, logs/verification_history.jsonl, tests/conftest.py | [fix] pytest 실행 시 모든 테스트가 임시 격리 DB·아카이브를 사용하도록 autouse 픽스처 적용하여 운영 원장 오염 방지 |
| 2026-11-29 | .agents/rules/harness-policy.md, .agents/scripts/stop_guard.ps1, .agents/skills/sololedger-harness/SKILL.md, AGENTS.md (+17 files) | [feat] Cloud Run GCS 자동 영속성·콜드스타트 증빙 복원 보강, 원클릭 배포 스크립트(deploy_cloudrun.ps1) 및 배포 산출물 최신화 정책 반영 |
| 2026-11-29 | .agents/rules/deployment-policy.md, AGENTS.md, GEMINI.md, logs/last_verification.json (+2 files) | [feat] 배포프로그램 관리 에이전트 규칙(AGENTS.md 수칙 4, deployment-policy, deploy-status, stop_guard) 구축 및 GEMINI.md 단일 원본 연동 |
| 2026-11-29 | logs/last_verification.json, logs/verification_history.jsonl, scripts/deploy_cloudrun.ps1 | [fix] Cloud Build 기본 컴퓨트 서비스 계정 빌더·로그·스토리지 IAM 권한 자동 부여 보강 |
| 2026-11-29 | Dockerfile, deploy/cloudrun.yaml, logs/last_verification.json, logs/verification_history.jsonl (+3 files) | [fix] 컨테이너 site-packages 설치 환경의 정적 리소스(sql/docs) 경로 해석 보강 및 SOLOLEDGER_HOME 지정 |
| 2026-11-29 | .agents/scripts/stop_guard.ps1, logs/last_verification.json, logs/verification_history.jsonl, scripts/build_desktop.ps1 (+3 files) | [chore] Cloud Run 조직 정책(Domain Restricted Sharing) 환경의 OIDC Invoker 인증 및 스케줄러 토큰 연동 보강 |
| 2026-11-29 | .agents/rules/deployment-policy.md, .agents/rules/harness-policy.md, .agents/skills/sololedger-harness/SKILL.md, AGENTS.md (+12 files) | [feat] 배포프로그램 자동 버전업(SemVer Auto-Bump) 에이전트 규칙·검증기·무중단 스테이징 빌드 연동 및 v1.5.1 반영 |
| 2026-11-29 | deploy/cloudrun.yaml, logs/last_verification.json, logs/verification_history.jsonl, pyproject.toml (+4 files) | [feat] 카드 전표·명세서 다중 파일 일괄 업로드 및 로딩 차단·완료 알림 팝업 추가 |
| 2026-11-29 | .agents/rules/deployment-policy.md, .agents/rules/harness-policy.md, .agents/scripts/stop_guard.ps1, .agents/skills/sololedger-harness/SKILL.md (+22 files) | [fix] 대중교통·택시·교통카드 여비교통비(812) 자동 분류 보강 및 카드사 후불정산 중복 병합 |
| 2026-11-29 | logs/last_verification.json, logs/verification_history.jsonl | [feat] 배포프로그램 자동 ZIP 압축 패키징(package_release.ps1, 클린/풀마이그레이션 2종)·PID 격리 빌드 가드 및 여비교통비(812) 세무분류 반영 |
| 2026-11-29 | .agents/rules/deployment-policy.md, AGENTS.md, android/app/build.gradle.kts, deploy/cloudrun.yaml (+16 files) | [feat] PC·클라우드 실시간 버전·원장 양방향 동기화(v1.5.4) 구현 및 Cloud Run·모바일 배포 일괄 최신화 |
| 2026-11-29 | deploy/cloudrun.yaml, logs/last_verification.json, logs/verification_history.jsonl, pyproject.toml (+6 files) | [feat] 다이소 결제 내역 자재 구입(501 원재료비) 자동 분류 전환 및 기존 전표 일괄 반영 |
| 2026-11-29 | android/app/build.gradle.kts, android/app/src/main/kotlin/kr/sololedger/mobile/data/SoloLedgerModels.kt, android/app/src/test/kotlin/kr/sololedger/mobile/SoloLedgerMobileUnitTest.kt, deploy/cloudrun.yaml (+8 files) | [fix] 수동 저장 시 표준 적요 자동 채움·스마트 자동분류 보존 보강 및 지점명·공단명 오판·모바일 계정 동기화 |
| 2026-11-29 | deploy/cloudrun.yaml, logs/architecture_graph.json, logs/last_verification.json, logs/verification_history.jsonl (+7 files) | [fix] 홈택스·카드전표·이메일 중복 전표 양방향 병합 및 운영 원장 475건 일괄 정리 |
| 2026-11-30 | .agents/rules/deployment-policy.md, .agents/rules/harness-policy.md, .agents/skills/sololedger-harness/SKILL.md, AGENTS.md (+30 files) | [feat] Phase 11(v1.6.0): 세무팩 개별·이력 다운로드, 클라우드 본프로그램·PC 디버깅 단방향 동기화, 법인(디자인도하다)·개인(이스케이프디) 분리 페이지 및 전수 검증 룰 구현 |
| 2026-11-30 | deploy/cloudrun.yaml, docs/FEATURE_VERIFICATION_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl (+7 files) | [fix] v1.6.1: 세무팩 ZIP·CSV 개별 및 이력 다운로드 시 전역 클릭 잠금 차단 수정 및 네이티브 첨부 다운로드 전환 |
| 2026-11-30 | deploy/cloudrun.yaml, docs/FEATURE_VERIFICATION_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl (+5 files) | [feat] v1.6.2: 다빈도 방문 식음료 상호·메뉴 기본 분류 규칙 및 입점·지점명 가드 보강 |
| 2026-11-30 | android/app/build.gradle.kts, android/app/src/main/kotlin/kr/sololedger/mobile/data/AppPreferences.kt, android/app/src/main/kotlin/kr/sololedger/mobile/data/SoloLedgerApiClient.kt, android/app/src/main/kotlin/kr/sololedger/mobile/data/SoloLedgerModels.kt (+25 files) | [feat] 모바일 전용 앱(iOS 홈화면 PWA·Android APK v1.7.0) 카메라 영수증 촬영, 법인·개인 전환 및 0원 더미 방지 고도화 |
| 2026-11-30 | .env.example, deploy/cloudrun.yaml, docs/DEVELOPMENT_PLAN.md, docs/FEATURE_VERIFICATION_PLAN.md (+24 files) | [feat] Phase 12(v1.8.0): 상호명 기반 세무회계 분류 에이전트 3단계 고도화(업태·종목 보존, Search Grounding 추론·900 가드, 배치 분류·승인 큐) |
| 2026-11-30 | docs/FEATURE_VERIFICATION_PLAN.md, logs/last_verification.json, logs/verification_history.jsonl | [docs] 음수('- 금액') 취소·환불 카드 내역 5단계 자동 매칭·상계 처리 명세 및 변경 이력 동기화 |
| 2026-11-30 | android/app/build.gradle.kts, android/app/src/main/AndroidManifest.xml, android/app/src/main/kotlin/kr/sololedger/mobile/ui/SoloLedgerApp.kt, deploy/cloudrun.yaml (+9 files) | [fix] Android Play 프로텍트 금융사기 방지 차단 해제(민감 알림 권한 제거) 및 모바일 상단바·Chrome 앱 설치 개선(v1.8.1) |
| 2026-12-01 | deploy/cloudrun.yaml, docs/FEATURE_VERIFICATION_PLAN.md, logs/architecture_graph.json, logs/last_verification.json (+16 files) | [feat] 약국·병원·의원 거래 경비제외(900) 자동분류 및 입점매장·주차장 오분류 방지 가드 구현 |
