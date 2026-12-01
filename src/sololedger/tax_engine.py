"""Automated tax classification rule engine and VAT calculation logic."""

import re
import sqlite3
import unicodedata
from typing import Any, Dict, Optional, Tuple

from sololedger.merchant_service import ACCOUNT_CODE_NAMES


def _normalize_merchant_text(text: Optional[str]) -> str:
    """Normalize full-width Latin/digits/punctuation (e.g. '카카오Ｔ일반택시＿０') to NFKC."""
    return unicodedata.normalize("NFKC", text or "").strip()


_CORP_ENTITY_TOKEN_RE = re.compile(
    r"\(\s*주\s*\)|㈜|주식회사|\(\s*유\s*\)|유한책임회사|유한회사|사단법인|재단법인|"
    r"\s+주식회$|\s+주식$|\s+유한회$",
    re.IGNORECASE,
)
_UNCLOSED_TRAILING_PAREN_RE = re.compile(r"\([^)]*$")
_NON_CORE_SEP_RE = re.compile(r"[\s\u3000\-_()\[\].,/&·'\"`]+")


def normalize_core_merchant_name(merchant_name: Optional[str]) -> str:
    """Normalize merchant text to a canonical core key stripping legal suffixes & fullwidth noise.

    Examples:
      - '（주）오아시스' / '(주)오아시스' / '주식회사 오아시스' -> '오아시스'
      - '대원할인마트 주식회' / '대원할인마트 주식회사' -> '대원할인마트'
      - '(주) 씨앤에스자산관리' -> '씨앤에스자산관리'
    """
    norm = _normalize_merchant_text(merchant_name)
    if not norm or norm == "미상가맹점":
        return ""
    stripped = _CORP_ENTITY_TOKEN_RE.sub(" ", norm)
    stripped = _UNCLOSED_TRAILING_PAREN_RE.sub(" ", stripped)
    core = _NON_CORE_SEP_RE.sub("", stripped).lower()
    return core


def build_merchant_cluster_key(
    merchant_name: Optional[str],
    biz_reg_no: Optional[str] = None,
) -> str:
    """Build a stable merchant cluster key safe against shared PG gateway business numbers."""
    core = normalize_core_merchant_name(merchant_name)
    clean_biz = re.sub(r"\D", "", str(biz_reg_no or ""))
    if core and not core.isdigit():
        return f"CORENAME:{core[:96]}"
    if len(clean_biz) == 10:
        return f"BIZ:{clean_biz}"
    fallback = _NON_CORE_SEP_RE.sub("", _normalize_merchant_text(merchant_name)).lower()
    return f"CORENAME:{(fallback or 'unknown')[:96]}"


def upsert_merchant_industry_profile(
    cursor: sqlite3.Cursor,
    merchant_name: Optional[str],
    biz_reg_no: Optional[str] = None,
    biz_category: Optional[str] = None,
    biz_item: Optional[str] = None,
) -> Optional[str]:
    """Persist Hometax 업태 (biz_category) and 종목/업종 (biz_item) into merchant_tax_profiles."""
    cat = (biz_category or "").strip() or None
    item = (biz_item or "").strip() or None
    if not cat and not item:
        return None

    m_disp = _normalize_merchant_text(merchant_name) or "미상가맹점"
    core = normalize_core_merchant_name(m_disp) or m_disp[:80].lower()
    clean_biz = re.sub(r"\D", "", str(biz_reg_no or ""))
    resolved_biz = clean_biz if len(clean_biz) == 10 else None
    cluster_key = build_merchant_cluster_key(m_disp, resolved_biz)

    try:
        cursor.execute(
            """
            INSERT INTO merchant_tax_profiles (
                cluster_key, biz_reg_no, canonical_merchant_name, normalized_core_name,
                biz_category, biz_item, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(cluster_key) DO UPDATE SET
                biz_reg_no = COALESCE(excluded.biz_reg_no, merchant_tax_profiles.biz_reg_no),
                canonical_merchant_name = CASE
                    WHEN LENGTH(excluded.canonical_merchant_name)
                       > LENGTH(merchant_tax_profiles.canonical_merchant_name)
                    THEN excluded.canonical_merchant_name
                    ELSE merchant_tax_profiles.canonical_merchant_name
                END,
                biz_category = COALESCE(excluded.biz_category, merchant_tax_profiles.biz_category),
                biz_item = COALESCE(excluded.biz_item, merchant_tax_profiles.biz_item),
                updated_at = CURRENT_TIMESTAMP
            """,
            (cluster_key, resolved_biz, m_disp[:100], core[:100], cat, item),
        )
    except sqlite3.OperationalError:
        return None
    return cluster_key


def lookup_merchant_industry_profile(
    cursor: sqlite3.Cursor,
    merchant_name: Optional[str],
    biz_reg_no: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Retrieve persisted (biz_category, biz_item) from merchant_tax_profiles if available."""
    cluster_key = build_merchant_cluster_key(merchant_name, biz_reg_no)
    clean_biz = re.sub(r"\D", "", str(biz_reg_no or ""))
    try:
        cursor.execute(
            "SELECT biz_category, biz_item FROM merchant_tax_profiles WHERE cluster_key = ?",
            (cluster_key,),
        )
        row = cursor.fetchone()
        if row and (row[0] or row[1]):
            return row[0], row[1]

        core = normalize_core_merchant_name(merchant_name)
        if core:
            cursor.execute(
                """
                SELECT biz_category, biz_item
                FROM merchant_tax_profiles
                WHERE normalized_core_name = ?
                  AND (biz_category IS NOT NULL OR biz_item IS NOT NULL)
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (core,),
            )
            row = cursor.fetchone()
            if row and (row[0] or row[1]):
                return row[0], row[1]

        if len(clean_biz) == 10 and not _PG_GATEWAY_GUARD_RE.search(
            _normalize_merchant_text(merchant_name)
        ):
            cursor.execute(
                """
                SELECT biz_category, biz_item, normalized_core_name
                FROM merchant_tax_profiles
                WHERE biz_reg_no = ?
                  AND (biz_category IS NOT NULL OR biz_item IS NOT NULL)
                ORDER BY updated_at DESC
                LIMIT 2
                """,
                (clean_biz,),
            )
            b_rows = cursor.fetchall()
            if len(b_rows) == 1:
                return b_rows[0][0], b_rows[0][1]
    except sqlite3.OperationalError:
        return None, None
    return None, None


def calculate_supply_and_vat(
    total_amount: int, vat_deduction_type: str = "DEDUCTIBLE"
) -> Tuple[int, int]:
    """Calculate supply_value and vat_amount from total KRW amount.

    For EXEMPT transactions, supply_value equals total_amount and vat_amount is 0.
    Otherwise, supply_value is round(total_amount / 1.1) and vat_amount is the remainder.
    """
    if vat_deduction_type == "EXEMPT":
        return total_amount, 0
    supply_value = int(round(total_amount / 1.1))
    vat_amount = total_amount - supply_value
    return supply_value, vat_amount


def _apply_cached_merchant_overrides(
    cursor: sqlite3.Cursor,
    base_result: Dict[str, Any],
    merchant_name: str,
    biz_reg_no: Optional[str] = None,
) -> Dict[str, Any]:
    """Enrich rule evaluation result with cached merchant tax status and default account."""
    row = None
    if biz_reg_no:
        clean_no = biz_reg_no.replace("-", "").strip()
        cursor.execute("SELECT * FROM merchants WHERE biz_reg_no = ?", (clean_no,))
        row = cursor.fetchone()
    if row is None and merchant_name:
        cursor.execute(
            "SELECT * FROM merchants WHERE merchant_name = ? ORDER BY nts_verified_at DESC LIMIT 1",
            (merchant_name,),
        )
        row = cursor.fetchone()

    if row is None:
        return base_result

    result = dict(base_result)
    if row["default_account_code"] and result["account_code"] == "999":
        code = row["default_account_code"]
        result["account_code"] = code
        result["account_name"] = ACCOUNT_CODE_NAMES.get(code, "지정계정")

    if row["is_pg_provider"]:
        result["require_memo_prompt"] = True

    tax_type = row["tax_type_code"]
    biz_status = row["biz_status"]
    if result["account_code"] == "900":
        result["vat_deduction_type"] = "NON_DEDUCTIBLE"
        result["non_deduct_reason"] = "PERSONAL_USE"
    elif tax_type == "EXEMPT":
        result["vat_deduction_type"] = "EXEMPT"
        result["non_deduct_reason"] = result["non_deduct_reason"] or "SIMPLIFIED_TAX"
    elif tax_type in ("SIMPLIFIED", "UNREGISTERED") or biz_status in ("SUSPENDED", "CLOSED"):
        result["vat_deduction_type"] = "NON_DEDUCTIBLE"
        result["non_deduct_reason"] = result["non_deduct_reason"] or "SIMPLIFIED_TAX"
    elif (
        result["account_code"] != "999"
        and tax_type == "GENERAL"
        and biz_status == "ACTIVE"
        and result["vat_deduction_type"] == "PENDING"
    ):
        result["vat_deduction_type"] = "DEDUCTIBLE"

    return result


_BUILTIN_MEDICAL_PHARMACY_RE = re.compile(
    r"(약국|병원|의료원|한의원|"
    r"(?<!심)(?<!평)(?<!대)(?<!국회)(?<!시)(?<!구)(?<!군)(?<!도)의원|"
    r"보건소|보건지소|산후조리원|건강검진센터|종합검진센터|검진센터|"
    r"정형외과|성형외과|신경외과|흉부외과|대장항문외과|유방외과|"
    r"이비인후과|피부과|산부인과|소아청소년과|소아과|"
    r"가정의학과|재활의학과|마취통증의학과|통증의학과|통증클리닉|"
    r"정신건강의학과|신경정신과|비뇨의학과|비뇨기과|영상의학과|진단검사의학과|핵의학과|"
    r"(?:이비인후|소아청소년|마취통증의학|정신건강의학|가정의학|재활의학|비뇨의학|영상의학)과?$|"
    r"(?<!김)(?<!참)(?<!멸)(?<!갈)(?<!꽁)치과(?:의원?|병원|클리닉|센터|\s|$|[(\uff08\d])|"
    r"(?<!국)(?<!시)(?<!실)(?<!사)(?<!구)(?<!안)내과(?:의원?|병원|클리닉|센터|\s|$|[(\uff08\d])|"
    r"(?<!보)(?<!방)(?<!대)(?<!현)(?<!초)안과(?:의원?|병원|클리닉|센터|\s|$|[(\uff08\d])|"
    r"(?<!실)(?<!야)(?<!해)(?<!교)(?<!시)(?<!장)(?<!과)외과(?:의원?|병원|클리닉|센터|\s|$|[(\uff08\d])|"
    r"(?:신경과|정신과)(?:의원?|병원|클리닉|센터|\s|$|[(\uff08\d]))",
    re.IGNORECASE,
)
_MEDICAL_TENANT_EXCLUSION_RE = re.compile(
    r"(주차|파킹|하이파킹|아마노|시설관리|도시관리|관리공단|"
    r"장례식장|장례예식|화원|꽃집|플라워|"
    r"구내식당|푸드코트|본죽|죽이야기|맥주|비어|호프)",
    re.IGNORECASE,
)


_BUILTIN_INSURANCE_RE = re.compile(
    r"(손해보험|생명보험|화재보험|보증보험|해상보험)",
    re.IGNORECASE,
)
_BUILTIN_TRAVEL_RE = re.compile(
    r"(항공|진에어|대한항공|아시아나|제주항공|티웨이|에어부산|에어서울|이스타항공|에어로케이|에어프레미아|"
    r"고속버스|시외버스|공항버스|시내버스|마을버스|광역버스|시티투어|"
    r"교통[\s\-_]*(?:버스|지하철|전철|택시)|대중교통|후불교통|"
    r"(?:^|\s)지하철\s*\d+건|도시철도|서울교통공사|부산교통공사|인천교통공사|"
    r"대구교통공사|광주교통공사|대전교통공사|신분당선|공항철도|"
    r"카카오T대리|대리운전|운송사업조합|해운조합|여객선|"
    r"한국철도공사|주식회사\s*에스알|"
    r"(?:개인|일반|법인|모범|고급)[\s_]*택시|"
    r"카카오\s*T?\s*(?:일반|블랙|벤티|모범|개인|법인)?[\s_]*택시|"
    r"티머니|이비카드|캐시비|마이비|이동의즐거움|로카모빌리티|"
    r"와이페이모어|놀유니버스|(?<!문구)야놀자|인터파크|하나투어|모두투어|아고다|트립닷컴|마이리얼트립)",
    re.IGNORECASE,
)
_BUILTIN_UNCERTAIN_ITEM_RE = re.compile(
    r"(엔에이치엔케이씨피|NHNKCP|한국정보통신|스마트로|케이에스넷|KSNET|나이스페이|\(주\)\s*다날|"
    r"유피소프트|비버웍스|비플페이|오더퀸|테이블매니저|메뉴잇|티오더|"
    r"쿠팡|네이버페이|네이버파이낸셜|알리익스프레스|이니시스|토스페이먼츠|카카오페이|카카오모빌리티|"
    r"PAYCO|페이코|스마일페이|십일번가|11번가|지마켓|옥션|무신사|"
    r"이마트(?!24)|홈플러스|롯데마트|롯데쇼핑|신세계|아울렛|애플아울렛|"
    r"코스트코|트레이더스|하나로마트|케이마트|휴마트|할인마트|홈마트|한화커넥트|현대백화점|"
    r"더현대서울|삼성전자판매|삼성닷컴|엠스토아|제로백|씨제이올리브영|올리브영|"
    r"이케아|IKEA|휴앤디|스마트홈|비에스케이코퍼레이션|빅바이트컴퍼니|딥스테이션|코레일유통|"
    r"착한정육점|정육점|청과\s*오보소|동화쌀|쌀직매장|슬기로운\s*농산생활|"
    r"주식회사\s*우리카드|서울특별시|예봄교회|주식회사\s*송핫)",
    re.IGNORECASE,
)
_MUNICIPAL_TRUNCATED_FACILITY_PATTERN = (
    r"(?:서울특별시|부산광역시|인천광역시|대구광역시|광주광역시|대전광역시|울산광역시)"
    r"\s*[가-힣]{1,5}(?:구|군)\s*(?:시설|도시|시)$"
)
_BUILTIN_VEHICLE_EXTRA_RE = re.compile(
    rf"(샤인에너비스|영원석유|삼성에너지|제트라인모터스|아마노코리아|"
    rf"시설관리공단|도시관리공단|관리공단|시설관리$|도시관리$|구도시$|단지\s*관리단|"
    rf"{_MUNICIPAL_TRUNCATED_FACILITY_PATTERN}|"
    rf"LPG충전소|전기차충전|수소충전|가스충전소)",
    re.IGNORECASE,
)
_BUILTIN_ENTERTAINMENT_RE = re.compile(
    r"(몽키뮤직타운|유흥주점|단란주점)",
    re.IGNORECASE,
)
_BUILTIN_SITE_MATERIAL_RE = re.compile(
    r"(다이소|아성다이소|던에드워드페인트|페인트|성심철물건재|철물|건재|유진홈센터|ACE\s*Hardware|하드웨어|"
    r"크린대장|목재|합판|석고보드|타일|벽지|장판|인테리어필름|시트지|타카|종합배관|배관자재)",
    re.IGNORECASE,
)
_BUILTIN_SITE_SUBCONTRACT_RE = re.compile(
    r"(개미중기|중기|크레인|사다리차|스카이차|지에스건설|럭키도배건축기술학원|도배.*학원|"
    r"건축기술|대신택배|경동택배|건영택배|화물운송|용달)",
    re.IGNORECASE,
)
_BUILTIN_SERVICE_FEE_RE = re.compile(
    r"(알림서비스|연회비|문자서비스|인증수수료|스카이라이프|케이티에이치|"
    r"HCN|우정사업본부|우체국|네이버플러스|와우\s*멤버십|와우멤버십|일상케어|안심케어|나이스_마이홈|"
    r"법원행정처|인터넷등기소|대법원|행정복지센터|주민센터|세무서|특허청|"
    r"(?<!시설관리)(?<!도시관리)(?:구청|군청|시청)$)",
    re.IGNORECASE,
)
_BUILTIN_RESTAURANT_RE = re.compile(
    r"(대게|횟집|해물|초밥|스시|식당|맛집|이마트24|GS25|지에스\(GS\)25|지에스25|롯데리아|카페인클럽|"
    r"바나프레소|돈까스|돈카츠|토스트|오리불고기|추어탕|삼계탕|잔치국수|"
    r"쿠팡이츠|지코바|떡볶이|엘리시안|KFC|꼬막|고칸|감자탕|김가네|바나타이거|소하계|아이스크림|은행골|호코|"
    r"골목집|밀촌손칼국수|칼국수|보쌈|부대찌개|김치찌개|왕갈비탕|곰탕|순대|깍두기|냉면|쌀국수|만두|쭈꾸미|"
    r"수육|낙지|닭갈비|대패|고등어|아웃백|파리바게트|파리바게뜨|르봉뺑|롯데지알에스|비케이알|"
    r"봉구비어|토모리|모리본|백일도|도톰|면곡당|청담이상|히자시|희돈애락|쿠시카츠|레트리|주휴소|"
    r"모던중식|에프지케이|백소정|빠빼루|전주옥|피맥하우스|프렌즈\s*앤\s*야드|페페|토곡팡|삼다진족|"
    r"아모르데이|봉샌드|온정|개미집|스트릿\s*스퀘어|"
    r"메머드|매머드|엔제리너스|커피빈|탐앤탐스|공차|쥬씨|블루보틀|아티제|테라로사|"
    r"쉐이크쉑|모스버거|버거킹|노브랜드버거|크라이치즈버거|써브웨이|퀴즈노스|"
    r"배스킨라빈스|던킨|설빙|크리스피크림|노티드|요아정|"
    r"식빵|베이킹스튜디오|베이커스|블랑제리|파티세리|도넛|크로와상|베이글|샌드위치|뻥튀기|"
    r"설렁탕|갈비탕|해장국|뼈탕|도가니탕|매운탕|알탕|대구탕|복국|미역국|순두부|청국장|된장찌개|샤브|"
    r"백반|밥상|한정식|기사식당|족발|불고기|돈부리|규동|텐동|카츠동|"
    r"막국수|메밀국수|비빔국수|콩국수|밀면|완당|교자|우동|라멘|소바|짬뽕|짜장|중화요리|마라탕|양꼬치|"
    r"타코|브런치|파스타|스테이크|이자카야|"
    r"옵션스페셜티|옵션\s*서초마제스타|팡뮤제|(?<![가-힣])밀도(?![가-힣])|아덴시그니처|아덴블랑제리|"
    r"아이러니아이보리|요우르|에디션덴마크|에슬로우|르빵프레|"
    r"오앤콩|도쿄이찌바|번패티번|서청미역|여의도진진|육수당|아방궁|호앙비엣|포시애틀|부베트|"
    r"광화문미진|원스타\s*올드패션드|사루쇼텐|(?<![가-힣])외백(?![가-힣])|행복밀|호야쿡스)",
    re.IGNORECASE,
)
_BUILTIN_TOLL_RE = re.compile(
    r"(터널/도로|유료도로|자동차세)",
    re.IGNORECASE,
)
_BUILTIN_BOOKSTORE_RE = re.compile(
    r"(교보문고|영풍문고|알라딘|예스24)",
    re.IGNORECASE,
)
_BUILTIN_STATIONERY_RE = re.compile(
    r"(오피스디포|알파문구|드림디포|문구야놀자|모닝글로리|링코)",
    re.IGNORECASE,
)
_BUILTIN_CAFE_PARK_GUARD_RE = re.compile(
    r"(커피|카페|컴포즈|메가엠지씨|메가커피|스타벅스|투썸|이디야|빽다방|더벤티|할리스|폴바셋|"
    r"메머드|매머드|엔제리너스|커피빈|탐앤탐스|공차|쥬씨|블루보틀|아티제|테라로사|바나프레소|"
    r"옵션스페셜티|팡뮤제|식빵|베이커스|설빙|던킨|배스킨라빈스|"
    r"파리바게|뚜레쥬르|베이커리|김밥|분식|치킨|피자|버거|쉐이크쉑|번패티번|"
    r"돈까스|돈카츠|국수|칼국수|쌀국수|호앙비엣|포시애틀|삼계탕|족발|보쌈|초밥|스시|우동|라멘|텐동|짬뽕|짜장)",
    re.IGNORECASE,
)
_BUILTIN_CVS_FOOD_BRANCH_GUARD_RE = re.compile(
    r"(커피|카페|컴포즈|메가엠지씨|메가커피|스타벅스|투썸|이디야|빽다방|더벤티|할리스|폴바셋|"
    r"메머드|매머드|엔제리너스|커피빈|탐앤탐스|공차|쥬씨|블루보틀|아티제|테라로사|바나프레소|"
    r"옵션스페셜티|팡뮤제|식빵|베이커스|설빙|던킨|배스킨라빈스|"
    r"파리바게|뚜레쥬르|베이커리|김밥|분식|치킨|피자|버거|쉐이크쉑|번패티번|"
    r"돈까스|돈카츠|국수|칼국수|쌀국수|호앙비엣|포시애틀|삼계탕|족발|보쌈|초밥|스시|우동|라멘|텐동|짬뽕|짜장|"
    r"씨유|CU|GS25|세븐일레븐|이마트24|미니스톱)",
    re.IGNORECASE,
)
_UNCERTAIN_FOOD_TENANT_GUARD_RE = re.compile(
    r"(커피|카페|프레소|바나프레소|컴포즈|메가엠지씨|메가커피|스타벅스|투썸|이디야|빽다방|더벤티|할리스|폴바셋|"
    r"메머드|매머드|엔제리너스|커피빈|탐앤탐스|공차|쥬씨|블루보틀|아티제|테라로사|"
    r"파스쿠찌|파리바게|뚜레쥬르|베이커리|성심당|도넛|던킨|배스킨라빈스|설빙|크리스피크림|노티드|"
    r"식빵|베이커스|블랑제리|베이글|샌드위치|"
    r"돈까스|돈카츠|카츠|식당|김밥|분식|떡볶이|토스트|치킨|피자|버거|맥도날드|롯데리아|맘스터치|서브웨이|써브웨이|샐러디|"
    r"쉐이크쉑|모스버거|버거킹|번패티번|"
    r"국수|칼국수|냉면|짬뽕|짜장|초밥|스시|우동|라멘|텐동|돈부리|규동|국밥|해장국|설렁탕|곰탕|순두부|미역국|"
    r"삼계탕|추어탕|갈비|삼겹|불고기|족발|보쌈|샤브|교자|완당|밀면|마라탕|이자카야|브런치|파스타|스테이크)",
    re.IGNORECASE,
)
_PG_GATEWAY_GUARD_RE = re.compile(
    r"(쿠팡(?!이츠)|네이버페이|네이버파이낸셜|카카오페이|토스페이먼츠|이니시스|나이스페이|"
    r"NHNKCP|엔에이치엔케이씨피|케이에스넷|KSNET|스마트로|페이코|PAYCO|스마일페이|"
    r"유피소프트|비버웍스|비플페이|오더퀸|테이블매니저|메뉴잇|티오더|"
    r"11번가|십일번가|지마켓|옥션|알리익스프레스|\(주\)\s*다날)",
    re.IGNORECASE,
)
_MUNICIPAL_FACILITY_GUARD_RE = re.compile(
    rf"(시설관리공단|도시관리공단|관리공단|시설관리$|도시관리$|구도시$|{_MUNICIPAL_TRUNCATED_FACILITY_PATTERN})",
    re.IGNORECASE,
)


def is_uncertain_item_merchant(merchant_name: Optional[str]) -> bool:
    """Return True when a merchant sells mixed/unknown items or is a PG gateway without item info."""
    m_txt = _normalize_merchant_text(merchant_name)
    if not m_txt:
        return True
    if "쿠팡이츠" in m_txt or "와우 멤버십" in m_txt or "와우멤버십" in m_txt:
        return False
    if (
        "카카오T대리" in m_txt
        or "택시" in m_txt
        or "후불교통" in m_txt
        or "대중교통" in m_txt
        or "알림서비스" in m_txt
        or "연회비" in m_txt
    ):
        return False
    if _MUNICIPAL_FACILITY_GUARD_RE.search(m_txt):
        return False
    if _UNCERTAIN_FOOD_TENANT_GUARD_RE.search(m_txt) and not _PG_GATEWAY_GUARD_RE.search(m_txt):
        return False
    return bool(_BUILTIN_UNCERTAIN_ITEM_RE.search(m_txt))


def is_medical_or_pharmacy_merchant(merchant_name: Optional[str]) -> bool:
    """Return True when merchant_name is a pharmacy or hospital/clinic (excluding F&B/parking tenants)."""
    m_txt = _normalize_merchant_text(merchant_name)
    if not m_txt:
        return False
    if _PG_GATEWAY_GUARD_RE.search(m_txt):
        return False
    if _BUILTIN_CVS_FOOD_BRANCH_GUARD_RE.search(m_txt) or _UNCERTAIN_FOOD_TENANT_GUARD_RE.search(m_txt):
        return False
    if _MEDICAL_TENANT_EXCLUSION_RE.search(m_txt):
        return False
    return bool(_BUILTIN_MEDICAL_PHARMACY_RE.search(m_txt))


def _classify_by_hometax_industry(
    biz_category: Optional[str], biz_item: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Fallback classification using Hometax 업태 (biz_category) and 업종 (biz_item) for clear businesses."""
    cat = (biz_category or "").strip()
    item = (biz_item or "").strip()
    combined = f"{cat} {item}".strip()
    if not combined:
        return None

    if re.search(
        r"(약국|조제약|의약품\s*소매|일반의원|전문과의원|치과의원|한의원|"
        r"종합병원|일반병원|치과병원|한방병원|요양병원|동물병원|조산원|보건업)",
        combined,
    ) and not re.search(r"(장례식장|주차장|음식|커피|카페|제과|편의점)", combined):
        return {
            "account_code": "900",
            "account_name": "경비제외",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PERSONAL_USE",
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    if re.search(r"(유흥주점|단란주점)", combined):
        return {
            "account_code": "813",
            "account_name": "기업업무추진비",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "ENTERTAINMENT",
            "is_vehicle_expense": False,
            "require_memo_prompt": True,
        }
    if re.search(r"(철도운송|여객운송|일반택시|고급택시|항공운송)", combined):
        return {
            "account_code": "812",
            "account_name": "여비교통비",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PASSENGER_TRANSPORT",
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    if re.search(r"(보증보험|손해보험|생명보험|보험업)", combined):
        return {
            "account_code": "821",
            "account_name": "보험료",
            "vat_deduction_type": "EXEMPT",
            "non_deduct_reason": "SIMPLIFIED_TAX",
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    if re.search(r"(주유소|석유류|기체연료|전문정비업|자동차정비|주차장)", combined):
        return {
            "account_code": "822",
            "account_name": "차량유지비",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PASSENGER_CAR",
            "is_vehicle_expense": True,
            "require_memo_prompt": False,
        }
    if re.search(
        r"(철물|기계공구|페인트|건재|목재|합판|벽지|장판|타일|건축자재|실내장식자재)",
        combined,
    ):
        return {
            "account_code": "501",
            "account_name": "원재료비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    if re.search(
        r"(중기|건설|건축공사|도배|실내장식|내장목공|화물운송|용달)",
        combined,
    ):
        return {
            "account_code": "511",
            "account_name": "외주용역비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    if re.search(
        r"(음식|한식|일식|중식|양식|경양식|분식|치킨|카페|커피|제과|제빵|다방|떡집|비알코올음료|"
        r"주점|편의점|식품접객|휴게음식|고속도로휴게소)",
        combined,
    ):
        return {
            "account_code": "811",
            "account_name": "복리후생비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    if re.search(r"(방문소포|소프트웨어|데이터베이스)", combined):
        return {
            "account_code": "831",
            "account_name": "지급수수료",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    return None


def _extract_core_from_learned_pattern(pattern: str) -> str:
    """Extract normalized core merchant name from an exact learned pattern like '^...$'."""
    if not pattern.startswith("^") or not pattern.endswith("$"):
        return ""
    body = pattern[1:-1]
    unescaped = re.sub(r"\\(.)", r"\1", body)
    return normalize_core_merchant_name(unescaped)


def evaluate_tax_rules(
    cursor: sqlite3.Cursor,
    merchant_name: str,
    biz_reg_no: Optional[str] = None,
    biz_category: Optional[str] = None,
    biz_item: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate merchant_name against active tax_classification_rules and cached merchant data."""
    raw_txt = merchant_name or ""
    m_txt = _normalize_merchant_text(raw_txt)
    input_core = normalize_core_merchant_name(raw_txt)
    input_uncertain = is_uncertain_item_merchant(m_txt)

    # 1. User-learned exact rules (priority < 10) always take top precedence
    cursor.execute(
        """
        SELECT match_pattern, target_account_code, target_account_name,
               force_non_deductible, non_deduct_reason, set_vehicle_flag, require_memo_prompt
        FROM tax_classification_rules
        WHERE is_active = 1 AND match_field = 'MERCHANT_NAME' AND priority < 10
        ORDER BY priority ASC
        """
    )
    for (
        pattern,
        acc_code,
        acc_name,
        force_non_ded,
        reason,
        vehicle_flag,
        memo_prompt,
    ) in cursor.fetchall():
        direct_hit = bool(
            re.search(pattern, raw_txt, re.IGNORECASE)
            or re.search(pattern, m_txt, re.IGNORECASE)
        )
        core_hit = False
        if not direct_hit and input_core and len(input_core) >= 2 and not input_uncertain:
            pat_core = _extract_core_from_learned_pattern(pattern)
            if pat_core and pat_core == input_core:
                core_hit = True
        if direct_hit or core_hit:
            learned_vat = (
                "PENDING"
                if acc_code == "999"
                else ("NON_DEDUCTIBLE" if force_non_ded else "DEDUCTIBLE")
            )
            learned_res = {
                "account_code": acc_code,
                "account_name": acc_name,
                "vat_deduction_type": learned_vat,
                "non_deduct_reason": reason,
                "is_vehicle_expense": bool(vehicle_flag),
                "require_memo_prompt": bool(memo_prompt),
            }
            return _apply_cached_merchant_overrides(cursor, learned_res, merchant_name, biz_reg_no)

    # 2. Specific single-purpose sub-services under platform names (before uncertain-item guard)
    if "쿠팡이츠" in m_txt:
        base_eats = {
            "account_code": "811",
            "account_name": "복리후생비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_eats, merchant_name, biz_reg_no)
    if "와우 멤버십" in m_txt or "와우멤버십" in m_txt:
        base_wow = {
            "account_code": "831",
            "account_name": "지급수수료",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_wow, merchant_name, biz_reg_no)
    if (
        "카카오T대리" in m_txt
        or "대리운전" in m_txt
        or "와이페이모어" in m_txt
        or "취급수수료" in m_txt
    ):
        base_daeri = {
            "account_code": "812",
            "account_name": "여비교통비",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PASSENGER_TRANSPORT",
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_daeri, merchant_name, biz_reg_no)

    # 3. Uncertain item list merchants (general marts, department stores, malls, PG gateways) -> 999 미분류
    if is_uncertain_item_merchant(m_txt):
        base_uncertain = {
            "account_code": "999",
            "account_name": "미분류",
            "vat_deduction_type": "PENDING",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": True,
        }
        return _apply_cached_merchant_overrides(
            cursor, base_uncertain, merchant_name, biz_reg_no
        )

    # 4. Specific single-purpose business categories
    if is_medical_or_pharmacy_merchant(m_txt):
        base_med = {
            "account_code": "900",
            "account_name": "경비제외",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PERSONAL_USE",
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_med, merchant_name, biz_reg_no)
    if _BUILTIN_INSURANCE_RE.search(m_txt):
        base_ins = {
            "account_code": "821",
            "account_name": "보험료",
            "vat_deduction_type": "EXEMPT",
            "non_deduct_reason": "SIMPLIFIED_TAX",
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_ins, merchant_name, biz_reg_no)
    if _BUILTIN_ENTERTAINMENT_RE.search(m_txt):
        base_ent = {
            "account_code": "813",
            "account_name": "기업업무추진비",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "ENTERTAINMENT",
            "is_vehicle_expense": False,
            "require_memo_prompt": True,
        }
        return _apply_cached_merchant_overrides(cursor, base_ent, merchant_name, biz_reg_no)
    if _BUILTIN_TRAVEL_RE.search(m_txt) and not (
        _BUILTIN_CVS_FOOD_BRANCH_GUARD_RE.search(m_txt)
        and not re.search(r"(교통[\s\-_]|택시|철도공사|에스알|항공|고속버스|시외버스|티머니|이비카드)", m_txt)
    ):
        base_trv = {
            "account_code": "812",
            "account_name": "여비교통비",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PASSENGER_TRANSPORT",
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_trv, merchant_name, biz_reg_no)
    if _BUILTIN_VEHICLE_EXTRA_RE.search(m_txt) or _BUILTIN_TOLL_RE.search(m_txt):
        base_veh = {
            "account_code": "822",
            "account_name": "차량유지비",
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PASSENGER_CAR",
            "is_vehicle_expense": True,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_veh, merchant_name, biz_reg_no)
    if _BUILTIN_BOOKSTORE_RE.search(m_txt):
        base_book = {
            "account_code": "826",
            "account_name": "도서인쇄비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_book, merchant_name, biz_reg_no)
    if _BUILTIN_STATIONERY_RE.search(m_txt):
        base_stat = {
            "account_code": "830",
            "account_name": "소모품비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_stat, merchant_name, biz_reg_no)
    if _BUILTIN_SITE_MATERIAL_RE.search(m_txt):
        base_mat = {
            "account_code": "501",
            "account_name": "원재료비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_mat, merchant_name, biz_reg_no)
    if _BUILTIN_SITE_SUBCONTRACT_RE.search(m_txt):
        base_sub = {
            "account_code": "511",
            "account_name": "외주용역비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_sub, merchant_name, biz_reg_no)
    if _BUILTIN_SERVICE_FEE_RE.search(m_txt):
        base_fee = {
            "account_code": "831",
            "account_name": "지급수수료",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
        return _apply_cached_merchant_overrides(cursor, base_fee, merchant_name, biz_reg_no)

    # 5. Active seed / custom rules in tax_classification_rules (priority >= 10)
    cursor.execute(
        """
        SELECT match_pattern, target_account_code, target_account_name,
               force_non_deductible, non_deduct_reason, set_vehicle_flag, require_memo_prompt
        FROM tax_classification_rules
        WHERE is_active = 1 AND match_field = 'MERCHANT_NAME' AND priority >= 10
        ORDER BY priority ASC
        """
    )
    matched_result = None
    for (
        pattern,
        acc_code,
        acc_name,
        force_non_ded,
        reason,
        vehicle_flag,
        memo_prompt,
    ) in cursor.fetchall():
        if re.search(pattern, m_txt, re.IGNORECASE):
            # Guard: hospital F&B/parking/funeral tenants must not match seed rule 15 (900 경비제외)
            if acc_code == "900" and not is_medical_or_pharmacy_merchant(m_txt):
                continue
            # Guard: branch names like '연산파크시티점' on cafes/food must not match '파크' in 822
            if (
                acc_code == "822"
                and _BUILTIN_CAFE_PARK_GUARD_RE.search(m_txt)
                and not re.search(r"(주유|석유|정유|주차장|하이패스|정비|세차)", m_txt)
            ):
                continue
            if (
                acc_code == "812"
                and _BUILTIN_CVS_FOOD_BRANCH_GUARD_RE.search(m_txt)
                and not re.search(r"(교통[\s\-_]|택시|철도공사|에스알|항공|고속버스|시외버스|티머니|이비카드)", m_txt)
            ):
                continue
            rule_vat = (
                "PENDING"
                if acc_code == "999"
                else ("NON_DEDUCTIBLE" if force_non_ded else "DEDUCTIBLE")
            )
            matched_result = {
                "account_code": acc_code,
                "account_name": acc_name,
                "vat_deduction_type": rule_vat,
                "non_deduct_reason": reason,
                "is_vehicle_expense": bool(vehicle_flag),
                "require_memo_prompt": bool(memo_prompt),
            }
            break

    if matched_result is None and _BUILTIN_RESTAURANT_RE.search(m_txt):
        matched_result = {
            "account_code": "811",
            "account_name": "복리후생비",
            "vat_deduction_type": "DEDUCTIBLE",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": False,
        }
    elif matched_result is None:
        eff_cat, eff_item = biz_category, biz_item
        if not eff_cat and not eff_item:
            eff_cat, eff_item = lookup_merchant_industry_profile(cursor, merchant_name, biz_reg_no)
        matched_result = _classify_by_hometax_industry(eff_cat, eff_item)

    if matched_result is None:
        matched_result = {
            "account_code": "999",
            "account_name": "미분류",
            "vat_deduction_type": "PENDING",
            "non_deduct_reason": None,
            "is_vehicle_expense": False,
            "require_memo_prompt": True,
        }

    return _apply_cached_merchant_overrides(cursor, matched_result, merchant_name, biz_reg_no)


def generate_default_memo(
    account_code: str,
    merchant_name: str,
    require_memo_prompt: bool = False,
    allow_uncertain_merchant: bool = False,
) -> Optional[str]:
    """Generate a standard accounting memo for single-purpose categories or explicit manual saves.

    Returns None for unclassified (999), entertainment (813), or automatic evaluation of
    uncertain-item merchants (when allow_uncertain_merchant=False) so unknown items are not
    fabricated during background ingestion.
    """
    if account_code == "900":
        return "사적사용·가사경비 제외 (대표자 가지급금/가수금 정산)"
    if account_code in ("999", "813"):
        return None
    if account_code == "830" and require_memo_prompt:
        return None

    m_name = _normalize_merchant_text(merchant_name)
    if not allow_uncertain_merchant and is_uncertain_item_merchant(m_name):
        return None

    if account_code == "501":
        if any(k in m_name for k in ("크린대장", "청소")):
            return "인테리어 현장 준공·마감 청소자재 구입"
        return "내장목공사·인테리어 현장 자재 및 공구 구입"
    if account_code == "511":
        if any(k in m_name for k in ("중기", "크레인", "사다리", "스카이")):
            return "인테리어·목공사 현장 중기·장비 임대료"
        if any(k in m_name for k in ("택배", "화물", "용달")):
            return "현장 시공자재 및 디자인 샘플 화물 운송료"
        if any(k in m_name for k in ("학원", "기술")):
            return "도배·내장목공사 시공 기술연수 및 외주용역"
        return "인테리어·내장목공사 현장 시공 외주용역비"
    if account_code == "822":
        if "하이패스" in m_name or "터널/도로" in m_name or "유료도로" in m_name:
            return "하이패스 통행료"
        if "자동차세" in m_name:
            return "업무용승용차 자동차세 납부"
        if (
            any(
                k in m_name
                for k in (
                    "주차",
                    "파크",
                    "파킹",
                    "아마노",
                    "시설관리공단",
                    "도시관리공단",
                    "관리공단",
                    "관리단",
                )
            )
            or _MUNICIPAL_FACILITY_GUARD_RE.search(m_name)
        ):
            return "차량 주차료"
        if any(k in m_name for k in ("정비", "스피드메이트", "오토큐", "모터스", "타이어", "세차")):
            return "업무용승용차 정비·유지"
        return "업무용승용차 주유비"
    if account_code == "811":
        return "현장 시공·디자인 업무 식대 및 복리후생"
    if account_code == "812":
        if any(
            k in m_name
            for k in (
                "항공",
                "진에어",
                "대한항공",
                "아시아나",
                "제주항공",
                "티웨이",
                "에어부산",
                "에어서울",
                "이스타항공",
                "에어로케이",
                "에어프레미아",
            )
        ):
            return "출장·여비 항공권 발권"
        if "해운" in m_name:
            return "출장·여비 선박권 발권"
        if any(
            k in m_name
            for k in ("놀유니버스", "야놀자", "인터파크", "투어", "아고다", "트립", "와이페이모어", "취급수수료")
        ):
            return "출장·여비 여행플랫폼 수수료"
        if (
            any(
                k in m_name
                for k in (
                    "교통-",
                    "티머니",
                    "이비카드",
                    "캐시비",
                    "마이비",
                    "이동의즐거움",
                    "로카모빌리티",
                    "후불교통",
                    "대중교통",
                )
            )
            and "택시" not in m_name
        ):
            return "대중교통(버스·지하철) 교통카드 이용"
        return "업무용 대중교통·여비교통비"
    if account_code == "821":
        return "업무용 보험료(여행자·배상책임 등)"
    if account_code == "826":
        return "업무용 도서 구입 및 인쇄"
    if account_code == "830":
        return "사무용 문구 및 소모품 구입"
    if account_code == "831":
        if any(k in m_name for k in ("법원행정처", "인터넷등기소", "대법원")):
            return "법인 등기부등본·제증명 발급 수수료"
        if any(
            k in m_name for k in ("행정복지센터", "주민센터", "세무서", "특허청")
        ) or m_name.endswith(("구청", "군청", "시청")):
            return "관공서 제증명 발급 및 행정 수수료"
        if "알림서비스" in m_name:
            return "법인카드 알림서비스 수수료"
        if "우체국" in m_name or "우정사업본부" in m_name:
            return "업무용 우편·등기 발송 수수료"
        return "업무용 IT구독·통신 수수료"
    if account_code == "212":
        return "사무용 비품 취득"
    return None


def learn_merchant_rule(
    cursor: sqlite3.Cursor,
    merchant_name: str,
    account_code: str,
    account_name: str,
    vat_deduction_type: str,
    non_deduct_reason: Optional[str] = None,
) -> None:
    """Persist a Firefly III-style learned rule (priority 5) for an exact merchant name.

    Multi-purpose PG gateways, marts, and department stores are excluded from blanket
    merchant learning so saving one order never misclassifies unrelated purchases.
    """
    clean_name = (merchant_name or "").strip()
    if not clean_name or account_code == "999" or is_uncertain_item_merchant(clean_name):
        return
    pattern = f"^{re.escape(clean_name)}$"
    force_non_ded = 1 if (vat_deduction_type == "NON_DEDUCTIBLE" or account_code == "900") else 0
    resolved_reason = "PERSONAL_USE" if account_code == "900" else non_deduct_reason
    is_vehicle = 1 if account_code == "822" else 0
    require_memo = 1 if account_code == "813" else 0
    cursor.execute(
        """
        DELETE FROM tax_classification_rules
        WHERE priority = 5 AND match_field = 'MERCHANT_NAME' AND match_pattern = ?
        """,
        (pattern,),
    )
    cursor.execute(
        """
        INSERT INTO tax_classification_rules (
            priority, match_field, match_pattern, target_account_code,
            target_account_name, force_non_deductible, non_deduct_reason,
            set_vehicle_flag, require_memo_prompt, is_active
        ) VALUES (5, 'MERCHANT_NAME', ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            pattern,
            account_code,
            account_name,
            force_non_ded,
            resolved_reason,
            is_vehicle,
            require_memo,
        ),
    )

