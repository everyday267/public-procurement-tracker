"""G2BOpnStdAdapter (PubDataOpnStdService) 유닛 테스트.

실제 API 호출 없이 normalize / 필터 / VAT 환산 / 낙찰·계약 필드를 검증.
"""
import pytest
from datetime import date
from unittest.mock import patch, MagicMock

from src.adapters.g2b_opnstd import G2BOpnStdAdapter
from src.adapters.base import CONSTRUCTION_MIN_PRICE


@pytest.fixture
def adapter():
    return G2BOpnStdAdapter(api_key="test-key")


def test_encoding_key_is_normalized():
    """이미 URL 인코딩된 키(%2B, %2F)를 unquote 하여 이중 인코딩을 방지해야 함."""
    enc = "abc%2Bdef%2Fghi%3D%3D"
    a = G2BOpnStdAdapter(api_key=enc)
    assert a.api_key == "abc+def/ghi=="


def test_decoding_key_unchanged():
    """이미 디코딩된 원문 키는 unquote 해도 그대로여야 함 (멱등)."""
    dec = "abc+def/ghi=="
    a = G2BOpnStdAdapter(api_key=dec)
    assert a.api_key == "abc+def/ghi=="


# ------------------------------------------------------------------ #
# normalize 테스트 — 입찰공고 raw                                      #
# ------------------------------------------------------------------ #

def test_normalize_basic(adapter):
    """source, notice_id 필드가 g2b_opnstd 접두사를 써야 함."""
    raw = {
        "bidNtceNo": "R25BK00933743",
        "bidNtceOrd": "000",
        "bidNtceNm": "종합공사 장기계속 테스트",
        "bsnsDivNm": "공사",
        "bidprcPsblIndstrytyNm": "종합공사업",
        "cntrctCnclsMthdNm": "장기계속",
        "presmptPrce": "12000000000",
        "bidNtceSttusNm": "공고중",
        "bidNtceDate": "2025-07-01",
        "opengDate": "2025-07-08",
    }
    n = adapter.normalize(raw)
    assert n["source"] == "g2b_opnstd"
    assert n["notice_id"] == "g2b_opnstd:R25BK00933743:0"
    assert n["construction_type"] == "종합"
    assert n["is_long_term_continuing"] is True
    assert n["estimated_price"] == 12_000_000_000
    assert n["posted_at"] == "2025-07-01"
    assert n["bid_open_at"] == "2025-07-08"


def test_normalize_specialist(adapter):
    raw = {
        "bidNtceNo": "R25BK00999999",
        "bidNtceOrd": "0",
        "bidNtceNm": "전문공사 도장",
        "bsnsDivNm": "공사",
        "bidprcPsblIndstrytyNm": "전문공사업",
        "presmptPrce": "15000000000",
    }
    n = adapter.normalize(raw)
    assert n["construction_type"] == "전문"
    assert n["is_long_term_continuing"] is False


# ------------------------------------------------------------------ #
# normalize 테스트 — 낙찰정보 raw                                      #
# ------------------------------------------------------------------ #

def test_normalize_award_fields(adapter):
    """낙찰 raw에서 _award_* 필드가 정상 매핑되어야 함."""
    raw = {
        "bidNtceNo": "R25BK00925778",
        "bidNtceOrd": "000",
        "bsnsDivNm": "공사",
        "fnlSucsfCorpNm": "테스트건설()",
        "fnlSucsfCorpBizrno": "308-81-03521",
        "fnlSucsfAmt": "122845000",
        "fnlSucsfRt": "90.394",
        "presmptPrce": "13000000000",
    }
    n = adapter.normalize(raw)
    assert n["_award_corp"] == "테스트건설()"
    assert n["_award_corp_bizrno"] == "308-81-03521"
    assert n["_award_amt"] == 122_845_000
    assert n["_award_rate"] == "90.394"


# ------------------------------------------------------------------ #
# normalize 테스트 — 계약정보 raw                                      #
# ------------------------------------------------------------------ #

def test_normalize_contract_fields(adapter):
    """계약 raw에서 _contract_* 필드가 정상 매핑되어야 함."""
    raw = {
        "bidNtceNo": "R25BK00111111",
        "bidNtceOrd": "000",
        "bsnsDivNm": "공사",
        "cntrctAmt": "9800000000",
        "cntrctCnclsDate": "2025-08-01",
        "dmndInsttNm": "서울특별시 건설재난구",
        "presmptPrce": "10000000000",
    }
    n = adapter.normalize(raw)
    assert n["_contract_amt"] == 9_800_000_000
    assert n["_contract_date"] == "2025-08-01"
    assert n["_demand_inst"] == "서울특별시 건설재난구"


# ------------------------------------------------------------------ #
# passes_filter / is_unpriced 테스트                                  #
# ------------------------------------------------------------------ #

def test_passes_filter_above_threshold(adapter):
    n = {"work_type": "공사", "estimated_price": CONSTRUCTION_MIN_PRICE}
    assert adapter.passes_filter(n) is True


def test_passes_filter_below_threshold(adapter):
    n = {"work_type": "공사", "estimated_price": 5_000_000_000}
    assert adapter.passes_filter(n) is False


def test_passes_filter_non_construction(adapter):
    n = {"work_type": "용역", "estimated_price": 20_000_000_000}
    assert adapter.passes_filter(n) is False


def test_is_unpriced(adapter):
    n = {"work_type": "공사", "estimated_price": None}
    assert adapter.is_unpriced(n) is True


# ------------------------------------------------------------------ #
# VAT 환산 테스트                                                      #
# ------------------------------------------------------------------ #

def test_vat_exclusion(adapter):
    raw = {
        "bidNtceNo": "R25BK00000001",
        "bidNtceOrd": "0",
        "bidNtceNm": "종합공사 VAT 포함",
        "bsnsDivNm": "공사",
        "presmptPrce": "11000000000",
        "vatIncldYn": "Y",
    }
    n = adapter.normalize(raw)
    assert n["vat_included"] is True
    assert n["estimated_price"] == int(11_000_000_000 / 1.1)


# ------------------------------------------------------------------ #
# 비공사 용역 오탐 차단 테스트                                           #
# ------------------------------------------------------------------ #

def test_non_construction_service_blocked_even_with_gongsa_in_title(adapter):
    """bsnsDivNm='용역'이면 제목에 '공사'가 있어도 공사로 오탐되면 안 됨."""
    raw = {
        "bidNtceNo": "R26BK9990001",
        "bidNtceOrd": "000",
        "bidNtceNm": "○○지구 주택건설공사 감리자 모집공고",
        "bsnsDivNm": "용역",
        "presmptPrce": "30200000000",
    }
    n = adapter.normalize(raw)
    assert n["work_type"] == "용역"
    assert adapter.passes_filter(n) is False


# ------------------------------------------------------------------ #
# 날짜 분할 테스트 — 2026-11-10 개정 (공고 7일 / 낙찰 7일 / 계약 1일)     #
# ------------------------------------------------------------------ #

def test_contract_daily_chunk_split(adapter):
    """계약 1일 제한(2026-11-10 개정): 14일 범위 → _request 14회 호출."""
    with patch.object(adapter, "_request", return_value=[]) as mock_req:
        list(adapter.fetch_contracts(
            since=date(2026, 6, 1),
            until=date(2026, 6, 14),
        ))
        assert mock_req.call_count == 14


def test_contract_daily_chunk_exact_7days(adapter):
    """계약 7일 범위 → 1일 단위 7회 호출."""
    with patch.object(adapter, "_request", return_value=[]) as mock_req:
        list(adapter.fetch_contracts(
            since=date(2026, 6, 1),
            until=date(2026, 6, 7),
        ))
        assert mock_req.call_count == 7


def test_award_weekly_chunk_split(adapter):
    """낙찰 7일 분할: 21일 범위 → _request 3회."""
    with patch.object(adapter, "_request", return_value=[]) as mock_req:
        list(adapter.fetch_awards(
            since=date(2026, 6, 1),
            until=date(2026, 6, 21),
        ))
        assert mock_req.call_count == 3


def test_notice_single_month_splits_by_7days(adapter):
    """공고 7일 제한(2026-11-10 개정): 31일(3월) → 5회 분할 (7+7+7+7+3)."""
    with patch.object(adapter, "_request", return_value=[]) as mock_req:
        list(adapter.fetch_notices(since=date(2025, 3, 1), until=date(2025, 3, 31)))
    assert mock_req.call_count == 5
    p1 = mock_req.call_args_list[0].args[1]
    p5 = mock_req.call_args_list[4].args[1]
    assert p1["bidNtceBgnDt"] == "202503010000"
    assert p1["bidNtceEndDt"] == "202503072359"
    assert p5["bidNtceBgnDt"] == "202503290000"
    assert p5["bidNtceEndDt"] == "202503312359"


def test_notice_exact_7days_one_call(adapter):
    """정확히 7일 범위는 공고 _request 1회만 호출."""
    with patch.object(adapter, "_request", return_value=[]) as mock_req:
        list(adapter.fetch_notices(since=date(2025, 3, 1), until=date(2025, 3, 7)))
    assert mock_req.call_count == 1


def test_notice_quarter_splits_by_7days(adapter):
    """분기(90일: 2025-01-01~03-31) → 7일 단위 13회 분할."""
    with patch.object(adapter, "_request", return_value=[]) as mock_req:
        list(adapter.fetch_notices(since=date(2025, 1, 1), until=date(2025, 3, 31)))
    assert mock_req.call_count == 13


def test_contracts_sweep_daily_windows_no_bidntceno(adapter):
    """계약 스윕은 1일 창으로 순회하고 bidNtceNo는 쓰지 않는다."""
    with patch.object(adapter, "_request", return_value=iter([])) as req:
        list(adapter.fetch_contracts_scoped(
            {"N1", "N2"}, date(2026, 6, 1), date(2026, 6, 5)))
    assert req.call_count == 5
    for call in req.call_args_list:
        params = call.args[1]
        assert "bidNtceNo" not in params
        assert params["cntrctCnclsBgnDate"] == params["cntrctCnclsEndDate"]
    assert req.call_args_list[0].args[1]["cntrctCnclsBgnDate"] == "20260601"
    assert req.call_args_list[4].args[1]["cntrctCnclsEndDate"] == "20260605"


def test_contracts_sweep_yields_only_large_construction(adapter):
    """공사 + 계약금액/총액 100억↑만 통과시킨다(물품·소액 제외)."""
    big = {"bsnsDivNm": "공사", "cntrctAmt": "15000000000", "cntrctNm": "A공사"}
    installment = {"bsnsDivNm": "공사", "cntrctAmt": "3000000000",
                   "ttalCntrctAmt": "40000000000", "cntrctNm": "B 장기계속"}  # 차수 소액·총액 100억↑
    small = {"bsnsDivNm": "공사", "cntrctAmt": "5000000000", "cntrctNm": "C 소액"}
    goods = {"bsnsDivNm": "물품", "cntrctAmt": "20000000000", "cntrctNm": "D 물품"}
    rows = [big, installment, small, goods]
    with patch.object(adapter, "_request", side_effect=lambda *a, **k: iter(rows)):
        got = list(adapter.fetch_contracts_scoped(
            set(), date(2026, 6, 1), date(2026, 6, 1)))  # 1일 → _request 1회
    assert got == [big, installment]


def test_awards_scoped_returns_empty_without_requests(adapter):
    """낙찰 스코프 수집은 생략(빈 결과) — 요청도 하지 않는다."""
    with patch.object(adapter, "_request") as req:
        got = list(adapter.fetch_awards_scoped(
            {"N1"}, date(2026, 6, 1), date(2026, 6, 30)))
    assert got == []
    req.assert_not_called()


# ------------------------------------------------------------------ #
# 계약 중심 모델 (체결일 기준 100억↑ 공사계약)                          #
# ------------------------------------------------------------------ #

def test_normalize_contract_rich(adapter):
    raw = {
        "bidNtceNo": "R25BK001", "cntrctNo": "C-1", "untyCntrctNo": "U-1",
        "cntrctNm": "○○도로 확장공사", "bsnsDivNm": "공사",
        "cntrctAmt": "25000000000", "ttalCntrctAmt": "26000000000",
        "cntrctCnclsDate": "2026-06-02", "cntrctCnclsMthdNm": "제한경쟁",
        "cntrctCnclsSttusNm": "계약완료", "lngtrmCtnuDivNm": "장기계속",
        "dmndInsttNm": "한국도로공사", "cntrctInsttNm": "조달청",
        "rprsntCorpNm": "대형건설", "rprsntCorpBizrno": "111-11-11111",
        "cntrctPrd": "2026-06-02~2028-06-01",
    }
    c = adapter.normalize_contract(raw)
    assert c["contract_price"] == 25_000_000_000
    assert c["total_contract_price"] == 26_000_000_000
    assert c["contracted_at"] == "2026-06-02"
    assert c["bsns_div"] == "공사"
    assert c["demand_inst"] == "한국도로공사"
    assert c["contractor_name"] == "대형건설"
    assert c["contractor_bizno"] == "111-11-11111"
    assert c["is_long_term"] == "장기계속"


def test_is_large_construction_contract(adapter):
    big = {"bsnsDivNm": "공사", "cntrctAmt": "25000000000"}
    small = {"bsnsDivNm": "공사", "cntrctAmt": "500000000"}
    service = {"bsnsDivNm": "용역", "cntrctAmt": "30000000000"}
    at_threshold = {"bsnsDivNm": "공사", "cntrctAmt": str(10_000_000_000)}
    assert adapter.is_large_construction_contract(big) is True
    assert adapter.is_large_construction_contract(small) is False
    assert adapter.is_large_construction_contract(service) is False
    assert adapter.is_large_construction_contract(at_threshold) is True


def test_is_large_construction_contract_installment_of_big_total(adapter):
    """장기계속공사 차수 계약: 차수 금액 30억 + 총계약금액 380억 → 대상.

    (기존 `cntrctAmt or ttal` 구현은 차수 금액만 보고 탈락시켜, 성능개선·
    교량 등 연차계약 100억↑ 공사가 계약 탭에서 통째로 빠졌다.)
    """
    installment = {"bsnsDivNm": "공사",
                   "cntrctAmt": "3000000000",          # 30억 (이번 차수)
                   "ttalCntrctAmt": "38000000000"}     # 380억 (총액)
    assert adapter.is_large_construction_contract(installment) is True
    # 총액도 100억 미만이면 여전히 제외
    small_both = {"bsnsDivNm": "공사",
                  "cntrctAmt": "3000000000", "ttalCntrctAmt": "8000000000"}
    assert adapter.is_large_construction_contract(small_both) is False
    # 총액만 있는 레코드(차수 금액 미기재)도 총액 기준 판단
    total_only = {"bsnsDivNm": "공사", "ttalCntrctAmt": "12000000000"}
    assert adapter.is_large_construction_contract(total_only) is True
