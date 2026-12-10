"""G2BCnstwkAdapter (공사 전용 3종 API) 유닛 테스트."""
from datetime import date
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.adapters.g2b_cnstwk import (
    G2BCnstwkAdapter,
    parse_corp_list,
    parse_dminstt_list,
    validate_data_go_kr_json_response,
)
from src.http_client import NonRetryableAPIError, RetryableResponseError


@pytest.fixture
def adapter():
    return G2BCnstwkAdapter(api_key="abc%2Bdef", rate_limit=0.0)


def _resp(text: str, status: int = 200) -> MagicMock:
    r = MagicMock()
    r.text = text
    r.status_code = status
    return r


# ── 키 unquote & 게이트웨이 응답 검증 ────────────────────────────────────────

def test_unquotes_encoded_api_key(adapter):
    assert adapter.api_key == "abc+def"


def test_validate_xml_gateway_retryable_rate_limit():
    xml = (
        "<OpenAPI_ServiceResponse><cmmMsgHeader>"
        "<errMsg>SERVICE ERROR</errMsg>"
        "<returnAuthMsg>LIMITED_NUMBER_OF_SERVICE_REQUESTS_PER_SECOND_EXCEEDS_ERROR</returnAuthMsg>"
        "<returnReasonCode>23</returnReasonCode>"
        "</cmmMsgHeader></OpenAPI_ServiceResponse>"
    )
    with pytest.raises(RetryableResponseError) as exc:
        validate_data_go_kr_json_response(_resp(xml), "G2B")
    assert exc.value.is_rate_limit is True


def test_validate_xml_gateway_non_retryable_auth():
    xml = (
        "<OpenAPI_ServiceResponse><cmmMsgHeader>"
        "<returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
        "<returnReasonCode>30</returnReasonCode>"
        "</cmmMsgHeader></OpenAPI_ServiceResponse>"
    )
    with pytest.raises(NonRetryableAPIError) as exc:
        validate_data_go_kr_json_response(_resp(xml), "G2B")
    assert exc.value.code == "30"
    assert "활용신청" in str(exc.value)


def test_validate_json_response_error_code():
    body = '{"response": {"header": {"resultCode": "07", "resultMsg": "입력범위값 초과"}}}'
    with pytest.raises(NonRetryableAPIError) as exc:
        validate_data_go_kr_json_response(_resp(body), "G2B")
    assert exc.value.code == "07"


def test_validate_html_maintenance_is_retryable():
    with pytest.raises(RetryableResponseError):
        validate_data_go_kr_json_response(_resp("<html><body>점검중</body></html>"), "G2B")


# ── caret 리스트 파싱 (dminsttList / corpList) ────────────────────────────────

def test_parse_dminstt_list():
    name, code = parse_dminstt_list("[1^5270000^국가철도공단^홍길동^042-607-1234]")
    assert name == "국가철도공단"
    assert code == "5270000"


def test_parse_corp_list_10field_joint():
    raw = (
        "[1^계약상대자^주계약자^현대건설(주)^윤영준^60^02-111-2222^서울^Y^101-81-16293]"
        "[2^계약상대자^공동수급자^대우건설(주)^백정완^40^02-333-4444^서울^N^104-81-58180]"
    )
    rep, bizno, summary, is_joint = parse_corp_list(raw)
    assert rep == "현대건설(주)"
    assert bizno == "101-81-16293"
    assert is_joint is True
    assert "현대건설(주)(60%)" in summary
    assert "대우건설(주)(40%)" in summary


def test_parse_corp_list_compact_single():
    rep, bizno, summary, is_joint = parse_corp_list("[1^Y^삼성물산(주)^오세철^100^468-85-00111]")
    assert rep == "삼성물산(주)"
    assert bizno == "468-85-00111"
    assert is_joint is False
    assert summary is None


# ── 7일 분할 호출 & v2→v1 자동 폴백 ──────────────────────────────────────────

def test_fetch_notices_splits_7day_windows(adapter):
    with patch.object(adapter, "_request_bid_window", return_value=iter([])) as mock_req:
        list(adapter.fetch_notices(date(2026, 6, 1), date(2026, 6, 30)))
    # 30일 → 7+7+7+7+2 = 5회
    assert mock_req.call_count == 5
    first_params = mock_req.call_args_list[0].args[0]
    assert first_params["inqryDiv"] == "1"
    assert first_params["inqryBgnDt"] == "202606010000"
    assert first_params["inqryEndDt"] == "202606072359"


def test_bid_v2_falls_back_to_v1_on_404(adapter):
    r404 = MagicMock()
    r404.status_code = 404
    err404 = requests.HTTPError("404", response=r404)
    with patch.object(adapter, "_request_pages", side_effect=[err404, iter([{"bidNtceNo": "N1"}])]) as mock_req:
        rows = list(adapter._request_bid_window({"inqryDiv": "1"}))
    assert rows == [{"bidNtceNo": "N1"}]
    assert adapter._use_bid_v1 is True
    assert mock_req.call_count == 2
    assert "BidPublicInfoService02" in mock_req.call_args_list[0].args[0]
    assert mock_req.call_args_list[1].args[0].endswith("/BidPublicInfoService")


def test_bid_v2_does_not_fallback_on_auth_error_30(adapter):
    with patch.object(adapter, "_request_pages",
                      side_effect=NonRetryableAPIError("unregistered", code="30")):
        with pytest.raises(NonRetryableAPIError):
            list(adapter._request_bid_window({"inqryDiv": "1"}))
    assert adapter._use_bid_v1 is False


# ── normalize / normalize_award / normalize_contract ──────────────────────────

def test_normalize_cnstwk_notice_and_tier(adapter):
    raw = {
        "bidNtceNo": "R26BK00001234",
        "bidNtceOrd": "001",
        "bidNtceNm": "GTX-B 노선 노반신설 건설공사(계속비)",
        "mainCnsttyNm": "토목건축공사업",
        "presmptPrce": "45000000000",
        "sucsfbidMthdNm": "종합심사낙찰제",
        "cntrctCnclsMthdNm": "제한경쟁",
        "ntceKindNm": "변경공고",
        "dminsttNm": "국가철도공단",
        "ntceInsttNm": "조달청",
        "bidNtceDt": "2026-06-05 10:00:00",
    }
    n = adapter.normalize(raw)
    assert n["source"] == "g2b"
    assert n["notice_id"] == "g2b:R26BK00001234:1"
    assert n["work_type"] == "공사"
    assert n["construction_type"] == "종합"
    assert n["is_long_term_continuing"] is True
    assert n["estimated_price"] == 45_000_000_000
    assert n["demand_inst"] == "국가철도공단"
    assert n["notice_inst"] == "조달청"
    assert "종합심사낙찰제" in n["bid_method"]
    assert n["guarantee_tier"] == "의무(법정)"
    assert "R26BK00001234" in n["notice_url"]


def test_normalize_blocks_supervision_service_false_positive(adapter):
    raw = {
        "bidNtceNo": "R26BK99999999",
        "bidNtceNm": "○○주택건설공사 감리자 모집공고",
        "presmptPrce": "30200000000",
    }
    n = adapter.normalize(raw)
    assert n["work_type"] == "용역"
    assert adapter.passes_filter(n) is False


def test_normalize_award(adapter):
    raw = {
        "bidNtceNo": "R26BK00001234",
        "bidwinnrNm": "현대건설(주)",
        "bidwinnrBizno": "101-81-16293",
        "sucsfbidAmt": "38500000000",
        "sucsfbidRate": "85.55",
        "rlOpengDt": "2026-07-20 11:00:00",
    }
    a = adapter.normalize_award(raw)
    assert a["source"] == "g2b"
    assert a["notice_no"] == "R26BK00001234"
    assert a["bidder_name"] == "현대건설(주)"
    assert a["award_price"] == 38_500_000_000
    assert a["award_rate"] == pytest.approx(85.55)
    assert a["winner_status"] == "낙찰"


def test_fetch_awards_scoped_keeps_large_cross_month_awards(adapter):
    rows = [
        {"bidNtceNo": "OLD-BIG", "sucsfbidAmt": "25000000000"},   # 과거 공고지만 250억 → 보관!
        {"bidNtceNo": "KNOWN-1", "sucsfbidAmt": "9000000000"},    # 알려진 공고 → 보관!
        {"bidNtceNo": "OTHER-SMALL", "sucsfbidAmt": "500000000"}, # 무관 소액 → 제외
    ]
    with patch.object(adapter, "fetch_awards", return_value=iter(rows)):
        got = list(adapter.fetch_awards_scoped({"KNOWN-1"}, date(2026, 6, 1), date(2026, 6, 7)))
    assert [r["bidNtceNo"] for r in got] == ["OLD-BIG", "KNOWN-1"]


def test_normalize_contract_full(adapter):
    raw = {
        "untyCntrctNo": "U-2026-01",
        "dcsnCntrctNo": "C-2026-01",
        "ntceNo": "R26BK00001234",
        "cnstwkNm": "국도 4차로 확장공사(1차)",
        "thtmCntrctAmt": "4500000000",
        "totCntrctAmt": "38000000000",
        "cntrctDate": "2026-08-15",
        "cntrctCnclsMthdNm": "제한경쟁",
        "lngtrmCtnuDivNm": "장기계속",
        "cmmnCntrctYn": "Y",
        "dminsttList": "[1^1613000^국토교통부 부산지방국토관리청^담당자^051-111-2222]",
        "corpList": (
            "[1^계약상대자^주계약자^현대건설(주)^홍길동^70^02-1^서울^Y^101-81-16293]"
            "[2^계약상대자^공동수급자^DL이앤씨(주)^김철수^30^02-2^서울^N^676-87-01904]"
        ),
        "cbgnDate": "2026-09-01",
        "ttalCcmplDate": "2029-08-31",
        "cntrctChgOrd": "0",
    }
    assert adapter.is_large_construction_contract(raw) is True
    c = adapter.normalize_contract(raw)
    assert c["source"] == "g2b"
    assert c["demand_inst"] == "국토교통부 부산지방국토관리청"
    assert c["contractor_name"] == "현대건설(주)"
    assert c["contractor_bizno"] == "101-81-16293"
    assert c["is_joint_contract"] is True
    assert "DL이앤씨(주)(30%)" in c["joint_contractors"]
    assert c["contract_price"] == 4_500_000_000
    assert c["total_contract_price"] == 38_000_000_000
    assert c["guarantee_tier"] == "의무(법정)"
    assert c["contract_period"] == "2026-09-01~2029-08-31"
