# SoloLedger 마스터 개발 계획서 (Development Plan)

> **문서 버전**: `v1.1` (최초 작성: 2026-10-27 · 확장 갱신: 2026-11-21)
> **대상 시스템**: `SoloLedger` (`solo-ledger`) — 1인 법인 전용 회계·경비 원장 및 실시간 법인카드 세무증빙 자동화 시스템
> **설계 기준 문서**: [docs/ARCHITECTURE_SPEC.md](./ARCHITECTURE_SPEC.md) · [docs/CLOUD_AND_GRAPH_PLAN.md](./CLOUD_AND_GRAPH_PLAN.md)
> **원격 저장소**: `https://github.com/kiyoubeo/solo-ledger.git` (`main`)

---

## 1. 개발 목표 및 핵심 원칙

1. **100% 자체 구축 및 무비용 운영 (Zero-Cost Full In-house)**
   - 유료 스크래핑 중계 API(쿠콘, 하이픈 등)나 상용 경비 SaaS 구독료 없이, **모바일 SMS Webhook + 텔레그램 봇(`@SoloLedgerBot`) + 멀티모달 Vision LLM + 공공데이터포털 국세청 무료 API + 홈택스 엑셀 대사**의 경량 파이프라인으로 완결합니다.
2. **1인 법인 세무 리스크 원천 방어 (Tax Compliance by Design)**
   - 대표이사 단독 식사(`811 복리후생비`) vs 외부 미팅(`813 기업업무추진비`·매입세액 불공제·참석자 기록) 구분, 업무용승용차 관련 비용(`822 차량유지비`·매입세액 불공제·연간 1,500만 원 한도 추적), 온라인 쇼핑몰(PG사) 결제 품목 소명 및 증빙 파일 정규화를 시스템 규칙으로 강제합니다.
3. **하네스 엔지니어링 기반 무결성 보장 (Harness-Driven Development)**
   - 모든 기능 개발 단위는 [scripts/harness.ps1](../scripts/harness.ps1)을 통해 **① 구문 컴파일(`compileall`) → ② 정적 분석(`ruff check`) → ③ DB 스키마 무결성 검증 → ④ 단위·통합 테스트(`pytest`) → ⑤ 변경 로그 기록(`CHANGELOG.md`, `CLAUDE.md`, `logs/dev_changes.jsonl`) → ⑥ Git 커밋 및 `origin/main` 푸시**의 6단계 사이클로 완결됩니다.

---

## 2. 전체 개발 단계(Phase) 로드맵

```mermaid
flowchart TD
    P1["Phase 1 (v0.1.0) — 완료\n기반 아키텍처 · 4대 DB 스키마 · SMS 파서\n세무 규칙 엔진 · 3단계 대사 코어 · 하네스 엔지니어링"]
    P2["Phase 2 (v0.2.0)\n공공데이터포털 국세청(NTS) 사업자 상태조회 API 연동\n& 가맹점 과세유형 30일 TTL 캐시 엔진"]
    P3["Phase 3 (v0.3.0)\n텔레그램 법인전표봇(@SoloLedgerBot) 양방향 연동\n& Vision LLM 영수증 OCR · 증빙 정규화 아카이빙"]
    P4["Phase 4 (v0.4.0)\n홈택스/카드사 매입내역 CSV·엑셀 배치 파서\n업무용승용차 한도 트래커 · 세무대리인 제출 패키지 생성기"]
    P5["Phase 5 (v1.0.0)\n경량 웹 대시보드 · CLI 관리 도구\nDocker Compose 무비용 배포 패키지 & E2E 통합 검증"]
    P6["Phase 6 (v1.1.0)\n순수 Android 네이티브 앱(Kotlin · Compose)\n원격 세무증빙 ZIP 다운로드 · 보안 인증 · 우리카드 푸시 연동"]
    P7["Phase 7 (v1.2.0)\n독립 창 Windows 데스크톱 앱(pywebview · PyInstaller)\n내장 서버 자동 기동·종료 · 무콘솔 SoloLedger.exe 패키징"]
    P8["Phase 8 (v1.3.0 — 완료)\n코어 경량 상태 그래프 엔진(workflow_graph)\n& 세무 마감 사전 감사 병렬 그래프(audit_graph)"]
    P9["Phase 9 (v1.4.0 — 완료)\nGoogle Cloud 서버리스 하이브리드(Cloud Run · GCS · Litestream)\n& Cloud Scheduler 트리거 · 로컬 NAS Pull 이중 백업"]
    P10["Phase 10 (v1.5.0 — 완료)\nBigQuery Property Graph 다년도 세무·공사원가 지식 그래프\n& GQL 리스크 감사 리포트"]
    P11["Phase 11 (v1.6.0 — 완료)\n세무사 ZIP·CSV 개별/이력 다운로드 · 클라우드 본프로그램(PC 디버깅 단방향 동기화)\n법인(디자인도하다)·개인(이스케이프디) 분리 페이지 · 전 기능 진행/완료 표시 · 선택지 전수 검증 룰"]
    P12["Phase 12 (v1.8.0 — 완료)\n상호명 기반 세무회계 분류 에이전트 3단계 고도화\n(업태·종목 보존 · Search Grounding 추론 · 배치 분류 및 승인 큐)"]

    P1 --> P2 --> P3 --> P4 --> P5 --> P6 --> P7 --> P8 --> P9 --> P10 --> P11 --> P12
```

| 단계 | 목표 버전 | 핵심 개발 범위 | 주요 산출물 (`src/sololedger/`) | 예상 공수 | 현재 상태 |
| :--- | :---: | :--- | :--- | :---: | :---: |
| **Phase 1** | `v0.1.0` | DB 스키마, 한국어 카드 SMS 파서, 세무 분류 엔진, 3단계 대사 코어, FastAPI 웹훅, 하네스 엔지니어링 | `db.py`, `sms_parser.py`, `tax_engine.py`, `reconciler.py`, `api.py`, `scripts/harness.ps1` | 8h | **완료 (`PASSED`)** |
| **Phase 2** | `v0.2.0` | 국세청 사업자등록 상태조회 API 연동, 사업자번호 체크섬 검증, `merchants` 30일 캐시, 과세유형별 공제 자동 전환 | `nts_client.py`, `merchant_service.py` | 8h | **완료 (`PASSED`)** |
| **Phase 3** | `v0.3.0` | `@SoloLedgerBot` 양방향 콜백/답장 처리, Vision LLM 영수증·주문내역 OCR, SHA-256 중복 방지, 증빙 파일 정규화 보관 | `telegram_bot.py`, `ocr_engine.py`, `archiver.py` | 14h | **완료 (`PASSED`)** |
| **Phase 4** | `v0.4.0` | 홈택스·카드사 엑셀/CSV 파서, 외화 결제 확정, 업무용승용차 1,500만 원 한도 집계, 세무사 제출용 CSV+ZIP 번들 생성기 | `importers.py`, `exporters.py`, `vehicle_tracker.py` | 12h | **완료 (`PASSED`)** |
| **Phase 5** | `v1.0.0` | 경량 웹 대시보드(미분류·소명 관리/파일 업로드), 운영 CLI, Docker Compose 배포 및 NAS(`Z:\`) 백업 자동화 | `dashboard.py`, `cli.py`, `nas_sync.py`, `docker-compose.yml` | 8h | **완료 (`PASSED`)** |
| **Phase 6** | `v1.1.0` | 순수 Android 전용 앱(`Kotlin + Jetpack Compose`), 원격 세무사 제출 ZIP/CSV 다운로드 API, Bearer 세션 인증 및 우리카드 푸시 수집 | `api.py`, `sms_parser.py`, `android/app/build.gradle.kts` | 12h | **완료 (`PASSED`)** |
| **Phase 7** | `v1.2.0` | 독립 창 Windows 데스크톱 앱(`pywebview` + `PyInstaller` `SoloLedger.exe`), 내장 FastAPI 생명주기 제어 및 루프백 자동 로그인 | `desktop_app.py`, `config.py`, `scripts/build_desktop.ps1`, `assets/sololedger.ico` | 6h | **완료 (`PASSED`)** |
| **Phase 8** | `v1.3.0` | 코어 경량 상태 그래프 엔진(전표 소명 순환 루프·체크포인트 중단/재개·세무 마감 사전 감사 병렬 그래프·코드/런타임 그래프 무결성 검증) | `workflow_graph.py`, `audit_graph.py`, `graph_engineering.py` | 10h | **완료 (`PASSED`)** |
| **Phase 9** | `v1.4.0` | Google Cloud 서버리스 하이브리드 전환(`Cloud Run`·`Cloud Storage`·`Litestream`·`Cloud Scheduler`) 및 NAS Pull 백업 | `storage_backend.py`, `cloud_sync.py`, `deploy/cloudrun.yaml` | 10h | **완료 (`PASSED`)** |
| **Phase 10** | `v1.5.0` | `BigQuery Property Graph` 다년도 세무·공사원가 지식 그래프 적재기 및 GQL 리스크 감사 리포트 | `bq_graph_exporter.py`, `sql/bigquery_property_graph.sql`, `scripts/setup_gcp_bigquery.ps1` | 8h | **완료 (`PASSED`)** |
| **Phase 11** | `v1.6.0` | 세무사 ZIP·CSV 개별/이력 다운로드, 클라우드 본프로그램 & PC 디버깅 단방향 동기화, 법인('디자인도하다')·개인('이스케이프디') 분리 페이지, 전 기능 진행/완료 피드백, 체크리스트·선택지 전수 검증 룰 | `exporters.py`, `cloud_sync.py`, `config.py`, `dashboard.py`, `plan_verifier.py`, `docs/FEATURE_VERIFICATION_PLAN.md` | 10h | **완료 (`PASSED`)** |
| **Phase 12** | `v1.8.0` | 상호명 기반 세무회계 분류 에이전트 3단계 고도화(`merchant_tax_profiles` 업태·종목 보존, 절삭·정규화 코어 상호 전파, Search Grounding 업종 추론·`900` 가드, 배치 분류 API 및 대시보드 승인 큐) | `merchant_agent.py`, `tax_engine.py`, `workflow_graph.py`, `api.py`, `dashboard.py`, `sql/schema.sql` | 8h | **완료 (`PASSED`)** |

---

## 3. 단계별 상세 개발 명세 및 검증 계획

### Phase 1: 기반 아키텍처, 코어 원장 엔진 & 하네스 엔지니어링 (`v0.1.0` — 완료)
- **구현 완료 항목**:
  - [sql/schema.sql](../sql/schema.sql): `merchants`, `card_transactions`, `receipt_ocr_metadata`, `tax_classification_rules` 4대 테이블 및 인덱스, 초기 세무 분류 규칙 4종 시드 데이터
  - [src/sololedger/sms_parser.py](../src/sololedger/sms_parser.py): 신한·KB국민·현대·삼성·하나·우리·기업/BC·NH농협 단일행/다중행/승인취소/누적금액 제거/승인번호 추출 파서
  - [src/sololedger/tax_engine.py](../src/sololedger/tax_engine.py): 우선순위 기반 정규식 세무 규칙 평가 및 공급가액·부가세 자동 분리 계산
  - [src/sololedger/reconciler.py](../src/sololedger/reconciler.py): 1순위(승인번호+금액) → 2순위(금액+10분 시간창) → 3순위(신규 강제 생성) 대사 엔진
  - [src/sololedger/api.py](../src/sololedger/api.py): `POST /api/v1/webhooks/sms`, `POST /api/v1/reconcile`, `GET /api/v1/transactions`, `GET /health`
  - [scripts/harness.ps1](../scripts/harness.ps1) 및 [.agents/hooks.json](../.agents/hooks.json): 4단계 자동 검증, 변경 이력 3중 로깅, 미커밋/미푸시 종료 방지 가드
- **검증 현황**: `pytest` 21개 테스트 케이스 통과 (`PASSED`)

---

### Phase 2: 국세청(NTS) 사업자 상태조회 연동 및 가맹점 캐시 고도화 (`v0.2.0`)
- **목적**: 가맹점 사업자등록번호를 기반으로 일반과세자·간이과세자·면세사업자·휴폐업 여부를 자동 판별하여 부가세 매입세액 부당공제 리스크를 제거하고, 30일 캐싱으로 외부 API 호출을 최소화합니다.
- **세부 구현 과제**:
  1. **사업자등록번호 유효성 및 정규화 유틸리티 (`nts_client.py`)**
     - 하이픈(`-`) 및 공백 제거, 10자리 숫자 형식 검증 및 대한민국 사업자등록번호 체크섬(가중치 `1, 3, 7, 1, 3, 7, 1, 3, 5`) 검증 함수 구현.
  2. **공공데이터포털 국세청 상태조회 API 비동기 클라이언트 (`nts_client.py`)**
     - 환경변수 `NTS_API_SERVICE_KEY` 연동 (`https://api.odcloud.kr/api/nts-businessman/v1/status`).
     - 국세청 응답 코드(`b_stt_cd`: `01` 계속 / `02` 휴업 / `03` 폐업, `tax_type_cd`: `01` 일반 / `02` 간이 / `03` 과특 / `04` 면세 등)를 내부 표준 코드(`GENERAL`, `SIMPLIFIED`, `EXEMPT`, `UNREGISTERED` 및 `ACTIVE`, `SUSPENDED`, `CLOSED`)로 변환.
     - API 키 미설정 개발 환경에서도 동작하도록 결정론적 Local Fallback / Mock 어댑터 지원.
  3. **`merchants` 30일 TTL 캐시 및 원장 자동 반영 서비스 (`merchant_service.py`)**
     - `merchants.nts_verified_at`이 현재 시각 기준 30일 이내면 DB 캐시 즉시 반환, 경과 또는 미존재 시 국세청 API 호출 후 Upsert.
     - 가맹점의 `default_account_code`가 지정되어 있는 경우 반복 방문 시 최우선 계정 매핑 지원.
     - `POST /api/v1/merchants/verify` 엔드포인트 추가 및 대사/OCR 파이프라인 자동 연동.
- **하네스 검증 테스트 (`tests/test_nts_client.py`)**:
  - 사업자번호 체크섬 정상/오류 케이스 검증
  - 30일 이내 캐시 히트 시 외부 HTTP 호출 미발생 검증
  - 간이과세자·면세·폐업자 판정 시 원장 `vat_deduction_type`이 `NON_DEDUCTIBLE`(사유 `SIMPLIFIED_TAX`) 또는 `EXEMPT`로 자동 전환되는지 검증

---

### Phase 3: 텔레그램 법인전표봇(`@SoloLedgerBot`) 양방향 연동 및 Vision OCR 파이프라인 (`v0.3.0`)
- **목적**: 결제 직후 메신저에서 10초 내에 용도(단독 식사 vs 거래처 미팅)와 품목(쿠팡 등 PG 결제)을 확정하고, 영수증 사진을 Vision LLM으로 파싱·정규화 보관합니다.
- **세부 구현 과제**:
  1. **증빙 이미지 해싱 및 정규화 아카이빙 모듈 (`archiver.py`)**
     - 업로드 파일의 SHA-256 해시(`file_hash_sha256`) 계산 → `receipt_ocr_metadata` 중복 검사로 동일 영수증 재업로드 원천 차단 (`409 Conflict` / 중복 안내).
     - 정규화 파일명 생성기: `{YYYYMMDD}_{가맹점명}_{계정과목명}_{주요품목}_{금액}.{ext}` (파일시스템 금지 문자 자동 정제).
  2. **멀티모달 Vision LLM 영수증·주문내역 파서 (`ocr_engine.py`)**
     - 영수증 이미지 또는 온라인 쇼핑몰 캡처본에서 `biz_reg_no`, `merchant_name`, `approval_no`, `transacted_at`, `total_amount`, `supply_value`, `vat_amount`, `line_items` 배열(`[{"item": "...", "qty": 1, "price": ...}]`), `confidence`를 JSON 스키마로 추출.
     - 추출 결과를 `receipt_ocr_metadata`에 저장하고 `reconcile_single_item`(`reconcile_source='OCR_MATCHED'`)을 호출하여 기존 `SMS_ONLY` 원장과 자동 결합.
     - 카드 승인 원장 금액과 영수증 OCR 금액 불일치 시 경고 플래그 반환.
  3. **텔레그램 봇 양방향 웹훅 및 API 엔드포인트 (`telegram_bot.py`, `api.py`)**
     - `POST /api/v1/webhooks/telegram`:
       - **인라인 콜백 쿼리 처리**: 식음료 결제 알림의 `[단독 식사(복리후생비)]` 선택 시 `811 복리후생비` + `DEDUCTIBLE` 확정, `[거래처 미팅(기업업무추진비)]` 선택 시 `813 기업업무추진비` + `NON_DEDUCTIBLE`(`ENTERTAINMENT`) 전환 및 참석자 입력 안내.
       - **텍스트 답장(Reply) 처리**: 전표 알림 메시지에 답장으로 `"모니터암 구매 (비품)"` 또는 `"A사 김철수 대표 미팅"` 입력 시 해당 `tx_id`의 `counterparty_info` 및 계정과목 업데이트.
       - **사진(Photo/Document) 수신 처리**: 영수증 이미지 다운로드 → `archiver` + `ocr_engine` 실행 → 매칭 결과 답장 전송.
     - `POST /api/v1/receipts/upload`: 웹/API 직접 영수증 업로드 엔드포인트 제공.
- **하네스 검증 테스트 (`tests/test_ocr_and_bot.py`)**:
  - 동일 이미지 SHA-256 중복 업로드 차단 검증
  - 정규화 파일명 생성 규칙(`20261020_쿠팡_소모품비_모니터암_45000.jpg`) 검증
  - 텔레그램 인라인 콜백(복리후생비 ↔ 기업업무추진비 불공제 전환) 및 메모 업데이트 검증
  - Vision OCR 추출 결과와 `SMS_ONLY` 원장 간 자동 매칭 검증

---

### Phase 4: 홈택스·카드사 엑셀(CSV) 대사 및 세무대리인 제출용 패키지 생성기 (`v0.4.0`)
- **목적**: 월말·분기별 홈택스 및 카드사 매입 확정 내역과 실시간 원장을 대사(Reconciliation)하고, 세무대리인(세무사 사무소)에게 전달할 표준 기장 엑셀(CSV)과 증빙 ZIP 패키지를 원클릭 생성합니다.
- **세부 구현 과제**:
  1. **홈택스 및 카드사 매입내역 CSV/Excel 파서 (`importers.py`)**
     - UTF-8(BOM 포함) 및 CP949(EUC-KR) 인코딩 자동 감지.
     - 홈택스 '사업용신용카드 매입내역' 표준 컬럼(거래일시, 카드번호, 승인번호, 가맹점명, 사업자등록번호, 공급가액, 부가세, 합계, 과세유형, 공제여부)을 `ReconcileItem` 리스트로 변환.
     - 해외 원화/외화 결제 건의 최종 원화 청구 확정 금액 업데이트 및 취소 전표 자동 반영.
     - `POST /api/v1/imports/hometax-csv` 엔드포인트 구현.
  2. **업무용승용차 연간 1,500만 원 한도 트래커 (`vehicle_tracker.py`)**
     - 귀속 연도(`YYYY`) 기준 `is_vehicle_expense = 1` 거래 합계 집계, 연간 1,500만 원 특례 한도 대비 사용률(%) 및 잔여 한도 계산.
     - `GET /api/v1/analytics/vehicle-limit?year=2026` 엔드포인트 구현.
  3. **세무대리인 제출용 표준 엑셀(CSV) 및 증빙 아카이브 번들러 (`exporters.py`)**
     - 귀속 연월(`YYYYMM`, 예: `202610`) 대상 거래 원장 조회 및 세무사 기장 표준 컬럼(일자, 카드뒷자리, 승인번호, 가맹점명, 사업자번호, 공급가액, 부가세, 합계, 계정과목코드, 계정과목명, 공제여부, 불공제사유, 적요/참석자, 증빙파일명) CSV 생성(엑셀 한글 호환을 위한 `utf-8-sig` 인코딩).
     - 매핑된 정규화 증빙 이미지 파일들과 기장 CSV를 `SoloLedger_세무증빙_{YYYYMM}.zip`으로 압축 생성.
     - 출력 완료된 거래의 `exported_year_month = 'YYYYMM'` 업데이트로 차기 중복 신고 방지 (`force_reexport` 옵션 지원).
     - `POST /api/v1/exports/tax-pack` 엔드포인트 구현.
- **하네스 검증 테스트 (`tests/test_import_export.py`)**:
  - 홈택스 샘플 CSV 업로드 시 1·2·3순위 대사 자동 수행 검증
  - 업무용승용차 비용 누적 합산 및 1,500만 원 초과 여부 판정 검증
  - 귀속 연월 세무 패키지(CSV + 증빙 ZIP) 생성 및 `exported_year_month` 마킹을 통한 중복 출력 차단 검증

---

### Phase 5: 경량 웹 대시보드, 운영 CLI 및 Docker Compose 배포 (`v1.0.0`)
- **목적**: 별도 프론트엔드 빌드 체인 없이 즉시 사용할 수 있는 경량 관리 대시보드와 원클릭 컨테이너 배포 환경을 완성합니다.
- **세부 구현 과제**:
  1. **경량 관리 웹 대시보드 (`dashboard.py`)**
     - FastAPI 내장 HTML 대시보드 (`GET /dashboard`):
       - 월별 총 지출액, 공제 가능 부가세 합계, 불공제 합계, 업무용승용차 한도 게이지 표시
       - 미분류(`999`) 또는 품목/참석자 미입력 건 인라인 수정 폼
       - 홈택스 CSV 업로드 및 세무사 제출용 ZIP 다운로드 버튼
  2. **운영 및 배치 CLI (`cli.py`)**
     - `uv run python -m sololedger.cli init-db | import-csv | export-pack | status` 명령어 지원.
  3. **무비용 컨테이너 배포 구성 (`Dockerfile`, `docker-compose.yml`)**
     - `sololedger-api` 컨테이너 정의, SQLite DB 및 영수증 보관소(`archive/`) 볼륨 마운트 구성.
- **하네스 검증 테스트 (`tests/test_e2e_lifecycle.py`)**:
  - `SMS 수신 → 텔레그램 메모/OCR 결합 → 국세청 과세유형 반영 → 홈택스 CSV 대사 → 세무사 ZIP+CSV 출력 → 대시보드 통계 조회` 전 주기(Full Lifecycle) 통합 시나리오 검증.

---

### Phase 6: 순수 Android 전용 앱(`Kotlin · Jetpack Compose`) 및 원격 세무증빙·보안 API 확장 (`v1.1.0`)
- **목적**: 외부에서도 스마트폰 전용 앱(`.apk`)으로 영수증을 촬영·분류하고 거래명세서를 점검한 뒤, 세무사 제출용 `SoloLedger_세무증빙_{YYYYMM}.zip` 패키지를 카카오톡·이메일로 즉시 공유할 수 있도록 구현합니다.
- **세부 구현 과제**:
  1. **원격 모바일 인증 · 보안 강화 및 세무증빙 스트리밍 API (`api.py`, `config.py`, `sms_parser.py`)**
     - `POST /api/v1/auth/login`: 관리자 비밀번호(`SOLOLEDGER_ADMIN_PASSWORD`) 또는 API 키 검증(`hmac.compare_digest`) 후 30일 유효 서명 Bearer 세션 토큰 발급.
     - `GET /api/v1/exports/tax-pack/{year_month}/download` 및 `GET /api/v1/exports/tax-pack/{year_month}/csv`: 원격 앱에서 세무사 제출용 ZIP/CSV 번들을 즉시 생성·다운로드.
     - `POST /api/v1/webhooks/push`: 우리WON카드(`com.wooricard.smartapp`) 등 카드사 앱 푸시 수신 및 광고·명세서 알림 자동 필터링.
     - 외부 노출 대비 보안 강화(`SOLOLEDGER_AUTH_REQUIRED` 잠금, HTML 증빙 CSP 샌드박스, 프로덕션 초기화/UNC 경로 차단).
  2. **순수 Android 네이티브 앱 (`android/`, `kr.sololedger.mobile`)**
     - 요약 대시보드(월별 지출·부가세·승용차 1,500만 원 한도·원격 이메일 스캔·NAS 백업), 카메라 영수증 촬영 및 홈택스/우리카드 엑셀·CSV 업로드, 원장·거래명세서 상세 열람 및 계정·적요 편집, 세무사 제출 ZIP 원터치 공유(`Intent.ACTION_SEND`), 선택형 우리카드 푸시 자동 수집(`NotificationListenerService` + 오프라인 큐) 및 지문 잠금(`BiometricPrompt`).
- **하네스 검증 테스트 (`tests/test_mobile_api.py`)**:
  - 모바일 로그인 토큰 발급·Bearer 인증·`SOLOLEDGER_AUTH_REQUIRED` 잠금 검증
  - 우리WON카드 결제 푸시 파싱 및 광고·청구서 알림 자동 무시 검증
  - 세무사 제출용 ZIP/CSV 원격 다운로드 무결성 및 프로덕션 보호 가드 검증

---

### Phase 7: 독립 창 Windows 네이티브 데스크톱 앱 (`pywebview · PyInstaller`) (`v1.2.0`)
- **목적**: 매번 PowerShell 명령어로 백그라운드 서버를 수동 기동할 필요 없이, 일반 PC 프로그램(`SoloLedger.exe`) 더블클릭만으로 독립된 전용 프로그램 창이 열리고 창 종료 시 내장 서버도 함께 정리되도록 구현합니다.
- **세부 구현 과제**:
  1. **내장 FastAPI 생명주기 제어 및 포트 협상 엔진 (`desktop_app.py`)**
     - `EmbeddedServerController`: 백그라운드 데몬 스레드에서 내장 Uvicorn(`sololedger.api:app`) 기동, `/health` 준비 완료 대기, 창 종료 시 `should_exit` 우아한 종료 보장.
     - 스마트 포트 협상(`negotiate_server_endpoint`): 8000번 포트에 이미 SoloLedger 서버가 실행 중이면 중복 기동 없이 즉시 연결(`reuse_existing`), 타 프로그램 점유 시 유휴 포트 자동 할당.
     - 무콘솔(`--noconsole`) 스트림 안전 가드(`ensure_safe_stdio`) 및 Windows 작업표시줄 고유 앱 ID(`kr.sololedger.desktop`) 등록.
  2. **루프백 세션 부트스트랩 및 PyInstaller 번들 경로 호환 (`api.py`, `config.py`)**
     - `GET /desktop-launch`: 로컬 루프백(`127.0.0.1`) + HMAC 서명 토큰 검증 후 `sololedger_session` 쿠키 발급 및 `/dashboard` 자동 진입.
     - PyInstaller 단일 실행파일(`sys.frozen` / `_MEIPASS`) 실행 시에도 프로젝트 루트의 `sololedger_prod.db`, `.env`, `archive/`를 안전하게 참조하고 내장 리소스(`sql/schema.sql`, `docs/USER_MANUAL.html`, `assets/sololedger.ico`) 폴백 지원.
  3. **원클릭 빌드 · 아이콘 생성 · 자가 검증 파이프라인 (`scripts/build_desktop.ps1`, `scripts/generate_icon.py`)**
     - `dist\SoloLedger.exe` 단일 실행파일 패키징, 작업공간/바탕화면 바로가기(`SoloLedger.lnk`) 생성 및 `--check-only` 스모크 검증 자동 수행.
- **하네스 검증 테스트 (`tests/test_desktop_app.py`)**:
  - PyInstaller 번들(`sys.frozen`) 환경에서의 `PROJECT_ROOT`·`BUNDLE_ROOT` 경로 해석 검증
  - `GET /desktop-launch` 루프백 전용 제한 및 서명 토큰 쿠키 발급 검증
  - 내장 서버 기동·포트 충돌 우회·기존 서버 재사용 및 종료 정리 검증

---

### Phase 8: 코어 경량 상태 그래프 엔진 및 사전 세무 감사 그래프 (`v1.3.0` — 완료)
- **목적**: [CLOUD_AND_GRAPH_PLAN.md](./CLOUD_AND_GRAPH_PLAN.md) 설계에 따라 외부 중량 프레임워크 없이 `Pydantic` 상태 모델과 SQLite 체크포인트 기반의 경량 그래프 엔진을 구축하여, 미분류·PG 전표의 AI 재검증 순환·소명 중단/재개와 세무 패키지 출력 전 병렬 사전 감사를 자동화합니다.
- **세부 구현 과제**:
  1. **경량 상태 그래프 런타임 및 체크포인터 (`workflow_graph.py`, `sql/schema.sql`)**
     - `GraphState` 공유 상태 모델, 결정론적/AI `Node`, 조건부 라우팅(`ConditionalEdge`) 및 최대 재시도 제한을 포함한 순환(`Cycle`) 실행기 구현.
     - `workflow_checkpoints` 테이블 추가로 `human_interrupt`(텔레그램·대시보드 소명 대기) 시점 상태 영속화 및 응답 수신 시 `RESUME` 복원 지원.
  2. **전표 처리·소명 상태 그래프 & 사전 세무 감사 병렬 그래프 (`workflow_graph.py`, `audit_graph.py`)**
     - 기존 확정 규칙(주유소·SaaS 등)은 AI 호출 없이 즉시 확정(LLM 비용 0원)하고, `999` 미분류·PG 다품목·영수증 불일치 건만 `llm_tax_inference` → `arithmetic_tax_validator` 순환 루프로 라우팅.
     - [exporters.py](../src/sololedger/exporters.py) 실행 직전 `audit_vat_status`(간이·면세·폐업 오분류), `audit_vehicle_and_card_policy`(승용차 1,500만 원 한도·개인카드 혼입), `audit_missing_evidence`(`813` 참석자·증빙 누락)를 병렬 팬아웃(`Fan-out`)으로 점검 후 조인(`Join`) 판정.
  3. **워크플로 및 감사 API 엔드포인트 (`api.py`, `graph_engineering.py`)**
     - `POST /api/v1/workflows/transactions/{tx_id}/run` (전표 상태 그래프 실행)
     - `POST /api/v1/workflows/transactions/{tx_id}/resume` (중단된 소명 체크포인트 재개)
     - `POST /api/v1/audits/tax-pack/{year_month}` (세무 패키지 제출 전 사전 세무 감사 실행)
     - `GET /api/v1/system/engineering-graph` (코드·런타임 자동 직결·스키마·상태그래프 무결성 검증)
- **하네스 검증 테스트 (`tests/test_workflow_graph.py`, `tests/test_graph_engineering.py`)**:
  - 확정 규칙 전표의 LLM 미호출(0-cost) 단축 경로 검증
  - 산술 불일치·사업자번호 오인식 시 재추출 순환 루프(`Cycle`) 및 최대 재시도 상한 검증
  - `human_interrupt` 체크포인트 저장 후 `RESUME` 재개 및 세무 감사 병렬 팬아웃/조인 리스크 탐지 검증

---

### Phase 9: Google Cloud 서버리스 하이브리드 전환 및 스토리지 추상화 (`v1.4.0` — 완료)
- **목적**: 로컬 PC를 24시간 켜 두지 않아도 모바일 푸시·SMS·텔레그램 웹훅과 정기 IMAP 주문 수집이 중단 없이 동작하도록 `Cloud Run (max-instances=1) + Cloud Storage + Litestream + Secret Manager + Cloud Scheduler` 기반 서버리스 허브를 구축하고, 로컬 PC/NAS(`Z:\`) Pull 이중 백업과 공존시킵니다.
- **세부 구현 과제**:
  1. **스토리지 백엔드 추상화 (`storage_backend.py`)**
     - 로컬 파일시스템(`archive/`)과 Google `Cloud Storage` 버킷을 단일 인터페이스로 추상화하여 영수증 원본·정규화 파일·세무 ZIP 패키지의 저장·조회·서명 URL 생성을 투명하게 지원 (`SoloLedger.exe` 로컬 동작 100% 유지).
  2. **SQLite 서버리스 영속화 및 클라우드 스케줄러 잡 (`cloud_sync.py`, `api.py`, `deploy/cloudrun.yaml`)**
     - `Cloud Run` `max-instances=1` + `/tmp` SQLite 구동 + `Litestream` 실시간 GCS WAL 복제(또는 기동 스냅샷 복원/업로드) 구성으로 GCS FUSE 잠금 충돌 원천 방지.
     - `SOLOLEDGER_CLOUD_MODE=true` 시 내부 `while True` 이메일 폴링 루프를 비활성화하고 `Cloud Scheduler` OIDC 호출용 잡 엔드포인트 제공:
       - `POST /api/v1/cloud/jobs/email-sync` (정기 IMAP 주문/결제 메일 스캔)
       - `POST /api/v1/cloud/jobs/snapshot-backup` (SQLite 핫 스냅샷 및 GCS 아카이브 검증)
     - 로컬 엣지 수집기(`phone_adb.py`, Chrome CDP 크롤러) → Cloud Hub 업로드 및 로컬 NAS(`Z:\SoloLedger`) Pull 동기화 스크립트 제공.
- **하네스 검증 테스트 (`tests/test_cloud_storage.py`)**:
  - `StorageBackend` 로컬 ↔ Mock GCS 전환 시 증빙 저장·SHA-256 중복 차단·ZIP 다운로드 정합성 검증
  - `SOLOLEDGER_CLOUD_MODE=true` 환경에서의 스케줄러 잡 인증 및 스냅샷 복원/백업 시뮬레이션 검증

---

### Phase 10: BigQuery Property Graph 다년도 세무·원가 지식 그래프 (`v1.5.0` — 완료)
- **목적**: 월별·분기별 확정 원장 및 품목 상세 내역이 다년간 축적됨에 따라, Google Cloud `BigQuery` 위에 표준 SQL 기반 속성 그래프(`CREATE PROPERTY GRAPH`)를 구축하여 공사원가(`501`·`511`) 계정 추천 정확도와 다중 홉 세무 리스크 감사 역량을 고도화합니다.
- **세부 구현 과제**:
  1. **BigQuery 그래프 스키마 및 GQL 정의 (`sql/bigquery_property_graph.sql`)**
     - `Merchant`, `CardTransaction`, `OrderLineItem`, `AccountCategory`, `ConstructionSite` 노드 테이블과 `PURCHASED_AT`, `CONTAINS_ITEM`, `CLASSIFIED_AS`, `ATTRIBUTED_TO` 엣지 관계 및 `CREATE PROPERTY GRAPH` DDL 정의.
  2. **확정 원장 배치 적재기 및 GQL 분석 연동 (`bq_graph_exporter.py`, `api.py`, `scripts/setup_gcp_bigquery.ps1`)**
     - 마감된 원장·품목 데이터를 BigQuery 적재 포맷(NDJSON/Parquet)으로 내보내고 그래프 기반 이상 지출 패턴·유사 품목 계정 추천 결과를 조회.
     - `GET /api/v1/analytics/bigquery-status`, `POST /api/v1/analytics/bigquery-provision`, `POST /api/v1/analytics/bigquery-export` 엔드포인트 구현.
- **하네스 검증 테스트 (`tests/test_bq_graph.py`)**:
  - 원장·가맹점·품목 데이터의 그래프 노드/엣지 정규화 직렬화 및 무결성 검증
  - Mock BigQuery 클라이언트를 이용한 적재·GQL 리스크 요약 파싱 검증

---

### Phase 11: 세무사 패키지 개별·이력 다운로드, 클라우드 본프로그램 전환, 법인·개인 이원화 및 전수 검증 하네스 (`v1.6.0` — 완료)
- **목적**: [FEATURE_VERIFICATION_PLAN.md](./FEATURE_VERIFICATION_PLAN.md) 설계에 따라 세무사 제출용 ZIP·CSV 개별 및 과거 생성분 재다운로드, 클라우드 본프로그램 중심 운영(PC는 디버깅 및 Cloud→PC 단방향 동기화만 허용, 클라우드의 PC 데이터 수신 원천 차단), 법인회사 **'디자인도하다'**와 개인회사 **'이스케이프디'** 독립 페이지 운영, 전 기능 진행사항·완료 메시지 피드백, 그리고 체크리스트·선택지 전수·비회귀 검토 룰을 완성합니다.
- **세부 구현 과제**:
  1. **세무사 제출용 ZIP·CSV 개별 다운로드 및 생성 이력 관리 (`exporters.py`, `sql/schema.sql`, `api.py`)**
     - `tax_export_history` 테이블 및 `exports/history/` 불변 스냅샷 아카이빙(로컬 + GCS 연동)으로 생성 회차별 ZIP·기장원장 CSV·경비제외 CSV 보존.
     - `GET /api/v1/exports/tax-pack/history`, `GET /api/v1/exports/tax-pack/history/{export_id}/download`, `GET /api/v1/exports/tax-pack/{year_month}/excluded-csv` 구현.
  2. **클라우드 본프로그램 전환 · PC 디버깅 모드 및 단방향 동기화 보안 (`cloud_sync.py`, `desktop_app.py`, `api.py`)**
     - 클라우드(`SOLOLEDGER_CLOUD_MODE=true`)를 본프로그램(`cloud_main`), PC를 디버깅 전용(`pc_debug`)으로 분리하고, 클라우드에서 PC 스냅샷 반영(`POST /api/v1/cloud/sync/apply-snapshot`) 및 PC→클라우드 푸시(`POST /api/v1/cloud/sync/push`)를 `403 Forbidden`으로 원천 차단.
     - PC 디버깅 버전에서는 `POST /api/v1/cloud/sync/pull`을 통해 클라우드 본프로그램 원장(전체/법인/개인 선택)을 안전 백업 후 가져오는 단방향 동기화 지원.
  3. **법인회사('디자인도하다') · 개인회사('이스케이프디') 독립 페이지 및 격리 운영 (`config.py`, `dashboard.py`, `api.py`)**
     - `contextvars` 기반 무변형 물리 격리로 법인회사 **'디자인도하다'**(`GET /dashboard/corporate`)와 개인회사 **'이스케이프디'**(`GET /dashboard/personal`) 페이지·원장·증빙·카드정책을 완벽 분리하고 `GET /api/v1/companies` 제공.
  4. **전 기능 진행사항·완료 메시지 표시 및 체크리스트·선택지 전수 검토 룰 (`dashboard.py`, `plan_verifier.py`)**
     - 모든 대시보드 액션 실행 시 실시간 진행 상태(스피너·진행률·단계 안내)와 완료 요약 메시지(및 즉시 다운로드 액션) 표시.
     - `plan_verifier.py`에 `verify_feature_verification_checklist` 룰을 통합해 체크리스트 완료, 선택지 전수 테스트(`parametrize`), 기존 기능 비회귀를 하네스에서 강제 검증.
- **하네스 검증 테스트 (`tests/test_phase11_verification.py`)**:
  - 세무사 ZIP·CSV·경비제외 CSV 개별 다운로드 및 다회차 이전 생성 내역 재다운로드·GCS 콜드스타트 복원 검증
  - 클라우드 본프로그램의 PC 데이터 수신 차단(`403`) 및 PC 디버깅 모드의 클라우드 데이터 단방향 가져오기(전체/법인/개인) 검증
  - 법인('디자인도하다')·개인('이스케이프디') 페이지 분리, 데이터 격리, 모든 선택지 전수 조합 및 Headless Chromium 진행/완료 UI 검증

---

### Phase 12: 상호명 기반 세무회계 분류 에이전트 3단계 고도화 (`v1.8.0` — 완료)
- **목적**: 정적 정규식에 없는 법인명·약칭·절삭 상호에 대해 ① 홈택스 업태·종목 DB 영속 보존 및 정규화 코어 상호 전파, ② Google Search Grounding 연동 업종 추론 및 회사별 도메인 맥락·`900 경비제외` 안전 가드, ③ 미분류(`999`) 가맹점 클러스터 배치 분류 및 대시보드 원클릭 승인 큐를 완성합니다.
- **세부 구현 과제**:
  1. **무변형 가산 테이블 `merchant_tax_profiles` 및 정규화 클러스터 전파 (`sql/schema.sql`, `tax_engine.py`, `reconciler.py`, `dashboard.py`)**
     - 코어 5대 테이블 변형 없이 `merchant_tax_profiles`에 홈택스 `biz_category`·`biz_item` 및 추천 프로필을 보존하고, 절삭 공단 주차장(`서울특별시영등포구시`)·항공사(`진에어` 등)·관공서·키오스크 서브-PG 가드와 전각/반각·법인격 변형 코어 상호 동시 전파를 지원합니다.
  2. **Search-Grounded 상호 업종 추론 및 세무 안전 가드 (`merchant_agent.py`, `workflow_graph.py`, `config.py`)**
     - Gemini `google_search` Grounding(및 비-Grounding/오프라인 휴리스틱 순차 폴백), 회사별 업종 맥락(`디자인도하다` vs `이스케이프디`), `900 경비제외` 후보 분리 및 `900`/`813`/불확실 PG 자동확정 차단(`HOUSEHOLD_EXPENSE_CONFIRMATION_900`, `UNKNOWN_MERCHANT_INDUSTRY_REVIEW`)을 구현합니다.
  3. **가맹점 클러스터 배치 분류 API 및 대시보드 승인 큐 (`api.py`, `dashboard.py`, `graph_engineering.py`)**
     - `GET /api/v1/workflows/merchants/queue`
     - `POST /api/v1/workflows/merchants/batch-classify`
     - `POST /api/v1/workflows/merchants/review`
- **하네스 검증 테스트 (`tests/test_merchant_agent.py`)**:
  - 업태·종목 영속 복원, 절삭 가드, 정규화 코어 전파 및 공유 PG 사업자번호 오염 방지 검증
  - Search Grounding 요청·출처 파싱·`400`/`503` 폴백·회사별 도메인 맥락 및 `900` 자동확정 차단 검증
  - 배치 분류 정책(`auto_high_confidence`/`queue_only`/`deterministic_only`), 큐 필터 6종, 검토 액션 3종(`approve`/`exclude_900`/`dismiss`) 전 선택지 `parametrize` 검증

---

## 4. 디렉토리 및 모듈 확장 설계도

```text
SoloLedger/
├── .agents/                        # [구축완료] 에이전트 훅(PostToolUse/Stop), 규칙, 하네스 스킬
├── .githooks/                      # [구축완료] Git pre-commit 검증 가드
├── deploy/                         # [Phase 9 완료] Google Cloud Run · Litestream · Scheduler 배포 정의
├── docs/
│   ├── ARCHITECTURE_SPEC.md        # [구축완료] 아키텍처 및 도메인 설계 원본 명세
│   ├── CLOUD_AND_GRAPH_PLAN.md     # [구축완료] 그래프 엔지니어링 & Google Cloud 하이브리드 전환 설계서
│   ├── FEATURE_VERIFICATION_PLAN.md # [Phase 11 완료] 기능 검증 체크리스트·선택지 전수·비회귀 검토 명세
│   └── DEVELOPMENT_PLAN.md         # [본 문서] 단계별 마스터 개발 계획서
├── logs/                           # [구축완료] 변경 로그(dev_changes.jsonl) 및 검증 리포트
├── scripts/
│   └── harness.ps1                 # [구축완료] 통합 하네스 CLI (verify / log / commit-push / status)
├── sql/
│   ├── schema.sql                  # [구축완료] 4대 핵심 테이블 DDL 및 세무 규칙 시드
│   └── bigquery_property_graph.sql # [Phase 10 완료] BigQuery Property Graph DDL 및 GQL 감사 쿼리
├── src/sololedger/
│   ├── __init__.py                 # [Phase 1 완료] 패키지 버전 정의
│   ├── config.py                   # [Phase 1 완료] 환경변수 및 경로 설정
│   ├── db.py                       # [Phase 1 완료] SQLite 초기화 및 연결 관리
│   ├── models.py                   # [Phase 1 완료] Pydantic 요청/응답 스키마
│   ├── sms_parser.py               # [Phase 1 완료] 국내 카드사 SMS 필드별 파서
│   ├── tax_engine.py               # [Phase 1 완료] 세무 자동 분류 규칙 엔진
│   ├── reconciler.py               # [Phase 1 완료] 3단계 자동 대사 엔진
│   ├── notifier.py                 # [Phase 1 완료] 텔레그램 알림 발송기
│   ├── api.py                      # [Phase 1~10 완료] FastAPI 라우터 및 엔드포인트
│   ├── plan_verifier.py            # [하네스 완료] 개발 계획서-코드 정합성 검증 엔진
│   ├── nts_client.py               # [Phase 2 완료] 국세청 사업자 상태조회 API 및 체크섬 검증
│   ├── merchant_service.py         # [Phase 2 완료] 가맹점 30일 TTL 캐시 서비스
│   ├── archiver.py                 # [Phase 3 완료] 증빙 파일 SHA-256 해싱 및 정규화 아카이빙
│   ├── ocr_engine.py               # [Phase 3 완료] 멀티모달 Vision LLM 영수증 파서
│   ├── telegram_bot.py             # [Phase 3 완료] @SoloLedgerBot 콜백·답장·사진 핸들러
│   ├── importers.py                # [Phase 4 완료] 홈택스·카드사 CSV/엑셀 배치 파서
│   ├── vehicle_tracker.py          # [Phase 4 완료] 업무용승용차 연간 1,500만 원 한도 추적기
│   ├── exporters.py                # [Phase 4 완료] 세무사 제출용 CSV 및 증빙 ZIP 생성기
│   ├── dashboard.py                # [Phase 5 완료] 경량 웹 대시보드 뷰 및 인라인 전표 수정
│   ├── nas_sync.py                 # [Phase 5 완료] ipDISK NAS(Z:\) SQLite 온라인 백업 및 증빙 미러링
│   ├── cli.py                      # [Phase 5 완료] 운영 및 정산 CLI 도구
│   ├── desktop_app.py              # [Phase 7 완료] pywebview 독립 창 데스크톱 실행기
│   ├── workflow_graph.py           # [Phase 8 완료] 경량 상태 그래프 엔진 및 체크포인터
│   ├── audit_graph.py              # [Phase 8 완료] 세무 마감 사전 감사 병렬 그래프
│   ├── storage_backend.py          # [Phase 9 완료] 로컬 / Cloud Storage 통합 스토리지 추상화
│   ├── cloud_sync.py               # [Phase 9 완료] SQLite 스냅샷 복제 및 Cloud Scheduler 잡
│   ├── bq_graph_exporter.py        # [Phase 10 완료] BigQuery Property Graph 적재 및 GQL 분석기
│   └── merchant_agent.py           # [Phase 12 완료] Search-Grounded 상호 분류 에이전트 및 배치 승인 큐
└── tests/
    ├── conftest.py                 # [Phase 1 완료] 격리된 테스트 DB 픽스처
    ├── test_schema.py              # [Phase 1 완료] 스키마 및 시드 검증
    ├── test_sms_parser.py          # [Phase 1 완료] 카드사별 SMS 파싱 검증
    ├── test_tax_engine.py          # [Phase 1 완료] 세무 규칙 및 부가세 계산 검증
    ├── test_reconciler.py          # [Phase 1 완료] 3단계 대사 알고리즘 검증
    ├── test_api_webhook.py         # [Phase 1 완료] FastAPI 웹훅 및 대사 API 검증
    ├── test_plan_verifier.py       # [하네스 완료] 개발 계획서 정합성 검증 테스트
    ├── test_nts_client.py          # [Phase 2 완료] 국세청 API·캐시·체크섬 테스트
    ├── test_ocr_and_bot.py         # [Phase 3 완료] OCR·중복차단·텔레그램 봇 테스트
    ├── test_receipt_dataset.py     # [Phase 3 완료] 한국형 영수증 8대 변칙 골든 데이터셋 테스트
    ├── test_import_export.py       # [Phase 4 완료] 홈택스 임포트·차량한도·세무팩 익스포트 테스트
    ├── test_e2e_lifecycle.py       # [Phase 5 완료] 전 주기 End-to-End 통합 테스트
    ├── test_nas_sync.py            # [Phase 5 완료] NAS(Z:\) 안전 백업 및 증빙 동기화 테스트
    ├── test_mobile_api.py          # [Phase 6 완료] 모바일 인증·우리카드 푸시·원격 ZIP 테스트
    ├── test_desktop_app.py         # [Phase 7 완료] 데스크톱 번들·루프백 자동로그인·서버 수명주기 테스트
    ├── test_workflow_graph.py      # [Phase 8 완료] 상태 그래프 순환·체크포인트·사전 감사 테스트
    ├── test_cloud_storage.py       # [Phase 9 완료] 스토리지 추상화·클라우드 스케줄러 잡 테스트
    ├── test_bq_graph.py            # [Phase 10 완료] BigQuery 지식 그래프 직렬화·GQL 분석 테스트
    ├── test_phase11_verification.py # [Phase 11 완료] 세무팩 이력·클라우드 단방향·법인/개인·선택지 전수 테스트
    └── test_merchant_agent.py      # [Phase 12 완료] 상호명 AI 분류 에이전트·Search Grounding·승인큐 전수 테스트
```

---

## 5. 하네스 엔지니어링 완료 기준 (Definition of Done)

각 Phase(또는 세부 기능 단위)는 다음 조건을 모두 충족해야만 완료(`DONE`)로 판정합니다.

1. **기능 및 테스트 동시 구현**: `src/sololedger/` 내 모듈 추가·변경 시 반드시 대응하는 `tests/test_*.py` 테스트 케이스를 함께 작성합니다.
2. **하네스 4단계 검증 통과 (`PASSED`)**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 verify
   ```
   - `compileall` (구문 오류 0건)
   - `ruff check src tests` (정적 분석 경고/오류 0건)
   - `schema_integrity` (SQLite DDL 및 시드 무결성 통과)
   - `pytest` (전체 테스트 스위트 100% 통과)
3. **변경 로그 기록 및 원격 저장소 즉시 푸시**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/harness.ps1 commit-push -Message "구현 요약" -Category "feat"
   ```
   - `CHANGELOG.md`, `CLAUDE.md`, `logs/dev_changes.jsonl` 3곳에 변경 이력이 자동 동기화되고 `https://github.com/kiyoubeo/solo-ledger.git` (`main`)에 푸시 완료되어야 합니다.
