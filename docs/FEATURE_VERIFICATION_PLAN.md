# SoloLedger 기능 검증 계획서 · 체크리스트 · 선택지 전수 테스트 및 회귀 방지 명세

> **기준 버전**: `v1.8.0` (Phase 11 ~ Phase 12)
> **연동 검증기**: `src/sololedger/plan_verifier.py` (`verify_feature_verification_checklist`) · `scripts/harness.ps1 verify`
> **적용 범위**: 세무사 제출용 ZIP·CSV 개별/이력 다운로드, 클라우드 본프로그램 & PC 디버깅 단방향 동기화, 법인('디자인도하다')·개인('이스케이프디') 분리 페이지 관리, 취소·환불 카드 내역('- 금액') 5단계 자동 매칭·상계 처리, 상호명 기반 세무회계 분류 에이전트 3단계 고도화, 전 기능 진행사항·완료 메시지 표시, 선택지 전수 검증 및 기존 기능 비회귀 보장

---

## 1. 기능 검증 계획 및 체크리스트

아래 체크리스트의 모든 항목은 `[x]` 상태여야 하며, 각 항목에 매핑된 자동화 테스트 함수(`tests/test_*.py::test_*`)가 실제 테스트 스위트 AST에 존재하고 `pytest`를 통과해야 하네스 검증(`[1/6] plan_review` 및 `[6/6] pytest`)이 `PASSED`로 판정됩니다.

### 1.1 세무사 제출용 ZIP + CSV 개별 다운로드 및 이전 생성 이력 재다운로드
- [x] **[CHK-EXP-01]** 세무사 제출용 패키지(`POST /api/v1/exports/tax-pack`) 생성 시 고유 회차(`export_id`), 개별 다운로드 URL(`zip`, `csv`, `excluded_csv`), 생성 시각이 `tax_export_history` 테이블과 스토리지에 영속 기록되는지 검증 (`tests/test_phase11_verification.py::test_tax_pack_separate_downloads_and_history_redownload`)
- [x] **[CHK-EXP-02]** 생성 직후 **세무증빙 ZIP**과 **기장원장 CSV**(및 경비제외 건 존재 시 **경비제외 CSV**)를 각각 별도 엔드포인트로 개별 다운로드할 수 있고 파일 포맷·인코딩(`utf-8-sig`)·무결성이 정상인지 검증 (`tests/test_phase11_verification.py::test_tax_pack_separate_downloads_and_history_redownload`)
- [x] **[CHK-EXP-03]** 동일 귀속연월 또는 복수 귀속연월에 대해 여러 번 생성한 뒤에도 `GET /api/v1/exports/tax-pack/history`로 전체 이전 생성 목록을 조회하고, 과거 회차(`export_id`)의 ZIP·CSV·경비제외 CSV를 각각 다시 다운로드할 수 있는지 검증 (`tests/test_phase11_verification.py::test_tax_pack_separate_downloads_and_history_redownload`)
- [x] **[CHK-EXP-04]** 기존에 생성되어 있던 레거시 출력 파일(`exports/SoloLedger_세무증빙_YYYYMM.zip`) 및 클라우드(GCS) 콜드스타트 환경에서도 이전 생성분 조회 및 재다운로드가 정상 동작하는지 검증 (`tests/test_phase11_verification.py::test_legacy_and_gcs_cold_start_export_history_recovery`)

### 1.2 클라우드 본프로그램 운영 · PC 디버깅 전용 전환 및 단방향(Cloud → PC) 동기화
- [x] **[CHK-CLD-01]** `SOLOLEDGER_CLOUD_MODE=true`일 때 `runtime_role="cloud_main"`(클라우드 본프로그램), `SOLOLEDGER_CLOUD_MODE=false`일 때 `runtime_role="pc_debug"`(PC 디버깅 모드)로 구분되어 대시보드 배지·모달·데스크톱 창 제목에 명확히 반영되는지 검증 (`tests/test_phase11_verification.py::test_runtime_role_cloud_main_vs_pc_debug_modes`)
- [x] **[CHK-CLD-02]** **클라우드에서 PC 데이터 동기화 수신 원천 차단**: 클라우드 본프로그램에서 `POST /api/v1/cloud/sync/apply-snapshot` 호출 시 `403 Forbidden`으로 차단되며, PC에서도 `POST /api/v1/cloud/sync/push` 및 `push_local_snapshot_to_cloud` 호출이 `403 Forbidden` / `PermissionError`로 원천 차단되는지 검증 (`tests/test_phase11_verification.py::test_cloud_blocks_pc_data_push_and_allows_pc_pull_all_scopes`)
- [x] **[CHK-CLD-03]** **PC 디버깅 버전에서 클라우드 데이터 단방향 동기화(Cloud → PC)**: PC에서 `POST /api/v1/cloud/sync/pull` 실행 시 로컬 안전 백업(`pre_sync_*.db`)을 먼저 생성한 뒤 클라우드 본프로그램 데이터를 가져와 정상 반영하는지 검증 (`tests/test_phase11_verification.py::test_cloud_blocks_pc_data_push_and_allows_pc_pull_all_scopes`)

### 1.3 법인회사('디자인도하다') 및 개인회사('이스케이프디') 분리 페이지 관리
- [x] **[CHK-CMP-01]** 법인회사 **'디자인도하다'**(`/dashboard/corporate`, `/corporate`, 기본 `/dashboard`)와 개인회사 **'이스케이프디'**(`/dashboard/personal`, `/personal`, `?company=personal`)가 각각 독립된 전용 페이지와 회사 전환 네비게이션 바로 렌더링되는지 검증 (`tests/test_phase11_verification.py::test_company_pages_and_complete_data_isolation`)
- [x] **[CHK-CMP-02]** 법인('디자인도하다')과 개인('이스케이프디')의 원장 DB, 영수증 아카이브, 카드 등록 정책, 이메일 설정, 차량 한도, 세무 패키지 생성 이력이 100% 물리적·논리적으로 격리되어 상호 간섭이나 데이터 혼입이 발생하지 않는지 검증 (`tests/test_phase11_verification.py::test_company_pages_and_complete_data_isolation`)
- [x] **[CHK-CMP-03]** 개인사업자('이스케이프디') 전용 용어(`개인회사: 이스케이프디`, `사업용카드`, `개인사업 필요경비`, `가사경비/인출금`)와 법인사업자('디자인도하다') 전용 용어(`법인회사: 디자인도하다`, `법인카드`, `법인 인정 경비`, `가지급금/사적사용`)가 각 페이지에 맞게 표시되는지 검증 (`tests/test_phase11_verification.py::test_company_pages_and_complete_data_isolation`)
- [x] **[CHK-CMP-04]** `GET /api/v1/companies` 엔드포인트가 두 회사(`디자인도하다`, `이스케이프디`)의 메타데이터·전표 건수·인정 경비 합계·전용 URL을 정확히 반환하는지 검증 (`tests/test_phase11_verification.py::test_company_pages_and_complete_data_isolation`)

### 1.4 모든 실행 기능의 진행사항(Progress) 및 완료 메시지(Completion Feedback) 표시
- [x] **[CHK-PRG-01]** 대시보드 내 모든 실행 기능(전표·영수증·이메일 업로드, 세무사 ZIP+CSV 생성, 개별/이력 파일 다운로드, 스마트 자동분류, 취소내역(-금액) 자동처리, 전자 매출전표 생성, USB 문자 가져오기, NAS 백업, 전표 단건/일괄 저장·경비제외·삭제, 거래명세서 저장, 클라우드→PC 동기화, 세무감사·상태그래프·BigQuery·엔지니어링 그래프 점검)이 실행 중 진행 상태(`⏳` 로딩/진행률)와 완료 후 결과 요약 메시지(`✅` 완료 / `❌` 실패 안내)를 표시하는지 검증 (`tests/test_phase11_verification.py::test_all_dashboard_actions_expose_progress_and_completion_feedback`)
- [x] **[CHK-PRG-02]** 실제 Headless Chromium 브라우저에서 기능 실행 시 로딩 중 중복 클릭 잠금·진행사항 표시 후 완료 메시지와 다운로드/확인 버튼이 정상 동작하는지 검증 (`tests/test_phase11_verification.py::test_headless_chromium_company_switch_progress_and_export_download`)

### 1.5 선택지 전수 테스트 및 기존 기능 비회귀(Non-Regression) 검증
- [x] **[CHK-OPT-01]** 다중 선택지가 존재하는 모든 파라미터(회사 구분, 다운로드 파일 유형, 생성 감사 옵션 조합, 클라우드 동기화 범위/설정 포함 여부, 기간·분기·계정 필터 선택지)에 대해 `parametrize` 전수 테스트를 수행하여 모든 선택지가 오류 없이 동작하는지 검증 (`tests/test_phase11_verification.py::test_exhaustive_option_matrix_across_all_choices`)
- [x] **[CHK-TAX-01]** 다빈도 방문 식음료 상호(스페셜티 카페·베이커리·한식·일식·중식·베트남·버거), 마트/복합몰 입점 식음료 매장 가드, 역/파크 지점명 오분류 방지 가드 및 복합품목 마트·PG 미분류(`999`) 경계 조건이 `parametrize` 전수 테스트를 통과하고 일괄 재분류(`reapply_tax_rules_to_ledger`) 시 정상 반영되는지 검증 (`tests/test_tax_engine.py::test_frequent_fnb_merchants_and_tenant_guards_parametrized`)
- [x] **[CHK-TAX-02]** 약국·병원·의원·한의원·치과 및 각 진료과목(카드전표 절삭 상호·홈택스 보건업/약국 업종·면세 의료기관 포함) 거래가 법인('디자인도하다')·개인('이스케이프디') 양쪽에서 즉시 `900 경비제외`(`NON_DEDUCTIBLE`, `PERSONAL_USE`)로 자동 분류·재분류되고, 병원 입점 식음료·편의점(`뚜레쥬르 건국대병원` 등 → `811`)·병원 주차장(`822`)·동음이의 일반상호(`999`)는 오분류되지 않는지 `parametrize` 전수 테스트로 검증 (`tests/test_tax_engine.py::test_medical_pharmacy_auto_exclusion_and_hospital_tenant_guards_parametrized`)
- [x] **[CHK-REG-01]** 신규 기능 추가 후에도 Phase 1 ~ Phase 10 기존 핵심 파이프라인(SMS·푸시 웹훅, 텔레그램 봇, Vision OCR, 국세청 캐시, 홈택스 CSV 3단계 대사, 승용차 1,500만 원 한도, Ctrl+F 뷰포트 검색, 엑셀식 상단 행 고정, 상태그래프·병렬 세무감사, BigQuery 지식그래프)이 100% 회귀 없이 동작하는지 검증 (`tests/test_e2e_lifecycle.py::test_full_sololedger_lifecycle_e2e`)
- [x] **[CHK-REG-02]** 하네스 검증기(`plan_verifier.py`)가 본 체크리스트 문서의 미완료 항목(`[ ]`), 누락된 테스트 함수 참조, 선택지 테스트 누락을 자동 탐지·차단하는지 검증 (`tests/test_phase11_verification.py::test_checklist_verifier_rule_detects_unchecked_or_missing_test`)

### 1.6 취소·환불 카드 내역('- 금액') 자동 매칭 및 상계 처리
- [x] **[CHK-CAN-01]** 음수(`- 금액`) 취소·환불 카드 내역에 대해 5단계 매칭(승인번호 일치 · 1:1 전액취소 상계 · 다건 분할취소 합산 매칭 · 부분취소 차감 · 이전기간 단독취소 폴백)이 정확히 동작하고, 원거래 변경 시 연결된 취소 전표도 자동 동기화되며 사전 세무감사를 통과하는지 검증 (`tests/test_reconciler.py::test_auto_process_negative_cancellations_all_five_tiers_and_live_sync`)
- [x] **[CHK-CAN-02]** `POST /api/v1/transactions/auto-process-cancellations` 엔드포인트의 모든 선택지(`company` × `unmatched_fallback_policy`: `auto_offset`/`exclude_900`/`matched_only` × `year_month`: `None`/`ALL`/`YYYYMM` 및 잘못된 입력 `400` 차단)와 실시간 SMS·푸시 승인취소 웹훅 및 클라우드 기동 자동 정리가 `parametrize` 전수 테스트를 통과하는지 검증 (`tests/test_phase11_verification.py::test_negative_cancellation_auto_processing_option_matrix_and_webhooks`)
- [x] **[CHK-CAN-03]** 홈택스 CSV·카드사 명세서 임포트(`import_and_reconcile_hometax_csv` / `ingest_scraped_payload`) 및 스마트 자동분류(`reapply_tax_rules_to_ledger`) 실행 시 `- 금액` 취소 내역이 미분류(`999`)에 남지 않고 즉시 자동 상계되는지 검증 (`tests/test_reconciler.py::test_auto_process_negative_cancellations_all_five_tiers_and_live_sync`)

### 1.7 모바일 전용 앱(iOS 홈화면 설치형 PWA `/mobile` · Android 네이티브 APK) 및 카메라 영수증 촬영·수동 연결
- [x] **[CHK-MOB-01]** iOS Safari 홈화면 설치형 풀스크린 전용 앱(`/mobile`, `/mobile/corporate`, `/mobile/personal`, `/manifest.json`, `/sw.js`, `/mobile-icon.png`, `/mobile-icon.svg`)이 법인('디자인도하다')·개인('이스케이프디') 전환, 후면 카메라 직행 촬영(`capture="environment"`), 클라이언트 이미지 리사이즈·압축, 진행/완료/오류 피드백 및 인증 잠금 셸을 정상 제공하는지 검증 (`tests/test_mobile_api.py::test_ios_standalone_pwa_shell_manifest_icons_and_company_routes`)
- [x] **[CHK-MOB-02]** 휴대폰 영수증 파일의 매직바이트 기반 포맷 자동 판별(`JPEG`, `PNG`, `WEBP`, `GIF`, `HEIC`, `PDF`)과 카드 뒷 4자리 추출(`card_last4`), Vision OCR `mime_type` 전달 및 증빙 파일 조회 응답 헤더가 전 포맷 선택지에 대해 정확히 동작하는지 검증 (`tests/test_mobile_api.py::test_receipt_magic_mime_detection_vision_forwarding_and_file_serving`)
- [x] **[CHK-MOB-03]** Gemini OCR 키 미설정 또는 Vision API 일시 오류(`503`) 시 **원장에 `0원` 가짜 전표를 생성하지 않고** 원본 사진을 보류 보관(`PENDING_MANUAL_LINK`)한 뒤, `POST /api/v1/receipts/{receipt_id}/link`의 두 연결 모드(`MANUAL_NEW` 직접 입력 / `EXISTING_TX` 기존 전표 연결)와 법인·개인 격리가 전수 통과하는지 검증 (`tests/test_mobile_api.py::test_zero_krw_dummy_prevention_and_pending_receipt_linking_matrix`, `tests/test_mobile_api.py::test_vision_api_http_failure_gracefully_archives_photo_without_500`)
- [x] **[CHK-MOB-04]** 한국 Google Play 프로텍트 금융사기 방지 정책에 의해 웹 브라우저 다운로드 APK가 강제 차단되지 않도록 `AndroidManifest.xml`에서 고위험 민감 권한(`BIND_NOTIFICATION_LISTENER_SERVICE`, `BIND_ACCESSIBILITY_SERVICE`, `RECEIVE_SMS`, `READ_SMS`)이 완전히 제거되었는지 자동 검증 (`tests/test_mobile_api.py::test_android_manifest_play_protect_fraud_policy_compliance`)

### 1.8 상호명 기반 세무회계 분류 에이전트 3단계 고도화 (Phase 12)
- [x] **[CHK-AGT-01]** **1단계(업태·종목 영속 보존 & 절삭·정규화 학습 전파)**: 무변형 가산 테이블 `merchant_tax_profiles`에 홈택스 `업태`·`종목`이 영속 저장되어 인자 없는 재분류(`reapply_tax_rules_to_ledger`) 시 복원되고, 절삭 공단 상호(`서울특별시영등포구시`)·항공사 고유명(`진에어` 등)·관공서·키오스크 서브-PG 가드 및 전각/반각·법인격 변형 코어 상호 전파(공유 PG 사업자번호 오염 방지 포함)가 정확히 동작하는지 검증 (`tests/test_merchant_agent.py::test_stage1_truncation_guards_airlines_gov_and_sub_pg_parametrized`, `tests/test_merchant_agent.py::test_stage1_persisted_hometax_industry_and_normalized_core_propagation`)
- [x] **[CHK-AGT-02]** **2단계(Search Grounding 업종 추론 & 회사별 맥락·`900` 안전 가드)**: Gemini `google_search` Grounding 요청·출처 추출, `400`/`503` 장애 시 비-Grounding·오프라인 휴리스틱 순차 폴백, 법인('디자인도하다')·개인('이스케이프디') 도메인 맥락 분리 및 `900 경비제외`·`813 접대비` 자동확정 원천 차단(`HOUSEHOLD_EXPENSE_CONFIRMATION_900` 인터럽트)이 전 선택지에 대해 통과하는지 검증 (`tests/test_merchant_agent.py::test_stage2_search_grounding_fallback_and_company_context_parametrized`, `tests/test_merchant_agent.py::test_stage2_workflow_graph_900_safety_guard_and_unknown_merchant_interrupt`)
- [x] **[CHK-AGT-03]** **3단계(가맹점 클러스터 배치 분류 & 승인 큐 전수 옵션)**: `POST /api/v1/workflows/merchants/batch-classify`(`auto_high_confidence` / `queue_only` / `deterministic_only`), `GET /api/v1/workflows/merchants/queue`(`ALL` / `PENDING_REVIEW` / `AUTO_APPLIED` / `APPROVED` / `DISMISSED` / `UNANALYZED`), `POST /api/v1/workflows/merchants/review`(`approve` / `exclude_900` / `dismiss`) 및 법인·개인 격리가 `parametrize` 전수 테스트를 통과하는지 검증 (`tests/test_merchant_agent.py::test_stage3_batch_classify_and_review_queue_option_matrix`)
- [x] **[CHK-AGT-04]** **대시보드 승인 큐 모달 & 입력 검증 가드**: 잘못된 옵션·`813` 참석자 누락 승인 시 `400` 차단, 미인증 요청 `401` 차단 및 법인·개인 대시보드의 `🤖 상호명 AI 분류 · 승인큐` 모달·진행(`⏳`)/완료(`✅`) 피드백 핸들러 노출을 검증 (`tests/test_merchant_agent.py::test_stage3_invalid_options_validation_and_dashboard_modal_contract`)

---

## 2. 선택지(Option) 전수 테스트 매트릭스

선택지가 있는 모든 기능은 특정 기본값 1개만 테스트하지 않고 **가능한 모든 선택지 조합**을 테스트합니다.

| 구분 | 기능 / 파라미터 | 전체 선택지 목록 (All Options) | 검증 테스트 |
| :--- | :--- | :--- | :--- |
| **회사 선택** | `company` (페이지·헤더·쿼리) | `corporate` (`디자인도하다`), `personal` (`이스케이프디`), 미지정 기본값(`corporate`), 잘못된 값(`400` 차단) | `test_company_pages_and_complete_data_isolation`, `test_exhaustive_option_matrix_across_all_choices` |
| **세무팩 다운로드** | `file_type` (신규 및 이전 이력) | `zip` (세무증빙 압축본), `csv` (기장원장), `excluded_csv` (경비제외 정산서), 미존재 유형/회차(`400`/`404`) | `test_tax_pack_separate_downloads_and_history_redownload`, `test_exhaustive_option_matrix_across_all_choices` |
| **세무팩 생성 옵션** | `force_reexport` × `run_pre_audit` × `strict_audit` | `(False, True, False)`, `(True, True, False)`, `(True, False, False)`, `(True, True, True)` 통과 및 오류 차단(`409`) | `test_exhaustive_option_matrix_across_all_choices` |
| **실행 환경 역할** | `SOLOLEDGER_CLOUD_MODE` | `true` (`cloud_main` 본프로그램), `false` (`pc_debug` 디버깅 모드) | `test_runtime_role_cloud_main_vs_pc_debug_modes` |
| **동기화 방향** | 동기화 엔드포인트 | `Cloud → PC` (`pull`: 허용 + 안전백업), `PC → Cloud` (`push` 및 Cloud `apply-snapshot`: `403` 차단) | `test_cloud_blocks_pc_data_push_and_allows_pc_pull_all_scopes` |
| **PC 동기화 범위** | `company_scope` × `sync_configs` | `corporate`, `personal`, `all`, `current` × `sync_configs=True/False` | `test_cloud_blocks_pc_data_push_and_allows_pc_pull_all_scopes` |
| **조회 필터 선택지** | 분기·월·카드·계정과목 | `Q1`~`Q4`, `ALL`/개별월, 카드 `ALL`/개별카드, 계정 `ALL` 및 `501`·`511`·`811`·`812`·`813`·`821`·`822`·`826`·`830`·`831`·`212`·`900`·`999` | `test_exhaustive_option_matrix_across_all_choices` |
| **식음료 자동분류·가드** | 가맹점 유형 × 입점/지점 가드 × 경계 조건 | 다빈도 식음료 상호(`811`), 마트·몰 입점 식음료 매장(`811`), 역·파크 지점명 가드(`811`), 복합품목 마트·PG·동음이의 경계(`999`) | `test_frequent_fnb_merchants_and_tenant_guards_parametrized` |
| **약국·병원 경비제외·가드** | `company` × 의료/약국 유형 × 입점/경계 가드 | `corporate`·`personal` × 약국·종합/단과병원·의원·한의원·치과·절삭상호·홈택스 업종(`900`), 병원 입점 카페·베이커리·편의점(`811`), 병원 주차장(`822`), 장례식장·동음이의 일반상호(`999`) | `test_medical_pharmacy_auto_exclusion_and_hospital_tenant_guards_parametrized` |
| **취소내역(-금액) 자동처리** | `unmatched_fallback_policy` × `year_month` × `company` | `auto_offset`, `exclude_900`, `matched_only`, 잘못된 정책(`400`) × `None`, `ALL`, `YYYYMM`, 잘못된 연월(`400`) × `corporate`, `personal` | `test_negative_cancellation_auto_processing_option_matrix_and_webhooks`, `test_auto_process_negative_cancellations_all_five_tiers_and_live_sync` |
| **모바일 전용 앱 라우트** | `company` × `route_path` | `corporate` (`/mobile`, `/mobile/corporate`), `personal` (`/mobile/personal`, `/mobile?company=personal`) | `test_ios_standalone_pwa_shell_manifest_icons_and_company_routes` |
| **모바일 영수증 포맷(MIME)** | `magic_bytes` × `file_name` | `image/jpeg`, `image/png`, `image/webp`, `image/gif`, `image/heic` (iPhone 기본), `application/pdf` | `test_receipt_magic_mime_detection_vision_forwarding_and_file_serving` |
| **보류 영수증 수동 확정** | `company` × `link_mode` | `corporate`, `personal` × `MANUAL_NEW` (직접 금액·상호 입력), `EXISTING_TX` (기존 전표 첨부), 잘못된 금액(`0원` → `400`), 미존재 ID(`404`) | `test_zero_krw_dummy_prevention_and_pending_receipt_linking_matrix` |
| **상호명 AI 배치 분류** | `company` × `apply_policy` × `use_search_grounding` | `corporate`, `personal` × `auto_high_confidence`, `queue_only`, `deterministic_only`, 잘못된 값(`400`) × `True`, `False`, `400`/`503` 폴백 | `test_stage2_search_grounding_fallback_and_company_context_parametrized`, `test_stage3_batch_classify_and_review_queue_option_matrix` |
| **가맹점 승인 큐 조회·검토** | `status_filter` × `action` | `ALL`, `PENDING_REVIEW`, `AUTO_APPLIED`, `APPROVED`, `DISMISSED`, `UNANALYZED`, 잘못된 값(`400`) × `approve`, `exclude_900`, `dismiss`, `813` 참석자 누락(`400`) | `test_stage3_batch_classify_and_review_queue_option_matrix`, `test_stage3_invalid_options_validation_and_dashboard_modal_contract` |

---

## 3. 기존 기능 회귀 방지(Non-Regression) 대안책

새 기능이 추가될 때 기존에 정상 동작하던 기능이 깨지는 문제를 원천 방지하기 위해 다음 **5중 비회귀 아키텍처 대안책**을 적용합니다.

1. **기본 컨텍스트 하위 호환성 보장 (`Default Corporate Context`)**:
   - 기존 API 클라이언트, 모바일 앱(`.apk`), 카드 SMS/푸시 웹훅, 텔레그램 봇, CLI 및 기존 Phase 1~10 테스트 코드가 별도 `company` 파라미터 없이 호출하더라도 항상 기본값 `corporate`(`디자인도하다`, `sololedger_prod.db`, `archive/`, GCS `sololedger/`)로 매핑되어 **기존 API 계약과 동작이 100% 그대로 유지**됩니다.
2. **코어 테이블 스키마 불변 + 물리적 워크스페이스 분리 (`Zero-Mutation Multi-Tenant Isolation`)**:
   - 기존 5대 코어 테이블(`merchants`, `card_transactions`, `receipt_ocr_metadata`, `tax_classification_rules`, `workflow_checkpoints`)의 컬럼·외래키·유니크 제약을 변형하지 않고, `contextvars` 기반 워크스페이스 라우팅으로 법인(`sololedger_prod.db` / `archive/`)과 개인(`sololedger_personal.db` / `archive_personal/`)을 물리적으로 분리합니다. 이로써 기존 SQL 쿼리 회귀 위험과 회사 간 데이터 오염 가능성을 동시에 제거합니다.
3. **가산적(Additive) 스키마 및 다운로드 확장**:
   - 세무 패키지 이력 관리용 `tax_export_history` 테이블은 `CREATE TABLE IF NOT EXISTS`로 가산 추가되며, 기존 `exports/SoloLedger_세무증빙_{YYYYMM}.zip` 및 `SoloLedger_기장원장_{YYYYMM}.csv` 경로·파일명 규칙을 그대로 유지한 채 `exports/history/` 스냅샷을 병행 보관합니다.
4. **기존 UI DOM 계약 보존 + 공통 진행/완료 피드백 레이어 확장**:
   - 기존 대시보드의 상단 행 고정(`section-sticky-bar` 4개 섹션), `Ctrl+F` 뷰포트 검색바, 다중 업로드 모달(`#upload-status-modal-backdrop`)의 DOM ID·클래스 계약을 그대로 유지하면서, 비업로드 기능들도 동일한 진행/완료 모달 및 상태 배너 프로토콜을 재사용하도록 통합합니다.
5. **하네스 6단계 자동 회귀 차단 게이트 (`scripts/harness.ps1 verify`)**:
   - 코드 변경 시마다 Phase 1~11 전체 테스트 스위트를 전수 실행하고, `plan_verifier.py`가 체크리스트 완료 여부·참조 테스트 존재 여부·라우트 등록 정합성을 자동 검사하여 단 1건의 회귀라도 발생하면 커밋·푸시를 즉시 차단합니다.

---

## 4. 하네스 자동 검토 룰 명세

`src/sololedger/plan_verifier.py`의 `verify_feature_verification_checklist()` 함수는 `scripts/harness.ps1 review-plan` 및 `scripts/harness.ps1 verify` 실행 시 다음 규칙을 강제 검증합니다:

1. `docs/FEATURE_VERIFICATION_PLAN.md` 파일이 존재하고 필수 4개 섹션 제목을 모두 포함해야 합니다.
2. 미완료 체크박스(`- [ ]`)가 0건이어야 하며, 완료된 체크박스(`- [x]`)가 최소 15개 이상 존재해야 합니다.
3. 각 체크리스트 항목에 명시된 `tests/test_*.py::test_*` 참조 경로의 파일과 테스트 함수가 실제 `tests/` 디렉토리 내 Python AST에 모두 존재해야 합니다.
4. 선택지 전수 검증을 위해 `@pytest.mark.parametrize` 데코레이터가 적용된 테스트 함수가 `tests/test_phase11_verification.py` 내에 존재해야 합니다.
5. Phase 1 ~ Phase 11에 매핑된 모든 기존 회귀 테스트 파일(`PHASE_TEST_MAPPING`)이 누락 없이 존재해야 합니다.
