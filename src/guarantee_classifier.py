"""guarantee_classifier.py — 공사이행보증서 발급대상 자동 분류·공종 판별·비공사 오탐 차단.

국가계약법 시행령 제52조 / 지방계약법 시행령 제51조 기준:
  - 법정 의무 대상 (의무(법정)):
      1) 추정가격(또는 총계약금액) >= 300억원
      2) 대형공사(일괄입찰·턴키·대안입찰) 및 기술제안입찰
  - 유력/선택 대상 (유력(선택)):
      100억원 <= 금액 < 300억원 경쟁입찰(종합심사낙찰제·적격심사·장기계속/계속비 등)
  - 참고 대상:
      - 참고(수의계약): 수의계약 (발주처별 보증면제·특수조건 검토 필요)
      - 참고(변경계약): 변경차수(contract_ord > 0) 또는 변경계약 상태
  - 제외:
      - 제외(취소): 취소공고 / 계약취소·해지
      - 미확정(금액미공개): 추정가격 미공개
      - 비대상: 100억 미만
"""
from typing import Optional, Tuple

TARGET_MIN_PRICE = 10_000_000_000      # 100억원 (수집·유력 대상 기준)
MANDATORY_MIN_PRICE = 30_000_000_000   # 300억원 (공사이행보증서 법정 의무 기준)

# 법정 의무 대상에 해당하는 대형·기술형 입찰 키워드
_MANDATORY_METHOD_KEYWORDS = (
    "일괄입찰", "일괄(턴키)", "턴키", "대안입찰", "기술제안", "설계시공일괄",
)

# 취소·해지 감지 키워드
_CANCEL_KEYWORDS = ("취소", "해지", "해제")

# 감리·설계·CM·안전진단 등 제목에 '공사'가 들어가 오탐되기 쉬운 용역 키워드
_NON_CONSTRUCTION_SERVICE_KEYWORDS = (
    "감리자",
    "감리용역",
    "공사감리",
    "건설사업관리",
    "감독권한대행",
    "건설엔지니어링",
    "설계용역",
    "실시설계",
    "기본설계",
    "안전점검",
    "정밀안전진단",
    "타당성조사",
    "기술용역",
    "측량용역",
    "지반조사",
)

# 종합건설업(5대 업종) 키워드
_GENERAL_KEYWORDS = (
    "종합",
    "토목건축",
    "토건",
    "토목공사업",
    "건축공사업",
    "산업환경설비",
    "조경공사업",
)

# 전문건설업 키워드
_SPECIALIST_KEYWORDS = (
    "전문",
    "지반조성",
    "실내건축",
    "금속창호",
    "도장",
    "습식",
    "방수",
    "석공",
    "철근",
    "콘크리트",
    "철강구조물",
    "강구조물",
    "상하수도설비",
    "기계가스설비",
    "기계설비",
    "가스시설",
    "조경식재",
    "조경시설물",
    "포장공사업",
    "수중",
    "승강기",
    "철도궤도",
    "비계",
    "지붕판금",
    "보링",
)

# 별도 법령 시설공사 (전기·통신·소방)
_SEPARATE_TRADE_MAP = (
    (("전기공사업", "전기공사"), "전기"),
    (("정보통신공사업", "통신공사"), "통신"),
    (("소방시설공사업", "소방공사", "전문소방시설", "일반소방시설"), "소방"),
)

# 정렬용 등급 우선순위 (낮을수록 최상단)
TIER_ORDER = {
    "의무(법정)": 0,
    "유력(선택)": 1,
    "참고(수의계약)": 2,
    "참고(변경계약)": 3,
    "미확정(금액미공개)": 4,
    "비대상": 5,
    "제외(취소)": 6,
}


def is_cancelled_notice(status: Optional[str], title: Optional[str] = None) -> bool:
    """공고 상태 또는 공고명이 취소공고인지 판별한다."""
    s = str(status or "")
    t = str(title or "")
    return any(k in s for k in _CANCEL_KEYWORDS) or "[취소]" in t or "취소공고" in t


def is_non_construction_service(title: Optional[str], bsns_div: Optional[str] = None) -> bool:
    """업무구분 또는 공고명/계약명 기준으로 감리·설계·CM·물품 등 비공사 건인지 판별.

    - bsns_div가 명시돼 있으면 그것을 최우선 기준으로 삼는다.
      예: bsns_div='용역'/'물품'/'외자' → True (제목에 '공사'가 있어도 비공사!)
          bsns_div='공사' → False (단, LH 등 일부 잘못 태깅된 '건설사업관리/감리자'는 제외)
    - bsns_div가 비어 있으면 제목에서 감리/CM/설계용역 키워드를 차단한다.
    """
    div = str(bsns_div or "").strip()
    if div:
        if any(non in div for non in ("용역", "물품", "외자", "구매", "리스", "임대")):
            return True
        if "공사" not in div:
            return True
    t = str(title or "")
    if any(kw in t for kw in _NON_CONSTRUCTION_SERVICE_KEYWORDS):
        # 단, 실제 시공+설계 일괄(턴키)은 공사 본체이므로 제외하지 않는다
        if not any(m in t for m in ("일괄입찰", "턴키", "시공일괄", "건설공사")):
            return True
        if "건설사업관리" in t or "감독권한대행" in t or "감리자" in t:
            return True
    return False


def classify_construction_type(*texts: Optional[str]) -> Optional[str]:
    """업종/면허제한/주공종/공고명 텍스트에서 공종(종합·전문·전기·통신·소방)을 판별."""
    combined = " ".join(str(t) for t in texts if t)
    if not combined.strip():
        return None
    # 명시적 종합/전문 표기를 우선 확인
    if "전문" in combined and "전문소방" not in combined:
        return "전문"
    if "종합" in combined:
        return "종합"
    # 구체적 종합건설 5대 업종 매칭
    if any(k in combined for k in _GENERAL_KEYWORDS):
        return "종합"
    # 전기·통신·소방 (별도 법령 시설공사)
    for keywords, label in _SEPARATE_TRADE_MAP:
        if any(k in combined for k in keywords):
            return label
    # 전문건설업 업종 매칭
    if any(k in combined for k in _SPECIALIST_KEYWORDS):
        return "전문"
    return None


def effective_contract_price(contract: dict) -> Optional[int]:
    """장기계속공사는 총계약금액과 금차계약금액 중 큰 값을 실질 규모로 본다."""
    vals = [
        v for v in (contract.get("contract_price"), contract.get("total_contract_price"))
        if v is not None
    ]
    return max(vals) if vals else None


def classify_notice_guarantee(notice: dict) -> Tuple[str, str]:
    """입찰공고 1건에 대해 (guarantee_tier, guarantee_reason)을 반환한다."""
    if is_cancelled_notice(notice.get("status"), notice.get("title")):
        return "제외(취소)", "취소공고"

    price = notice.get("estimated_price")
    if price is None:
        return "미확정(금액미공개)", "추정가격 미공개"

    method_text = " ".join(
        str(notice.get(k) or "") for k in ("bid_method", "title")
    )
    matched_tech = next((k for k in _MANDATORY_METHOD_KEYWORDS if k in method_text), None)

    if price >= MANDATORY_MIN_PRICE:
        reasons = ["추정가격 300억↑"]
        if matched_tech:
            reasons.append(matched_tech)
        if notice.get("is_long_term_continuing"):
            reasons.append("장기계속/계속비")
        return "의무(법정)", " + ".join(reasons)

    if matched_tech and price >= TARGET_MIN_PRICE:
        return "의무(법정)", f"{matched_tech} (100억↑)"

    if price >= TARGET_MIN_PRICE:
        if "수의" in str(notice.get("bid_method") or ""):
            return "참고(수의계약)", "수의계약 공고(100억~300억)"
        reasons = ["추정가격 100억~300억"]
        if "종합심사" in method_text or "종심" in method_text:
            reasons.append("종합심사낙찰제")
        if notice.get("is_long_term_continuing"):
            reasons.append("장기계속/계속비")
        return "유력(선택)", " + ".join(reasons)

    return "비대상", "추정가격 100억 미만"


def classify_contract_guarantee(contract: dict) -> Tuple[str, str]:
    """체결 계약 1건에 대해 (guarantee_tier, guarantee_reason)을 반환한다."""
    status = str(contract.get("contract_status") or "")
    if any(k in status for k in _CANCEL_KEYWORDS):
        return "제외(취소)", f"계약 {status}"

    ord_val = contract.get("contract_ord")
    try:
        ord_int = int(ord_val) if ord_val not in (None, "") else 0
    except (ValueError, TypeError):
        ord_int = 0
    if ord_int > 0 or "변경" in status:
        return "참고(변경계약)", f"변경계약(차수={ord_int or '변경'})"

    method = str(contract.get("contract_method") or "")
    if "수의" in method:
        return "참고(수의계약)", "수의계약 — 발주처 보증조건 확인"

    price = effective_contract_price(contract)
    if price is None or price < TARGET_MIN_PRICE:
        return "비대상", "계약금액 100억 미만"

    text = f"{method} {contract.get('contract_name') or ''}"
    matched_tech = next((k for k in _MANDATORY_METHOD_KEYWORDS if k in text), None)
    is_lt = bool(contract.get("is_long_term"))

    if price >= MANDATORY_MIN_PRICE:
        reasons = ["총계약/계약액 300억↑"]
        if matched_tech:
            reasons.append(matched_tech)
        if is_lt:
            reasons.append("장기계속/계속비")
        return "의무(법정)", " + ".join(reasons)

    if matched_tech:
        return "의무(법정)", f"{matched_tech} (100억↑)"

    reasons = ["계약액 100억~300억"]
    if is_lt:
        reasons.append("장기계속/계속비")
    return "유력(선택)", " + ".join(reasons)
