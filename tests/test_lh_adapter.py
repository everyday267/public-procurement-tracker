"""LHAdapter 유닛 테스트 (실행계획 §2.6, G-4 보강).

실제 API 호출 없이 fixture(tests/fixtures/lh/*.xml) 기반으로
XML 파싱 / normalize_notice·award·contract 매핑 / 필터 / 페이지네이션 검증.
"""
import pytest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree as ET

from src.adapters.lh import LHAdapter
from src.adapters.base import CONSTRUCTION_MIN_PRICE

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "lh"


@pytest.fixture
def adapter():
    return LHAdapter(service_key="test-key")


def _fixture_root(name: str) -> ET.Element:
    return ET.fromstring((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _fixture_items(adapter, name: str) -> list:
    return adapter._items(_fixture_root(name))


def _mock_response(text: str) -> MagicMock:
    resp = MagicMock()
    resp.text = text
    return resp


# ------------------------------------------------------------------ #
# 생성자 / XML 파싱                                                    #
# ------------------------------------------------------------------ #

def test_requires_api_key(monkeypatch):
    monkeypatch.delenv("LH_API_KEY", raising=False)
    with pytest.raises(ValueError):
        LHAdapter()


def test_items_parses_fixture(adapter):
    items = _fixture_items(adapter, "notices.xml")
    assert len(items) == 2
    assert items[0]["bidNum"] == "2026-LH-0001"
    assert items[0]["presmtPrc"] == "12000000000"
    assert items[1]["presmtPrc"] == ""   # 빈 태그 → 빈 문자열


# ------------------------------------------------------------------ #
# normalize_notice                                                     #
# ------------------------------------------------------------------ #

def test_normalize_notice_basic(adapter):
    raw = _fixture_items(adapter, "notices.xml")[0]
    n = adapter.normalize_notice(raw)
    assert n["source"] == "lh"
    assert n["notice_id"] == "lh:2026-LH-0001:1"
    assert n["notice_no"] == "2026-LH-0001"
    assert n["title"].startswith("○○지구")
    assert n["work_type"] == "공사"
    assert n["construction_type"] == "종합"          # req1LicGbNm=종합
    assert n["is_long_term_continuing"] is True      # 공고명에 "장기계속"
    assert n["bid_method"] == "종합심사낙찰제"
    assert n["estimated_price"] == 12_000_000_000
    assert n["vat_included"] is True                 # addtTax > 0
    assert n["posted_at"] == "20260601"
    assert n["bid_open_at"] == "2026-06-20T14:00:00"
    assert n["status"] == "공고중"
    assert n["zone_hq"] == "경기남부"
    assert n["source_hash"]


def test_normalize_notice_license_and_restrictions(adapter):
    raw = _fixture_items(adapter, "notices.xml")[0]
    n = adapter.normalize_notice(raw)
    assert n["license_conditions"] == [{
        "seq": 1, "type": "종합", "group": "건축공사업",
        "condition": "단독", "licenses": ["건축공사업"],
    }]
    assert n["vendor_restrictions"] == ["지역제한(경기)"]


def test_normalize_notice_unpriced(adapter):
    """추정가격 빈값 → None (unpriced 격리 대상)."""
    raw = _fixture_items(adapter, "notices.xml")[1]
    n = adapter.normalize_notice(raw)
    assert n["estimated_price"] is None
    assert n["vat_included"] is False
    assert n["construction_type"] == "전문"
    assert n["is_long_term_continuing"] is False
    assert adapter.passes_filter(n) is False


def test_passes_filter_threshold(adapter):
    assert adapter.passes_filter({"estimated_price": CONSTRUCTION_MIN_PRICE}) is True
    assert adapter.passes_filter({"estimated_price": CONSTRUCTION_MIN_PRICE - 1}) is False
    assert adapter.passes_filter({"estimated_price": None}) is False


# ------------------------------------------------------------------ #
# normalize_award / normalize_contract                                 #
# ------------------------------------------------------------------ #

def test_normalize_award(adapter):
    raw = _fixture_items(adapter, "awards.xml")[0]
    a = adapter.normalize_award(raw)
    assert a["source"] == "lh"
    assert a["notice_no"] == "2026-LH-0001"
    assert a["bidder_name"] == "한국건설(주)"
    assert a["bidder_biz_no"] == "123-45-67890"
    assert a["award_price"] == 11_500_000_000
    assert a["award_rate"] == 95.83
    assert a["awarded_at"] == "2026-06-20T14:00:00"
    assert a["winner_status"] == "낙찰"
    assert a["expect_price"] == 12_000_000_000
    assert a["design_price"] == 12_100_000_000
    assert a["base_price"] == 11_900_000_000
    assert a["lot_num1"] == "3"


def test_normalize_contract(adapter):
    raw = _fixture_items(adapter, "contracts.xml")[0]
    c = adapter.normalize_contract(raw)
    assert c["source"] == "lh"
    assert c["notice_no"] == "2026-LH-0001"
    assert c["contract_name"] == "○○지구 아파트 건설공사 1공구"
    assert c["contract_price"] == 11_500_000_000
    assert c["contracted_at"] == "2026-07-01"
    assert c["contract_method"] == "장기계속"
    assert c["contractor_name"] == "한국건설(주)"
    assert c["contractor_type"] == "대표사"
    assert c["start_date"] == "2026-07-15"
    assert c["end_date"] == "2029-07-14"


# ------------------------------------------------------------------ #
# 페이지네이션 / fetch 파라미터                                        #
# ------------------------------------------------------------------ #

def _page_xml(items_xml: str, total: int) -> str:
    return f"""<response><header><resultCode>00</resultCode></header>
    <body><items>{items_xml}</items><totalCount>{total}</totalCount></body></response>"""


def test_paginate_two_pages(adapter):
    pages = [
        _mock_response(_page_xml("<item><bidNum>N1</bidNum></item>"
                                 "<item><bidNum>N2</bidNum></item>", 3)),
        _mock_response(_page_xml("<item><bidNum>N3</bidNum></item>", 3)),
    ]
    with patch("src.adapters.lh.get_with_retry", side_effect=pages) as mock_get:
        rows = list(adapter._paginate("OpenBidInfoList", {}, page_size=2))
    assert [r["bidNum"] for r in rows] == ["N1", "N2", "N3"]
    assert mock_get.call_count == 2
    assert mock_get.call_args_list[1].args[1]["pageNo"] == 2


def test_fetch_notices_date_params(adapter):
    with patch("src.adapters.lh.get_with_retry",
               return_value=_mock_response(_page_xml("", 0))) as mock_get:
        list(adapter.fetch_notices(date(2026, 6, 1), date(2026, 6, 30)))
    params = mock_get.call_args.args[1]
    assert params["tndrbidRegDtStart"] == "20260601"
    assert params["tndrbidRegDtEnd"] == "20260630"
    assert params["serviceKey"] == "test-key"


# ------------------------------------------------------------------ #
# health_check                                                         #
# ------------------------------------------------------------------ #

def test_health_check_ok(adapter):
    with patch("src.adapters.lh.get_with_retry",
               return_value=_mock_response(_page_xml("", 0))):
        assert adapter.health_check() is True


def test_health_check_fail(adapter):
    with patch("src.adapters.lh.get_with_retry", side_effect=ConnectionError):
        assert adapter.health_check() is False


# ------------------------------------------------------------------ #
# P0-P1 보강: 키 unquote / XML 오류 검증 / 용역 차단 / 컨소시엄 병합      #
# ------------------------------------------------------------------ #

def test_unquotes_encoded_service_key():
    a = LHAdapter(service_key="abc%2B123%3D%3D")
    assert a.service_key == "abc+123=="


def test_xml_error_code_raises_non_retryable(adapter):
    from src.http_client import NonRetryableAPIError
    err_xml = "<response><header><resultCode>30</resultCode><resultMsg>KEY ERROR</resultMsg></header></response>"
    with patch("src.adapters.lh.get_with_retry", return_value=_mock_response(err_xml)):
        with pytest.raises(NonRetryableAPIError):
            list(adapter.fetch_notices(date(2026, 6, 1), date(2026, 6, 30)))


def test_xml_html_maintenance_raises_retryable(adapter):
    from src.http_client import RetryableResponseError
    with patch("src.adapters.lh.get_with_retry", return_value=_mock_response("<html>점검중</html>")):
        with pytest.raises(RetryableResponseError):
            list(adapter.fetch_notices(date(2026, 6, 1), date(2026, 6, 30)))


def test_cstrtn_job_gb_blocks_cm_service_notice_and_contract(adapter):
    """LH 건설사업관리(CM) 용역은 200억이 넘어도 공사 필터에서 제외돼야 함."""
    cm_notice = {
        "bidNum": "2026-LH-CM1",
        "bidDegree": "2",
        "bidnmKor": "○○지구 아파트 건설공사 건설사업관리용역",
        "cstrtnJobGbNm": "용역",
        "presmtPrc": "23490000000",
    }
    n = adapter.normalize_notice(cm_notice)
    assert n["work_type"] == "용역"
    assert n["notice_id"] == "lh:2026-LH-CM1:2"
    assert adapter.passes_filter(n) is False

    cm_contract = {
        "bidNum": "2026-LH-CM1",
        "ctrctNm": "○○지구 건설사업관리용역",
        "cstrtnJobGbNm": "용역",
        "ctrctAmt": "23490000000",
    }
    assert adapter.is_large_construction_contract(cm_contract) is False


def test_deduplicate_contracts_merges_consortium_members(adapter):
    """LH 공동수급 4개사 중복 행(각 487.8억)을 대표사 1건 + joint_contractors로 병합."""
    raws = [
        {
            "bidNum": "2026-LH-J1", "ctrctNm": "○○지구 아파트 건설공사 2공구",
            "cstrtnJobGbNm": "공사", "ctrctAmt": "48780000000",
            "ctrctCntrctgDt": "2026-08-10", "tndrCtrctMedNm": "일반경쟁",
            "ctrctVndrNm": "B건설(주)", "ctrctVndrTypeNm": "구성원",
            "ctrctTaxregno": "222-22-22222", "revertDeptNm": "경기남부지역본부",
        },
        {
            "bidNum": "2026-LH-J1", "ctrctNm": "○○지구 아파트 건설공사 2공구",
            "cstrtnJobGbNm": "공사", "ctrctAmt": "48780000000",
            "ctrctCntrctgDt": "2026-08-10", "tndrCtrctMedNm": "일반경쟁",
            "ctrctVndrNm": "A종합건설(주)", "ctrctVndrTypeNm": "대표사",
            "ctrctTaxregno": "111-11-11111", "revertDeptNm": "경기남부지역본부",
        },
        {
            "bidNum": "2026-LH-J1", "ctrctNm": "○○지구 아파트 건설공사 2공구",
            "cstrtnJobGbNm": "공사", "ctrctAmt": "48780000000",
            "ctrctCntrctgDt": "2026-08-10", "tndrCtrctMedNm": "일반경쟁",
            "ctrctVndrNm": "C토건(주)", "ctrctVndrTypeNm": "구성원",
            "ctrctTaxregno": "333-33-33333", "revertDeptNm": "경기남부지역본부",
        },
    ]
    normalized = [adapter.normalize_contract(r) for r in raws]
    deduped = adapter.deduplicate_contracts(normalized)
    assert len(deduped) == 1
    c = deduped[0]
    assert c["contractor_name"] == "A종합건설(주)"
    assert c["contractor_bizno"] == "111-11-11111"
    assert c["contract_inst"] == "경기남부지역본부"
    assert c["demand_inst"] == "한국토지주택공사"
    assert c["is_joint_contract"] is True
    assert c["joint_contractors"] == "A종합건설(주), B건설(주), C토건(주)"
    assert c["guarantee_tier"] == "의무(법정)"
