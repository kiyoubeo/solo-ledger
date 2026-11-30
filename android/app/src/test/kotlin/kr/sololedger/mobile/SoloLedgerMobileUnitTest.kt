package kr.sololedger.mobile

import kr.sololedger.mobile.data.LedgerTransaction
import kr.sololedger.mobile.data.SoloLedgerCatalog
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SoloLedgerMobileUnitTest {
  @Test
  fun catalogAccountsAlignWithBackendAccountCatalog() {
    val codes = SoloLedgerCatalog.accounts.map { it.code }
    assertEquals(
      listOf("501", "511", "811", "812", "813", "821", "822", "826", "830", "831", "212", "900", "999"),
      codes,
    )
    val excludedTx =
      LedgerTransaction(
        txId = 1,
        cardLast4 = "2949",
        cardLabel = "우리법인(2949)",
        approvalNo = null,
        transactedAt = "2026-11-29 12:00:00",
        rawMerchantName = "사적사용가맹점",
        bizRegNo = null,
        totalAmount = 10000,
        supplyValue = 9091,
        vatAmount = 909,
        accountCode = "900",
        accountName = "경비제외",
        vatDeductionType = "NON_DEDUCTIBLE",
        nonDeductReason = "PERSONAL_USE",
        counterpartyInfo = null,
        reconcileStatus = "SMS_ONLY",
        archivedFileName = null,
      )
    assertFalse(excludedTx.needsAttention)
  }
  @Test
  fun normalizeServerUrlAddsHttpAndStripsTrailingSlash() {
    assertEquals("http://100.64.0.10:8000", SoloLedgerCatalog.normalizeServerUrl("100.64.0.10:8000/"))
    assertEquals("https://ledger.example.com", SoloLedgerCatalog.normalizeServerUrl("https://ledger.example.com/"))
    assertEquals("", SoloLedgerCatalog.normalizeServerUrl("   "))
    assertTrue(SoloLedgerCatalog.DEFAULT_CLOUD_SERVER_URL.startsWith("https://"))
    assertEquals("personal", SoloLedgerCatalog.normalizeCompanyId("personal"))
    assertEquals("personal", SoloLedgerCatalog.normalizeCompanyId("이스케이프디"))
    assertEquals("corporate", SoloLedgerCatalog.normalizeCompanyId("corporate"))
    assertEquals("corporate", SoloLedgerCatalog.normalizeCompanyId(null))
    assertTrue(SoloLedgerCatalog.companyDisplayName("personal").contains("이스케이프디"))
    assertTrue(SoloLedgerCatalog.companyDisplayName("corporate").contains("디자인도하다"))
  }

  @Test
  fun formatBizRegNoFormats10DigitsAndMarketplaceSeller() {
    assertEquals("120-88-00767", SoloLedgerCatalog.formatBizRegNo("1208800767", null))
    assertTrue(SoloLedgerCatalog.formatBizRegNo(null, "오픈마켓상사").contains("입점판매자: 오픈마켓상사"))
  }

  @Test
  fun wooriPushFilterSeparatesRealApprovalsFromAds() {
    assertTrue(SoloLedgerCatalog.isWooriOrTargetCardPackage("com.wooricard.smartapp"))
    assertFalse(SoloLedgerCatalog.isWooriOrTargetCardPackage("com.kakao.talk"))

    assertTrue(
      SoloLedgerCatalog.isPromotionalPush(
        "[광고] 우리WON카드 이벤트",
        "지금 이벤트 응모하면 30,000원 캐시백 혜택!"
      )
    )
    assertFalse(
      SoloLedgerCatalog.isPromotionalPush(
        "[우리카드] 승인알림",
        "우리(6534)승인 18,500원 일시불 11/05 12:30 스타벅스 여의도점"
      )
    )
  }
}
