"""guarantee_classifier.py 단위 테스트 — 보증등급 분류, 공종 판별, 비공사 오탐 차단."""
import pytest

from src.guarantee_classifier import (
    classify_construction_type,
    classify_contract_guarantee,
    classify_notice_guarantee,
    effective_contract_price,
    is_cancelled_notice,
    is_non_construction_service,
)


# ── 비공사 용역 오탐 차단 ────────────────────────────────────────────────────

@pytest.mark.parametrize("title,bsns,expected", [
    ("주택건설공사 감리자 모집공고", "용역", True),
    ("주택건설공사 감리자 모집공고", None, True),
    ("○○지구 아파트 건설공사 건설사업관리용역", "공사", True),
    ("도로 건설공사 감독권한대행 등 건설사업관리", "공사", True),
    ("교량 정밀안전진단 용역", None, True),
    ("국도 확장 기본설계 용역", None, True),
    ("○○지구 아파트 건설공사 1공구", "공사", False),
    ("○○고속도로 건설공사(일괄입찰 턴키 기본설계 포함)", "공사", False),
    ("변전소 자재 구매", "물품", True),
])
def test_is_non_construction_service(title, bsns, expected):
    assert is_non_construction_service(title, bsns) is expected


# ── 취소공고 감지 ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("status,title,expected", [
    ("취소공고", "○○ 건설공사", True),
    ("공고중", "[취소] ○○ 건설공사", True),
    ("공고중", "○○ 건설공사 취소공고", True),
    ("변경공고", "○○ 건설공사", False),
    ("공고중", "○○ 건설공사", False),
])
def test_is_cancelled_notice(status, title, expected):
    assert is_cancelled_notice(status, title) is expected


# ── 공종 분류 (종합 / 전문 / 전기 / 통신 / 소방) ──────────────────────────────

@pytest.mark.parametrize("texts,expected", [
    (("토목건축공사업",), "종합"),
    (("건축공사업",), "종합"),
    (("산업환경설비공사업",), "종합"),
    (("지반조성·포장공사업",), "전문"),
    (("철근콘크리트공사업",), "전문"),
    (("전기공사업",), "전기"),
    (("정보통신공사업",), "통신"),
    (("전문소방시설공사업",), "소방"),
    (("종합건설업",), "종합"),
    (("일반공고",), None),
])
def test_classify_construction_type(texts, expected):
    assert classify_construction_type(*texts) == expected


# ── 입찰공고 보증등급 분류 ────────────────────────────────────────────────────

def test_notice_mandatory_over_300b():
    tier, reason = classify_notice_guarantee({
        "status": "공고중",
        "title": "고속철도 노반신설공사",
        "estimated_price": 35_000_000_000,
        "bid_method": "종합심사낙찰제",
        "is_long_term_continuing": True,
    })
    assert tier == "의무(법정)"
    assert "300억↑" in reason
    assert "장기계속" in reason


def test_notice_mandatory_turnkey_under_300b():
    tier, reason = classify_notice_guarantee({
        "status": "공고중",
        "title": "○○청사 신축공사(일괄입찰)",
        "estimated_price": 22_000_000_000,
        "bid_method": "설계시공일괄입찰",
    })
    assert tier == "의무(법정)"
    assert "일괄" in reason


def test_notice_optional_100_to_300b():
    tier, reason = classify_notice_guarantee({
        "status": "공고중",
        "title": "○○아파트 건설공사",
        "estimated_price": 15_000_000_000,
        "bid_method": "종합심사낙찰제",
    })
    assert tier == "유력(선택)"
    assert "100억~300억" in reason


def test_notice_cancelled_and_unpriced():
    tier_c, _ = classify_notice_guarantee({"status": "취소공고", "estimated_price": 50_000_000_000})
    assert tier_c == "제외(취소)"
    tier_u, _ = classify_notice_guarantee({"status": "공고중", "estimated_price": None})
    assert tier_u == "미확정(금액미공개)"


# ── 체결계약 보증등급 분류 ────────────────────────────────────────────────────

def test_contract_mandatory_installment_uses_total():
    c = {
        "contract_price": 4_000_000_000,
        "total_contract_price": 42_000_000_000,
        "contract_method": "제한경쟁",
        "contract_status": "신규계약",
        "contract_ord": 0,
        "is_long_term": "장기계속",
    }
    assert effective_contract_price(c) == 42_000_000_000
    tier, reason = classify_contract_guarantee(c)
    assert tier == "의무(법정)"
    assert "300억↑" in reason


def test_contract_change_order_and_private():
    t_chg, _ = classify_contract_guarantee({
        "contract_price": 50_000_000_000,
        "contract_ord": 2,
        "contract_status": "변경계약",
        "contract_method": "일반경쟁",
    })
    assert t_chg == "참고(변경계약)"

    t_priv, _ = classify_contract_guarantee({
        "contract_price": 20_000_000_000,
        "contract_ord": 0,
        "contract_status": "신규계약",
        "contract_method": "수의계약",
    })
    assert t_priv == "참고(수의계약)"
