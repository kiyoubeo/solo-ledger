"""Search-Grounded Merchant Tax Classification Agent, Clustering & Review Queue Engine."""

import inspect
import json
import re
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from sololedger.config import get_company_profile, settings
from sololedger.merchant_service import ACCOUNT_CODE_NAMES
from sololedger.models import MerchantBatchClassifyRequest, MerchantClusterReviewRequest
from sololedger.nts_client import validate_biz_reg_no_checksum
from sololedger.reconciler import sync_linked_negative_cancellations_for_tx
from sololedger.tax_engine import (
    build_merchant_cluster_key,
    calculate_supply_and_vat,
    evaluate_tax_rules,
    generate_default_memo,
    is_medical_or_pharmacy_merchant,
    is_uncertain_item_merchant,
    learn_merchant_rule,
    lookup_merchant_industry_profile,
    normalize_core_merchant_name,
)
from sololedger.telegram_bot import _detect_memo_account_override, _refresh_receipt_archived_filename

VALID_BATCH_APPLY_POLICIES: Tuple[str, ...] = (
    "auto_high_confidence",
    "queue_only",
    "deterministic_only",
)
VALID_REVIEW_ACTIONS: Tuple[str, ...] = (
    "approve",
    "exclude_900",
    "dismiss",
)
VALID_QUEUE_STATUS_FILTERS: Tuple[str, ...] = (
    "ALL",
    "PENDING_REVIEW",
    "AUTO_APPLIED",
    "APPROVED",
    "DISMISSED",
    "UNANALYZED",
)

_HOUSEHOLD_PERSONAL_RE = re.compile(
    r"(헤어|미용실|네일|피부과|성형외과|정형외과|한의원|치과|내과|안과|이비인후과|소아과|산부인과|"
    r"약국|헬스|짐|피트니스|필라테스|요가|골프연습|교회|성당|사찰|"
    r"서윤니트|에이비씨마트|ABC마트|무신사|올리브영|노래연습장|노래방)",
    re.IGNORECASE,
)
_HOUSEHOLD_RAW_GROCERY_RE = re.compile(
    r"(쌀직매장|동화쌀|착한정육점|정육점|정육백화점|참고기|청과|과일쟁이|농산생활|"
    r"고구마왕자|야생과|방아간|방앗간|수산축산)",
    re.IGNORECASE,
)
_FACILITY_PARKING_CORP_RE = re.compile(
    r"(자산관리|빌딩관리|주차관제|파킹|주차시스템|건국AMC|에이엠씨)",
    re.IGNORECASE,
)
_HIGHWAY_REST_STOP_CORP_RE = re.compile(
    r"(대보유통|휴게소|풀무원푸드앤컬처|씨제이프레시웨이)",
    re.IGNORECASE,
)
_SECURITY_UTILITY_CORP_RE = re.compile(
    r"(에스케이쉴더스|SK쉴더스|에스원|캡스|ADT캡스|케이티텔레캅|KT텔레캅)",
    re.IGNORECASE,
)
_FOOD_BEVERAGE_CORP_RE = re.compile(
    r"(식품|유업|베이커|이지쿡|푸드|미트|축산|수산|제과|외식|에프앤비|F&B)",
    re.IGNORECASE,
)
_LODGING_RESORT_RE = re.compile(
    r"(호텔|리조트|아난티|신라제주|스테이|펜션|모텔)",
    re.IGNORECASE,
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def _validate_optional_year_month(year_month: Optional[str]) -> Optional[str]:
    if year_month is None:
        return None
    cleaned = str(year_month).strip().upper()
    if not cleaned or cleaned == "ALL":
        return None
    if len(cleaned) != 6 or not cleaned.isdigit():
        raise ValueError(f"유효하지 않은 귀속연월 형식입니다(YYYYMM 또는 ALL): {year_month}")
    month_val = int(cleaned[4:6])
    if month_val < 1 or month_val > 12:
        raise ValueError(f"유효하지 않은 월(01~12)입니다: {year_month}")
    return cleaned


def _account_display_name(account_code: str, company_id: Optional[str] = None) -> str:
    if account_code == "900":
        prof = get_company_profile(company_id)
        return str(prof.get("excluded_account_name") or "경비제외")
    return ACCOUNT_CODE_NAMES.get(account_code, "미분류")


def build_company_domain_context(company_id: Optional[str] = None) -> str:
    """Build company-specific tax accounting context for Gemini merchant inference."""
    prof = get_company_profile(company_id)
    cid = prof["company_id"]
    legal_name = prof["legal_name"]
    taxpayer_label = prof["taxpayer_label"]
    excl_name = prof["excluded_account_name"]

    if cid == "corporate":
        return (
            f"Company: {legal_name} ({taxpayer_label}) — Interior Architecture, Carpentry "
            "(내장목공사) & Spatial Design firm in Korea.\n"
            "Domain rules:\n"
            "- 501 (원재료비): Interior/construction site materials, hardware, lumber, paint, "
            "lighting, tiles, sheet film, plumbing, Daiso site supplies.\n"
            "- 511 (외주용역비): Heavy equipment (중기/크레인/사다리차), freight/courier (화물/용달/택배), "
            "site subcontracting.\n"
            "- 811 (복리후생비): Restaurants, cafes, bakeries, convenience stores, meal delivery.\n"
            "- 812 (여비교통비): Rail, bus, subway, taxi, airline tickets, business lodging "
            "(NON_DEDUCTIBLE: PASSENGER_TRANSPORT).\n"
            "- 813 (기업업무추진비): Client entertainment / bars (NON_DEDUCTIBLE: ENTERTAINMENT).\n"
            "- 821 (보험료): Insurance companies (EXEMPT).\n"
            "- 822 (차량유지비): Gas/EV charging, parking lots, building parking management, "
            "toll/Hi-Pass, car repair (NON_DEDUCTIBLE: PASSENGER_CAR).\n"
            "- 826 (도서인쇄비): Bookstores, printing.\n"
            "- 830 (소모품비): Office stationery, consumables, IT accessories under 300,000 KRW.\n"
            "- 831 (지급수수료): SaaS/IT subscriptions, security services, postal/court/government "
            "certificate fees, memberships.\n"
            "- 212 (비품): Office equipment/furniture >= 300,000 KRW.\n"
            f"- 900 ({excl_name}): Personal/household expenses unrelated to corporate business "
            "(hair/nail salons, clinics/hospitals/pharmacies, gyms, religious orgs, apparel/shoe "
            "outlets, raw household groceries like butcher/fruit/rice shops -> NON_DEDUCTIBLE: PERSONAL_USE).\n"
            "- 999 (미분류): Multi-category PG gateways, hypermarkets, department stores where item is unknown."
        )

    return (
        f"Business: {legal_name} ({taxpayer_label}) — Sole Proprietorship in Korea.\n"
        "Domain rules:\n"
        "- Classify business-related supplies (830), meals/cafes (811), transit/travel (812), "
        "vehicle fuel/parking (822), SaaS/service/government fees (831), books/printing (826), "
        "insurance (821), site materials (501), subcontracting/freight (511), equipment (212).\n"
        f"- 900 ({excl_name}): Personal/household living expenses (clinics, pharmacies, salons, "
        "gyms, religious donations, raw household groceries -> NON_DEDUCTIBLE: PERSONAL_USE).\n"
        "- 999 (미분류): PG gateways or multi-purpose marts without item details."
    )


def extract_json_from_llm_text(text: str) -> Dict[str, Any]:
    """Extract a JSON object from raw Gemini text even if wrapped in markdown fences or prose."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("Empty LLM response text.")

    fence_match = _JSON_FENCE_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            return dict(parsed[0])
    except json.JSONDecodeError:
        pass

    start_idx = cleaned.find("{")
    end_idx = cleaned.rfind("}")
    if start_idx != -1 and end_idx > start_idx:
        parsed_sub = json.loads(cleaned[start_idx : end_idx + 1])
        if isinstance(parsed_sub, dict):
            return parsed_sub

    raise ValueError(f"Could not parse JSON object from LLM text: {cleaned[:160]}")


def extract_grounding_metadata(
    raw_response: Dict[str, Any],
) -> Tuple[Optional[str], List[Dict[str, str]]]:
    """Extract web search queries and source citations from Gemini groundingMetadata."""
    if not isinstance(raw_response, dict):
        return None, []

    candidates = raw_response.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None, []

    cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
    g_meta = cand0.get("groundingMetadata") or cand0.get("grounding_metadata") or {}
    if not isinstance(g_meta, dict):
        return None, []

    queries = g_meta.get("webSearchQueries") or g_meta.get("web_search_queries") or []
    clean_queries = [str(q).strip() for q in queries if str(q).strip()]

    sources: List[Dict[str, str]] = []
    seen_urls: set[str] = set()
    chunks = g_meta.get("groundingChunks") or g_meta.get("grounding_chunks") or []
    if isinstance(chunks, list):
        for ch in chunks:
            if not isinstance(ch, dict):
                continue
            web = ch.get("web") or {}
            if not isinstance(web, dict):
                continue
            url = str(web.get("uri") or web.get("url") or "").strip()
            title = str(web.get("title") or url).strip()
            if url and url not in seen_urls:
                seen_urls.add(url)
                sources.append({"title": title[:120], "url": url[:500]})

    summary_parts: List[str] = []
    if clean_queries:
        summary_parts.append("검색어: " + ", ".join(clean_queries[:3]))
    if sources:
        summary_parts.append(
            "출처: " + ", ".join(s["title"] for s in sources[:3])
        )
    summary = " | ".join(summary_parts) if summary_parts else None
    return summary, sources


def offline_infer_merchant_profile(
    cursor: sqlite3.Cursor,
    merchant_name: str,
    total_amount: int = 0,
    biz_reg_no: Optional[str] = None,
    biz_category: Optional[str] = None,
    biz_item: Optional[str] = None,
    item_hint: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministic offline merchant inference using rules, Hometax industry & domain heuristics."""
    eff_cat, eff_item = biz_category, biz_item
    if not eff_cat and not eff_item:
        eff_cat, eff_item = lookup_merchant_industry_profile(cursor, merchant_name, biz_reg_no)

    hint = (item_hint or "").strip()
    if hint:
        inferred = _detect_memo_account_override(hint)
        if inferred:
            acc_code, _unused_name, force_non_ded, reason = inferred
            if acc_code == "212" and 0 < abs(total_amount) < 300_000 and "비품" not in hint:
                acc_code, force_non_ded, reason = ("830", False, None)
            ded_type = "NON_DEDUCTIBLE" if force_non_ded else "DEDUCTIBLE"
            sv, va = calculate_supply_and_vat(total_amount, ded_type)
            return {
                "account_code": acc_code,
                "account_name": _account_display_name(acc_code),
                "vat_deduction_type": ded_type,
                "non_deduct_reason": reason,
                "supply_value": sv,
                "vat_amount": va,
                "counterparty_info": hint,
                "inferred_industry": f"품목/적요 힌트 매칭 ({hint[:40]})",
                "confidence": 0.90,
                "inference_source": "OFFLINE_HEURISTIC",
                "grounding_summary": None,
                "grounding_sources": [],
            }

    rule_res = evaluate_tax_rules(
        cursor,
        merchant_name=merchant_name,
        biz_reg_no=biz_reg_no,
        biz_category=eff_cat,
        biz_item=eff_item,
    )
    if rule_res["account_code"] != "999":
        acc_code = str(rule_res["account_code"])
        ded_type = str(rule_res["vat_deduction_type"])
        if ded_type in ("PENDING", "PENDING_CHECK"):
            ded_type = "DEDUCTIBLE"
        sv, va = calculate_supply_and_vat(total_amount, ded_type)
        memo = generate_default_memo(
            acc_code,
            merchant_name,
            require_memo_prompt=False,
        )
        src = "HOMETAX_INDUSTRY" if (eff_cat or eff_item) else "RULE_ENGINE"
        ind_label = (
            f"홈택스 업종 ({' / '.join(x for x in (eff_cat, eff_item) if x)})"
            if (eff_cat or eff_item)
            else f"내장 세무규칙 매칭 ({rule_res['account_name']})"
        )
        return {
            "account_code": acc_code,
            "account_name": _account_display_name(acc_code),
            "vat_deduction_type": ded_type,
            "non_deduct_reason": rule_res["non_deduct_reason"],
            "supply_value": sv,
            "vat_amount": va,
            "counterparty_info": memo,
            "inferred_industry": ind_label,
            "confidence": 0.95,
            "inference_source": src,
            "grounding_summary": None,
            "grounding_sources": [],
        }

    # Check household / personal expense patterns -> suggest 900 경비제외 (staged for review)
    if _HOUSEHOLD_PERSONAL_RE.search(merchant_name) or _HOUSEHOLD_RAW_GROCERY_RE.search(
        merchant_name
    ):
        is_grocery = bool(_HOUSEHOLD_RAW_GROCERY_RE.search(merchant_name))
        ind_desc = (
            "농축수산·생식재료 소매 (가사경비 의심)"
            if is_grocery
            else "의료·약국·미용·종교·개인쇼핑 (가사경비 의심)"
        )
        sv, va = calculate_supply_and_vat(total_amount, "NON_DEDUCTIBLE")
        return {
            "account_code": "900",
            "account_name": _account_display_name("900"),
            "vat_deduction_type": "NON_DEDUCTIBLE",
            "non_deduct_reason": "PERSONAL_USE",
            "supply_value": sv,
            "vat_amount": va,
            "counterparty_info": generate_default_memo("900", merchant_name),
            "inferred_industry": ind_desc,
            "confidence": 0.82,
            "inference_source": "OFFLINE_HEURISTIC",
            "grounding_summary": None,
            "grounding_sources": [],
        }

    if not is_uncertain_item_merchant(merchant_name):
        if _SECURITY_UTILITY_CORP_RE.search(merchant_name):
            sv, va = calculate_supply_and_vat(total_amount, "DEDUCTIBLE")
            return {
                "account_code": "831",
                "account_name": _account_display_name("831"),
                "vat_deduction_type": "DEDUCTIBLE",
                "non_deduct_reason": None,
                "supply_value": sv,
                "vat_amount": va,
                "counterparty_info": "사업장 보안·관제 서비스 수수료",
                "inferred_industry": "보안·시설경비 서비스 법인",
                "confidence": 0.88,
                "inference_source": "OFFLINE_HEURISTIC",
                "grounding_summary": None,
                "grounding_sources": [],
            }
        if _FACILITY_PARKING_CORP_RE.search(merchant_name):
            sv, va = calculate_supply_and_vat(total_amount, "NON_DEDUCTIBLE")
            return {
                "account_code": "822",
                "account_name": _account_display_name("822"),
                "vat_deduction_type": "NON_DEDUCTIBLE",
                "non_deduct_reason": "PASSENGER_CAR",
                "supply_value": sv,
                "vat_amount": va,
                "counterparty_info": "차량 주차료",
                "inferred_industry": "건물·주차장 자산관리 운영사 추정",
                "confidence": 0.78,
                "inference_source": "OFFLINE_HEURISTIC",
                "grounding_summary": None,
                "grounding_sources": [],
            }
        if _HIGHWAY_REST_STOP_CORP_RE.search(merchant_name):
            sv, va = calculate_supply_and_vat(total_amount, "DEDUCTIBLE")
            return {
                "account_code": "811",
                "account_name": _account_display_name("811"),
                "vat_deduction_type": "DEDUCTIBLE",
                "non_deduct_reason": None,
                "supply_value": sv,
                "vat_amount": va,
                "counterparty_info": "현장 시공·디자인 업무 식대 및 복리후생",
                "inferred_industry": "휴게소·식음료 위탁운영 법인 추정",
                "confidence": 0.78,
                "inference_source": "OFFLINE_HEURISTIC",
                "grounding_summary": None,
                "grounding_sources": [],
            }
        if _LODGING_RESORT_RE.search(merchant_name):
            sv, va = calculate_supply_and_vat(total_amount, "NON_DEDUCTIBLE")
            return {
                "account_code": "812",
                "account_name": _account_display_name("812"),
                "vat_deduction_type": "NON_DEDUCTIBLE",
                "non_deduct_reason": "PASSENGER_TRANSPORT",
                "supply_value": sv,
                "vat_amount": va,
                "counterparty_info": "출장 숙박비 (또는 사적사용 시 900 경비제외 검토)",
                "inferred_industry": "숙박·호텔·리조트 (출장 여부 확인 필요)",
                "confidence": 0.72,
                "inference_source": "OFFLINE_HEURISTIC",
                "grounding_summary": None,
                "grounding_sources": [],
            }
        if _FOOD_BEVERAGE_CORP_RE.search(merchant_name):
            sv, va = calculate_supply_and_vat(total_amount, "DEDUCTIBLE")
            return {
                "account_code": "811",
                "account_name": _account_display_name("811"),
                "vat_deduction_type": "DEDUCTIBLE",
                "non_deduct_reason": None,
                "supply_value": sv,
                "vat_amount": va,
                "counterparty_info": "현장 시공·디자인 업무 식대 및 복리후생",
                "inferred_industry": "식품·식음료 관련 법인 추정 (품목 확인 권장)",
                "confidence": 0.72,
                "inference_source": "OFFLINE_HEURISTIC",
                "grounding_summary": None,
                "grounding_sources": [],
            }

    sv, va = calculate_supply_and_vat(total_amount, "PENDING")
    ind_msg = (
        "복합품목 PG·쇼핑몰·마트 (구매품목 확인 필요)"
        if is_uncertain_item_merchant(merchant_name)
        else "미상 상호 (웹 검색/업종 확인 필요)"
    )
    return {
        "account_code": "999",
        "account_name": "미분류",
        "vat_deduction_type": "PENDING",
        "non_deduct_reason": None,
        "supply_value": sv,
        "vat_amount": va,
        "counterparty_info": None,
        "inferred_industry": ind_msg,
        "confidence": 0.35,
        "inference_source": "OFFLINE_HEURISTIC",
        "grounding_summary": None,
        "grounding_sources": [],
    }


async def call_gemini_merchant_agent(
    cursor: sqlite3.Cursor,
    merchant_name: str,
    total_amount: int,
    biz_reg_no: Optional[str] = None,
    biz_category: Optional[str] = None,
    biz_item: Optional[str] = None,
    item_hint: Optional[str] = None,
    validation_errors: Optional[List[str]] = None,
    use_search_grounding: Optional[bool] = None,
    api_key: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Dict[str, Any]:
    """Query Gemini (with optional Google Search Grounding) for merchant industry & tax account."""
    resolved_key = api_key if api_key is not None else settings.gemini_api_key
    if not resolved_key and transport is None:
        return offline_infer_merchant_profile(
            cursor,
            merchant_name=merchant_name,
            total_amount=total_amount,
            biz_reg_no=biz_reg_no,
            biz_category=biz_category,
            biz_item=biz_item,
            item_hint=item_hint,
        )

    eff_cat, eff_item = biz_category, biz_item
    if not eff_cat and not eff_item:
        eff_cat, eff_item = lookup_merchant_industry_profile(cursor, merchant_name, biz_reg_no)

    enable_grounding = (
        settings.gemini_search_grounding
        if use_search_grounding is None
        else bool(use_search_grounding)
    )
    model_id = settings.gemini_model
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_id}:generateContent"
    )

    domain_ctx = build_company_domain_context()
    retry_note = ""
    if validation_errors:
        retry_note = (
            f"\nPrevious output failed validation with errors: {validation_errors}. "
            "Fix supply_value + vat_amount == total_amount and biz_reg_no checksum."
        )
    industry_line = (
        f"Hometax Industry (업태/종목): {eff_cat or '-'} / {eff_item or '-'}\n"
        if (eff_cat or eff_item)
        else ""
    )
    prompt = (
        f"{domain_ctx}\n\n"
        "Search the Korean merchant/company name (and business number if given) to identify its "
        "actual store or service industry, then return ONLY a single strict JSON object with keys:\n"
        "- account_code: one of '501','511','811','812','813','821','822','826','830','831','212','900','999'\n"
        "- vat_deduction_type: 'DEDUCTIBLE', 'NON_DEDUCTIBLE', or 'EXEMPT'\n"
        "- non_deduct_reason: 'ENTERTAINMENT', 'PASSENGER_CAR', 'PASSENGER_TRANSPORT', "
        "'SIMPLIFIED_TAX', 'PERSONAL_USE', or null\n"
        "- supply_value: integer (must satisfy supply_value + vat_amount == total_amount)\n"
        "- vat_amount: integer\n"
        "- biz_reg_no: valid 10-digit Korean business registration number or null\n"
        "- inferred_industry: short Korean description of what this merchant actually sells/operates\n"
        "- counterparty_info: concise Korean accounting memo\n"
        "- confidence: float between 0.0 and 1.0\n\n"
        f"Merchant Name: {merchant_name}\n"
        f"Business Reg No: {biz_reg_no or ''}\n"
        f"{industry_line}"
        f"Total Amount (KRW): {total_amount}\n"
        f"Item / Memo Hint: {item_hint or ''}"
        f"{retry_note}"
    )

    async def _send_payload(with_grounding: bool) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt}]}],
        }
        if with_grounding:
            body["tools"] = [{"google_search": {}}]
        else:
            body["generationConfig"] = {"responseMimeType": "application/json"}

        async with httpx.AsyncClient(transport=transport, timeout=25.0) as client:
            resp = await client.post(
                url,
                params={"key": resolved_key or "mock-key"},
                json=body,
            )
            resp.raise_for_status()
            return resp.json()

    used_grounding = False
    try:
        if enable_grounding:
            try:
                raw_json = await _send_payload(with_grounding=True)
                used_grounding = True
            except httpx.HTTPStatusError as http_err:
                if http_err.response is not None and http_err.response.status_code in (400, 404, 422):
                    raw_json = await _send_payload(with_grounding=False)
                    used_grounding = False
                else:
                    raise
        else:
            raw_json = await _send_payload(with_grounding=False)

        if "candidates" in raw_json:
            parts = raw_json["candidates"][0].get("content", {}).get("parts", [])
            combined_text = "\n".join(
                str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")
            )
            parsed = extract_json_from_llm_text(combined_text)
        else:
            parsed = dict(raw_json)

        g_summary, g_sources = extract_grounding_metadata(raw_json)
        acc_code = str(parsed.get("account_code") or "999").strip()
        if acc_code not in ACCOUNT_CODE_NAMES:
            acc_code = "999"

        vat_type = str(parsed.get("vat_deduction_type") or "PENDING").strip()
        reason = parsed.get("non_deduct_reason")
        if acc_code == "900":
            vat_type = "NON_DEDUCTIBLE"
            reason = "PERSONAL_USE"
        elif acc_code == "813":
            vat_type = "NON_DEDUCTIBLE"
            reason = "ENTERTAINMENT"
        elif acc_code == "822":
            vat_type = "NON_DEDUCTIBLE"
            reason = "PASSENGER_CAR"

        sv_raw = parsed.get("supply_value")
        va_raw = parsed.get("vat_amount")
        if sv_raw is not None and va_raw is not None:
            sv, va = int(sv_raw), int(va_raw)
        else:
            sv, va = calculate_supply_and_vat(total_amount, vat_type)

        return {
            "account_code": acc_code,
            "account_name": _account_display_name(acc_code),
            "vat_deduction_type": vat_type,
            "non_deduct_reason": reason,
            "supply_value": sv,
            "vat_amount": va,
            "biz_reg_no": parsed.get("biz_reg_no") if "biz_reg_no" in parsed else biz_reg_no,
            "inferred_industry": str(parsed.get("inferred_industry") or "").strip() or None,
            "counterparty_info": str(parsed.get("counterparty_info") or "").strip() or None,
            "confidence": float(parsed.get("confidence") if parsed.get("confidence") is not None else 0.75),
            "inference_source": (
                "GEMINI_GROUNDED" if (used_grounding or g_sources or g_summary) else "GEMINI_DIRECT"
            ),
            "grounding_summary": g_summary or parsed.get("grounding_summary"),
            "grounding_sources": g_sources or parsed.get("grounding_sources") or [],
        }
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        return offline_infer_merchant_profile(
            cursor,
            merchant_name=merchant_name,
            total_amount=total_amount,
            biz_reg_no=biz_reg_no,
            biz_category=eff_cat,
            biz_item=eff_item,
            item_hint=item_hint,
        )


def can_auto_apply_suggestion(
    account_code: str,
    merchant_name: str,
    confidence: float,
    confidence_threshold: float = 0.85,
) -> bool:
    """Return True only when an inferred classification is tax-safe to auto-apply without human review.

    Safety invariants:
      - Unclassified ('999') and entertainment ('813') NEVER auto-apply.
      - Personal exclusion ('900') only auto-applies for deterministic medical/pharmacy merchants.
      - Uncertain multi-item PG/mart/kiosk gateways NEVER auto-apply across all transactions.
      - Confidence must meet or exceed confidence_threshold.
    """
    if account_code not in ACCOUNT_CODE_NAMES:
        return False
    if account_code in ("999", "813"):
        return False
    if account_code == "900" and not is_medical_or_pharmacy_merchant(merchant_name):
        return False
    if is_uncertain_item_merchant(merchant_name):
        return False
    return float(confidence) >= float(confidence_threshold)


def collect_unclassified_merchant_clusters(
    cursor: sqlite3.Cursor,
    year_month: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Group active unclassified ('999') ledger rows into deduplicated merchant clusters."""
    clean_ym = _validate_optional_year_month(year_month)
    query = """
        SELECT tx_id, raw_merchant_name, biz_reg_no, total_amount,
               counterparty_info, transacted_at
        FROM card_transactions
        WHERE account_code = '999'
          AND reconcile_status != 'CANCELED'
    """
    params: List[Any] = []
    if clean_ym:
        query += " AND transacted_at LIKE ?"
        params.append(f"{clean_ym[:4]}-{clean_ym[4:6]}-%")
    query += " ORDER BY tx_id ASC"

    cursor.execute(query, params)
    rows = cursor.fetchall()

    clusters_map: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        raw_m = str(r["raw_merchant_name"] or "미상가맹점").strip() or "미상가맹점"
        raw_b = str(r["biz_reg_no"] or "").strip() or None
        c_key = build_merchant_cluster_key(raw_m, raw_b)
        core_m = normalize_core_merchant_name(raw_m) or raw_m.lower()
        amt = int(r["total_amount"] or 0)
        memo = str(r["counterparty_info"] or "").strip() or None

        entry = clusters_map.get(c_key)
        if entry is None:
            cat, item = lookup_merchant_industry_profile(cursor, raw_m, raw_b)
            entry = {
                "cluster_key": c_key,
                "canonical_merchant_name": raw_m,
                "normalized_core_name": core_m,
                "variant_names": [raw_m],
                "biz_reg_no": raw_b,
                "tx_ids": [int(r["tx_id"])],
                "tx_count": 1,
                "total_amount_sum": amt,
                "sample_amount": amt if amt != 0 else 11_000,
                "biz_category": cat,
                "biz_item": item,
                "sample_memo": memo,
                "is_uncertain_merchant": is_uncertain_item_merchant(raw_m),
            }
            clusters_map[c_key] = entry
        else:
            entry["tx_ids"].append(int(r["tx_id"]))
            entry["tx_count"] += 1
            entry["total_amount_sum"] += amt
            if raw_m not in entry["variant_names"]:
                entry["variant_names"].append(raw_m)
            if len(raw_m) > len(entry["canonical_merchant_name"]):
                entry["canonical_merchant_name"] = raw_m
            if not entry["biz_reg_no"] and raw_b:
                entry["biz_reg_no"] = raw_b
            if not entry["sample_memo"] and memo:
                entry["sample_memo"] = memo

    ordered = sorted(
        clusters_map.values(),
        key=lambda c: (int(c["tx_count"]), abs(int(c["total_amount_sum"]))),
        reverse=True,
    )
    return ordered


def _save_cluster_profile_suggestion(
    cursor: sqlite3.Cursor,
    cluster: Dict[str, Any],
    suggestion: Dict[str, Any],
    review_status: str,
) -> None:
    sources_json = json.dumps(suggestion.get("grounding_sources") or [], ensure_ascii=False)
    clean_biz = re.sub(r"\D", "", str(suggestion.get("biz_reg_no") or cluster.get("biz_reg_no") or ""))
    resolved_biz = (
        clean_biz
        if len(clean_biz) == 10 and validate_biz_reg_no_checksum(clean_biz)
        else (cluster.get("biz_reg_no") or None)
    )
    acc_code = str(suggestion.get("account_code") or "999")
    acc_name = _account_display_name(acc_code)

    cursor.execute(
        """
        INSERT INTO merchant_tax_profiles (
            cluster_key, biz_reg_no, canonical_merchant_name, normalized_core_name,
            biz_category, biz_item, inferred_industry,
            suggested_account_code, suggested_account_name,
            suggested_vat_type, suggested_non_deduct_reason, suggested_memo,
            confidence, inference_source, grounding_summary, grounding_sources_json,
            review_status, tx_count, total_amount_sum, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(cluster_key) DO UPDATE SET
            biz_reg_no = COALESCE(excluded.biz_reg_no, merchant_tax_profiles.biz_reg_no),
            canonical_merchant_name = excluded.canonical_merchant_name,
            normalized_core_name = excluded.normalized_core_name,
            biz_category = COALESCE(excluded.biz_category, merchant_tax_profiles.biz_category),
            biz_item = COALESCE(excluded.biz_item, merchant_tax_profiles.biz_item),
            inferred_industry = excluded.inferred_industry,
            suggested_account_code = excluded.suggested_account_code,
            suggested_account_name = excluded.suggested_account_name,
            suggested_vat_type = excluded.suggested_vat_type,
            suggested_non_deduct_reason = excluded.suggested_non_deduct_reason,
            suggested_memo = excluded.suggested_memo,
            confidence = excluded.confidence,
            inference_source = excluded.inference_source,
            grounding_summary = excluded.grounding_summary,
            grounding_sources_json = excluded.grounding_sources_json,
            review_status = excluded.review_status,
            tx_count = excluded.tx_count,
            total_amount_sum = excluded.total_amount_sum,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            cluster["cluster_key"],
            resolved_biz,
            str(cluster["canonical_merchant_name"])[:100],
            str(cluster["normalized_core_name"])[:100],
            cluster.get("biz_category"),
            cluster.get("biz_item"),
            suggestion.get("inferred_industry"),
            acc_code,
            acc_name,
            suggestion.get("vat_deduction_type"),
            suggestion.get("non_deduct_reason"),
            suggestion.get("counterparty_info"),
            round(float(suggestion.get("confidence") or 0.0), 2),
            str(suggestion.get("inference_source") or "OFFLINE_HEURISTIC"),
            suggestion.get("grounding_summary"),
            sources_json,
            review_status,
            int(cluster["tx_count"]),
            int(cluster["total_amount_sum"]),
        ),
    )


def _record_manual_marker(cursor: sqlite3.Cursor, tx_id: int, account_code: str) -> None:
    cursor.execute(
        "DELETE FROM workflow_checkpoints WHERE tx_id = ? AND graph_name = 'manual_classification'",
        (tx_id,),
    )
    if account_code != "999":
        cursor.execute(
            """
            INSERT INTO workflow_checkpoints (
                tx_id, graph_name, current_node, status, state_json
            ) VALUES (?, 'manual_classification', 'user_saved', 'COMPLETED', ?)
            """,
            (tx_id, json.dumps({"account_code": account_code}, ensure_ascii=False)),
        )


def apply_cluster_classification_to_ledger(
    cursor: sqlite3.Cursor,
    cluster_key: str,
    account_code: str,
    vat_deduction_type: Optional[str] = None,
    non_deduct_reason: Optional[str] = None,
    counterparty_info: Optional[str] = None,
    learn_rule: bool = True,
    year_month: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply confirmed account classification to all unclassified ('999') rows in a merchant cluster."""
    if account_code not in ACCOUNT_CODE_NAMES or account_code == "999":
        raise ValueError(f"확정 가능한 계정과목 코드가 아닙니다: {account_code}")

    clean_ym = _validate_optional_year_month(year_month)
    resolved_name = _account_display_name(account_code)

    query = """
        SELECT tx_id, raw_merchant_name, biz_reg_no, total_amount, supply_value,
               vat_amount, vat_deduction_type, non_deduct_reason, counterparty_info
        FROM card_transactions
        WHERE account_code = '999'
          AND reconcile_status != 'CANCELED'
    """
    params: List[Any] = []
    if clean_ym:
        query += " AND transacted_at LIKE ?"
        params.append(f"{clean_ym[:4]}-{clean_ym[4:6]}-%")
    query += " ORDER BY tx_id ASC"

    cursor.execute(query, params)
    matching_rows = [
        r
        for r in cursor.fetchall()
        if build_merchant_cluster_key(r["raw_merchant_name"], r["biz_reg_no"]) == cluster_key
    ]

    updated_tx_ids: List[int] = []
    learned_variants: List[str] = []

    for row in matching_rows:
        tx_id = int(row["tx_id"])
        raw_m = str(row["raw_merchant_name"] or "")
        total_amt = int(row["total_amount"] or 0)
        was_exempt = (
            row["vat_deduction_type"] == "EXEMPT"
            and int(row["vat_amount"] or 0) == 0
            and int(row["supply_value"] or 0) == total_amt
        )

        # Also check cached merchant EXEMPT status
        if not was_exempt and row["biz_reg_no"]:
            cursor.execute(
                "SELECT tax_type_code, biz_status FROM merchants WHERE biz_reg_no = ?",
                (row["biz_reg_no"],),
            )
            m_row = cursor.fetchone()
            if m_row and m_row["tax_type_code"] == "EXEMPT":
                was_exempt = True

        res_vat = vat_deduction_type or str(row["vat_deduction_type"] or "DEDUCTIBLE")
        res_reason = non_deduct_reason if non_deduct_reason is not None else row["non_deduct_reason"]

        if account_code == "900":
            res_vat = "NON_DEDUCTIBLE"
            res_reason = "PERSONAL_USE"
        elif account_code == "813":
            res_vat = "NON_DEDUCTIBLE"
            res_reason = res_reason or "ENTERTAINMENT"
        elif account_code == "822":
            res_vat = "NON_DEDUCTIBLE"
            res_reason = res_reason or "PASSENGER_CAR"
        elif account_code == "812" and not was_exempt:
            res_vat = "NON_DEDUCTIBLE"
            res_reason = res_reason or "PASSENGER_TRANSPORT"
        elif was_exempt:
            res_vat = "EXEMPT"
            res_reason = res_reason or "SIMPLIFIED_TAX"
        elif res_vat in ("PENDING", "PENDING_CHECK"):
            res_vat = "DEDUCTIBLE"

        if was_exempt:
            sup_val, vat_val = total_amt, 0
            if account_code != "900":
                res_vat = "EXEMPT"
        else:
            sup_val, vat_val = calculate_supply_and_vat(total_amt, res_vat)

        existing_memo = str(row["counterparty_info"] or "").strip()
        explicit_memo = str(counterparty_info or "").strip()
        final_memo = (
            explicit_memo
            or existing_memo
            or generate_default_memo(
                account_code,
                raw_m,
                require_memo_prompt=False,
                allow_uncertain_merchant=True,
            )
        )
        is_veh = 1 if account_code == "822" else 0

        cursor.execute(
            """
            UPDATE card_transactions
            SET account_code = ?,
                account_name = ?,
                vat_deduction_type = ?,
                non_deduct_reason = ?,
                is_vehicle_expense = ?,
                supply_value = ?,
                vat_amount = ?,
                counterparty_info = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE tx_id = ?
            """,
            (
                account_code,
                resolved_name,
                res_vat,
                res_reason,
                is_veh,
                sup_val,
                vat_val,
                final_memo,
                tx_id,
            ),
        )
        _record_manual_marker(cursor, tx_id, account_code)
        _refresh_receipt_archived_filename(cursor, tx_id)
        sync_linked_negative_cancellations_for_tx(cursor, tx_id)
        updated_tx_ids.append(tx_id)

        if learn_rule and raw_m and not is_uncertain_item_merchant(raw_m):
            if raw_m not in learned_variants:
                learn_merchant_rule(
                    cursor,
                    merchant_name=raw_m,
                    account_code=account_code,
                    account_name=resolved_name,
                    vat_deduction_type=res_vat,
                    non_deduct_reason=res_reason,
                )
                learned_variants.append(raw_m)

    return {
        "cluster_key": cluster_key,
        "updated_tx_count": len(updated_tx_ids),
        "updated_tx_ids": updated_tx_ids,
        "learned_variants": learned_variants,
    }


async def run_batch_merchant_classification(
    cursor: sqlite3.Cursor,
    request: Optional[MerchantBatchClassifyRequest] = None,
    llm_infer_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Dict[str, Any]:
    """Run deduplicated merchant-cluster classification across active '999' ledger rows."""
    req = request or MerchantBatchClassifyRequest()
    policy = str(req.apply_policy or "").strip()
    if policy not in VALID_BATCH_APPLY_POLICIES:
        raise ValueError(
            f"지원하지 않는 apply_policy입니다: '{policy}' "
            f"(허용값: {', '.join(VALID_BATCH_APPLY_POLICIES)})"
        )
    clean_ym = _validate_optional_year_month(req.year_month)

    clusters = collect_unclassified_merchant_clusters(cursor, year_month=clean_ym)
    cursor.execute("SELECT * FROM merchant_tax_profiles")
    existing_profiles = {str(r["cluster_key"]): dict(r) for r in cursor.fetchall()}

    evaluated_clusters = 0
    auto_applied_clusters = 0
    auto_applied_tx_count = 0
    queued_clusters = 0
    queued_tx_count = 0
    skipped_clusters = 0
    items_out: List[Dict[str, Any]] = []

    for cluster in clusters[: req.max_clusters]:
        c_key = cluster["cluster_key"]
        existing = existing_profiles.get(c_key)
        if (
            existing
            and not req.force_reanalyze
            and existing.get("review_status") in ("DISMISSED",)
        ):
            skipped_clusters += 1
            continue

        evaluated_clusters += 1
        if llm_infer_fn is not None:
            raw_cand = llm_infer_fn(cluster)
            suggestion = await raw_cand if inspect.isawaitable(raw_cand) else dict(raw_cand)
        elif policy == "deterministic_only":
            suggestion = offline_infer_merchant_profile(
                cursor,
                merchant_name=cluster["canonical_merchant_name"],
                total_amount=cluster["sample_amount"],
                biz_reg_no=cluster["biz_reg_no"],
                biz_category=cluster["biz_category"],
                biz_item=cluster["biz_item"],
                item_hint=cluster["sample_memo"],
            )
        else:
            # First check deterministic 0-cost rule/industry match before calling Gemini
            det = offline_infer_merchant_profile(
                cursor,
                merchant_name=cluster["canonical_merchant_name"],
                total_amount=cluster["sample_amount"],
                biz_reg_no=cluster["biz_reg_no"],
                biz_category=cluster["biz_category"],
                biz_item=cluster["biz_item"],
                item_hint=cluster["sample_memo"],
            )
            if det["inference_source"] in ("RULE_ENGINE", "HOMETAX_INDUSTRY") and det["account_code"] != "999":
                suggestion = det
            else:
                suggestion = await call_gemini_merchant_agent(
                    cursor,
                    merchant_name=cluster["canonical_merchant_name"],
                    total_amount=cluster["sample_amount"],
                    biz_reg_no=cluster["biz_reg_no"],
                    biz_category=cluster["biz_category"],
                    biz_item=cluster["biz_item"],
                    item_hint=cluster["sample_memo"],
                    use_search_grounding=req.use_search_grounding,
                    transport=transport,
                )

        sug_code = str(suggestion.get("account_code") or "999").strip()
        sug_conf = float(suggestion.get("confidence") or 0.0)
        can_auto = (
            policy in ("auto_high_confidence", "deterministic_only")
            and can_auto_apply_suggestion(
                account_code=sug_code,
                merchant_name=cluster["canonical_merchant_name"],
                confidence=sug_conf,
                confidence_threshold=req.confidence_threshold,
            )
        )

        if can_auto:
            applied = apply_cluster_classification_to_ledger(
                cursor,
                cluster_key=c_key,
                account_code=sug_code,
                vat_deduction_type=suggestion.get("vat_deduction_type"),
                non_deduct_reason=suggestion.get("non_deduct_reason"),
                counterparty_info=suggestion.get("counterparty_info"),
                learn_rule=True,
                year_month=clean_ym,
            )
            _save_cluster_profile_suggestion(cursor, cluster, suggestion, "AUTO_APPLIED")
            auto_applied_clusters += 1
            auto_applied_tx_count += applied["updated_tx_count"]
            final_status = "AUTO_APPLIED"
        else:
            _save_cluster_profile_suggestion(cursor, cluster, suggestion, "PENDING_REVIEW")
            queued_clusters += 1
            queued_tx_count += int(cluster["tx_count"])
            final_status = "PENDING_REVIEW"

        items_out.append(
            {
                "cluster_key": c_key,
                "canonical_merchant_name": cluster["canonical_merchant_name"],
                "variant_names": cluster["variant_names"],
                "tx_count": cluster["tx_count"],
                "total_amount_sum": cluster["total_amount_sum"],
                "suggested_account_code": sug_code,
                "suggested_account_name": _account_display_name(sug_code),
                "suggested_vat_type": suggestion.get("vat_deduction_type"),
                "suggested_memo": suggestion.get("counterparty_info"),
                "inferred_industry": suggestion.get("inferred_industry"),
                "confidence": round(sug_conf, 2),
                "inference_source": suggestion.get("inference_source"),
                "grounding_summary": suggestion.get("grounding_summary"),
                "grounding_sources": suggestion.get("grounding_sources") or [],
                "review_status": final_status,
            }
        )

    prof = get_company_profile()
    return {
        "status": "completed",
        "company_id": prof["company_id"],
        "company_name": prof["company_name"],
        "apply_policy": policy,
        "use_search_grounding": bool(req.use_search_grounding),
        "total_unclassified_clusters": len(clusters),
        "evaluated_clusters": evaluated_clusters,
        "auto_applied_clusters": auto_applied_clusters,
        "auto_applied_tx_count": auto_applied_tx_count,
        "queued_clusters": queued_clusters,
        "queued_tx_count": queued_tx_count,
        "skipped_clusters": skipped_clusters,
        "items": items_out,
    }


def list_merchant_classification_queue(
    cursor: sqlite3.Cursor,
    status_filter: str = "ALL",
    year_month: Optional[str] = None,
) -> Dict[str, Any]:
    """List unclassified merchant clusters merged with persisted AI/industry recommendations."""
    clean_filter = str(status_filter or "ALL").strip().upper()
    if clean_filter not in VALID_QUEUE_STATUS_FILTERS:
        raise ValueError(
            f"지원하지 않는 status_filter입니다: '{status_filter}' "
            f"(허용값: {', '.join(VALID_QUEUE_STATUS_FILTERS)})"
        )
    clean_ym = _validate_optional_year_month(year_month)

    live_clusters = collect_unclassified_merchant_clusters(cursor, year_month=clean_ym)
    live_map = {c["cluster_key"]: c for c in live_clusters}

    cursor.execute("SELECT * FROM merchant_tax_profiles ORDER BY updated_at DESC")
    profile_rows = [dict(r) for r in cursor.fetchall()]
    profile_map = {str(r["cluster_key"]): r for r in profile_rows}

    merged_items: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()

    # 1. All currently active 999 clusters
    for c_key, cluster in live_map.items():
        seen_keys.add(c_key)
        prof = profile_map.get(c_key)
        if prof and prof.get("suggested_account_code"):
            raw_status = str(prof.get("review_status") or "PENDING_REVIEW")
            eff_status = (
                "PENDING_REVIEW"
                if raw_status in ("AUTO_APPLIED", "APPROVED")
                else raw_status
            )
            try:
                sources = json.loads(str(prof.get("grounding_sources_json") or "[]"))
            except json.JSONDecodeError:
                sources = []
            sug_code = str(prof.get("suggested_account_code") or "999")
            merged_items.append(
                {
                    "cluster_key": c_key,
                    "canonical_merchant_name": cluster["canonical_merchant_name"],
                    "variant_names": cluster["variant_names"],
                    "biz_reg_no": cluster["biz_reg_no"] or prof.get("biz_reg_no"),
                    "biz_category": cluster["biz_category"] or prof.get("biz_category"),
                    "biz_item": cluster["biz_item"] or prof.get("biz_item"),
                    "is_uncertain_merchant": cluster["is_uncertain_merchant"],
                    "active_999_tx_count": cluster["tx_count"],
                    "total_amount_sum": cluster["total_amount_sum"],
                    "inferred_industry": prof.get("inferred_industry"),
                    "suggested_account_code": sug_code,
                    "suggested_account_name": _account_display_name(sug_code),
                    "suggested_vat_type": prof.get("suggested_vat_type") or "DEDUCTIBLE",
                    "suggested_non_deduct_reason": prof.get("suggested_non_deduct_reason"),
                    "suggested_memo": prof.get("suggested_memo"),
                    "confidence": float(prof.get("confidence") or 0.0),
                    "inference_source": prof.get("inference_source") or "UNANALYZED",
                    "grounding_summary": prof.get("grounding_summary"),
                    "grounding_sources": sources if isinstance(sources, list) else [],
                    "review_status": eff_status,
                    "updated_at": prof.get("updated_at"),
                }
            )
        else:
            merged_items.append(
                {
                    "cluster_key": c_key,
                    "canonical_merchant_name": cluster["canonical_merchant_name"],
                    "variant_names": cluster["variant_names"],
                    "biz_reg_no": cluster["biz_reg_no"],
                    "biz_category": cluster["biz_category"],
                    "biz_item": cluster["biz_item"],
                    "is_uncertain_merchant": cluster["is_uncertain_merchant"],
                    "active_999_tx_count": cluster["tx_count"],
                    "total_amount_sum": cluster["total_amount_sum"],
                    "inferred_industry": (
                        f"홈택스 업종: {cluster['biz_category'] or '-'} / {cluster['biz_item'] or '-'}"
                        if (cluster["biz_category"] or cluster["biz_item"])
                        else None
                    ),
                    "suggested_account_code": "999",
                    "suggested_account_name": "미분류",
                    "suggested_vat_type": "PENDING",
                    "suggested_non_deduct_reason": None,
                    "suggested_memo": cluster["sample_memo"],
                    "confidence": 0.0,
                    "inference_source": "UNANALYZED",
                    "grounding_summary": None,
                    "grounding_sources": [],
                    "review_status": "UNANALYZED",
                    "updated_at": None,
                }
            )

    # 2. Historical AUTO_APPLIED / APPROVED profiles that currently have 0 remaining 999 rows
    for p_row in profile_rows:
        c_key = str(p_row["cluster_key"])
        if c_key in seen_keys:
            continue
        r_status = str(p_row.get("review_status") or "UNANALYZED")
        if r_status not in ("AUTO_APPLIED", "APPROVED"):
            continue
        try:
            sources = json.loads(str(p_row.get("grounding_sources_json") or "[]"))
        except json.JSONDecodeError:
            sources = []
        sug_code = str(p_row.get("suggested_account_code") or "830")
        merged_items.append(
            {
                "cluster_key": c_key,
                "canonical_merchant_name": p_row["canonical_merchant_name"],
                "variant_names": [p_row["canonical_merchant_name"]],
                "biz_reg_no": p_row.get("biz_reg_no"),
                "biz_category": p_row.get("biz_category"),
                "biz_item": p_row.get("biz_item"),
                "is_uncertain_merchant": is_uncertain_item_merchant(
                    p_row["canonical_merchant_name"]
                ),
                "active_999_tx_count": 0,
                "total_amount_sum": int(p_row.get("total_amount_sum") or 0),
                "inferred_industry": p_row.get("inferred_industry"),
                "suggested_account_code": sug_code,
                "suggested_account_name": _account_display_name(sug_code),
                "suggested_vat_type": p_row.get("suggested_vat_type") or "DEDUCTIBLE",
                "suggested_non_deduct_reason": p_row.get("suggested_non_deduct_reason"),
                "suggested_memo": p_row.get("suggested_memo"),
                "confidence": float(p_row.get("confidence") or 0.0),
                "inference_source": p_row.get("inference_source") or "USER_CONFIRMED",
                "grounding_summary": p_row.get("grounding_summary"),
                "grounding_sources": sources if isinstance(sources, list) else [],
                "review_status": r_status,
                "updated_at": p_row.get("updated_at"),
            }
        )

    counts_by_status = {st: 0 for st in VALID_QUEUE_STATUS_FILTERS if st != "ALL"}
    for it in merged_items:
        st_val = str(it["review_status"])
        if st_val in counts_by_status:
            counts_by_status[st_val] += 1

    filtered = (
        merged_items
        if clean_filter == "ALL"
        else [it for it in merged_items if it["review_status"] == clean_filter]
    )
    prof_meta = get_company_profile()
    return {
        "company_id": prof_meta["company_id"],
        "company_name": prof_meta["company_name"],
        "status_filter": clean_filter,
        "total_active_999_clusters": len(live_clusters),
        "total_active_999_tx_count": sum(int(c["tx_count"]) for c in live_clusters),
        "counts_by_status": counts_by_status,
        "count": len(filtered),
        "items": filtered,
    }


def review_merchant_classification_clusters(
    cursor: sqlite3.Cursor,
    request: MerchantClusterReviewRequest,
) -> Dict[str, Any]:
    """Execute user review action ('approve', 'exclude_900', or 'dismiss') on merchant clusters."""
    action = str(request.action or "").strip().lower()
    if action not in VALID_REVIEW_ACTIONS:
        raise ValueError(
            f"지원하지 않는 검토 action입니다: '{request.action}' "
            f"(허용값: {', '.join(VALID_REVIEW_ACTIONS)})"
        )

    clean_keys = [str(k).strip() for k in request.cluster_keys if str(k).strip()]
    if not clean_keys:
        raise ValueError("최소 1개 이상의 cluster_key가 필요합니다.")

    cursor.execute("SELECT * FROM merchant_tax_profiles")
    prof_map = {str(r["cluster_key"]): dict(r) for r in cursor.fetchall()}
    live_map = {c["cluster_key"]: c for c in collect_unclassified_merchant_clusters(cursor)}

    processed_clusters = 0
    updated_tx_total = 0
    results: List[Dict[str, Any]] = []

    for c_key in clean_keys:
        prof = prof_map.get(c_key)
        live = live_map.get(c_key)
        if prof is None and live is None:
            continue

        canon_name = (
            live["canonical_merchant_name"]
            if live
            else str(prof["canonical_merchant_name"])
        )
        norm_core = (
            live["normalized_core_name"]
            if live
            else str(prof["normalized_core_name"])
        )

        if action == "dismiss":
            if prof is not None:
                cursor.execute(
                    """
                    UPDATE merchant_tax_profiles
                    SET review_status = 'DISMISSED',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE cluster_key = ?
                    """,
                    (c_key,),
                )
            else:
                cursor.execute(
                    """
                    INSERT INTO merchant_tax_profiles (
                        cluster_key, biz_reg_no, canonical_merchant_name, normalized_core_name,
                        biz_category, biz_item, review_status, tx_count, total_amount_sum
                    ) VALUES (?, ?, ?, ?, ?, ?, 'DISMISSED', ?, ?)
                    """,
                    (
                        c_key,
                        live["biz_reg_no"],
                        canon_name[:100],
                        norm_core[:100],
                        live["biz_category"],
                        live["biz_item"],
                        live["tx_count"],
                        live["total_amount_sum"],
                    ),
                )
            processed_clusters += 1
            results.append(
                {
                    "cluster_key": c_key,
                    "review_status": "DISMISSED",
                    "updated_tx_count": 0,
                }
            )
            continue

        if action == "exclude_900":
            target_code = "900"
            target_vat = "NON_DEDUCTIBLE"
            target_reason = "PERSONAL_USE"
            target_memo = request.counterparty_info or generate_default_memo("900", canon_name)
        else:
            # action == "approve"
            target_code = (
                str(request.account_code).strip()
                if request.account_code
                else str((prof or {}).get("suggested_account_code") or "")
            )
            if not target_code or target_code == "999" or target_code not in ACCOUNT_CODE_NAMES:
                raise ValueError(
                    f"클러스터 '{canon_name}' 승인 시 확정할 계정과목(999 제외)을 선택해야 합니다."
                )
            target_vat = request.vat_deduction_type or (prof or {}).get("suggested_vat_type")
            target_reason = (
                request.non_deduct_reason
                if request.non_deduct_reason is not None
                else (prof or {}).get("suggested_non_deduct_reason")
            )
            target_memo = (
                request.counterparty_info
                if request.counterparty_info is not None
                else (prof or {}).get("suggested_memo")
            )
            if target_code == "813" and not str(target_memo or "").strip():
                raise ValueError(
                    f"클러스터 '{canon_name}'을 813 기업업무추진비로 승인하려면 참석자·거래처 적요가 필수입니다."
                )

        applied = apply_cluster_classification_to_ledger(
            cursor,
            cluster_key=c_key,
            account_code=target_code,
            vat_deduction_type=target_vat,
            non_deduct_reason=target_reason,
            counterparty_info=target_memo,
            learn_rule=bool(request.learn_rule),
        )
        updated_tx_total += applied["updated_tx_count"]
        processed_clusters += 1

        cursor.execute(
            """
            INSERT INTO merchant_tax_profiles (
                cluster_key, biz_reg_no, canonical_merchant_name, normalized_core_name,
                biz_category, biz_item, suggested_account_code, suggested_account_name,
                suggested_vat_type, suggested_non_deduct_reason, suggested_memo,
                confidence, inference_source, review_status, tx_count, total_amount_sum, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 'USER_CONFIRMED', 'APPROVED', ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(cluster_key) DO UPDATE SET
                suggested_account_code = excluded.suggested_account_code,
                suggested_account_name = excluded.suggested_account_name,
                suggested_vat_type = excluded.suggested_vat_type,
                suggested_non_deduct_reason = excluded.suggested_non_deduct_reason,
                suggested_memo = COALESCE(excluded.suggested_memo, merchant_tax_profiles.suggested_memo),
                confidence = 1.0,
                inference_source = 'USER_CONFIRMED',
                review_status = 'APPROVED',
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                c_key,
                (live or prof or {}).get("biz_reg_no"),
                canon_name[:100],
                norm_core[:100],
                (live or prof or {}).get("biz_category"),
                (live or prof or {}).get("biz_item"),
                target_code,
                _account_display_name(target_code),
                target_vat or ("NON_DEDUCTIBLE" if target_code in ("900", "813", "822") else "DEDUCTIBLE"),
                target_reason,
                target_memo,
                int((live or prof or {}).get("tx_count") or applied["updated_tx_count"]),
                int((live or prof or {}).get("total_amount_sum") or 0),
            ),
        )
        results.append(
            {
                "cluster_key": c_key,
                "canonical_merchant_name": canon_name,
                "account_code": target_code,
                "account_name": _account_display_name(target_code),
                "review_status": "APPROVED",
                "updated_tx_count": applied["updated_tx_count"],
                "learned_variants": applied["learned_variants"],
            }
        )

    prof_meta = get_company_profile()
    return {
        "status": "reviewed",
        "company_id": prof_meta["company_id"],
        "company_name": prof_meta["company_name"],
        "action": action,
        "processed_clusters": processed_clusters,
        "updated_tx_count": updated_tx_total,
        "results": results,
    }
