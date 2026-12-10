import re
from typing import List

# 단일 함수에서 모든 휴리스틱을 관리한다.
# 규칙 변경 시 이 파일만 수정하면 된다.
_PATTERNS = [
    r"장기\s*계속",
    r"계속비",
    r"신규\s*\(\s*장기\s*\)",
    r"장기\s*\(\s*계속비\s*\)",
    r"\b장기\b",
    r"L/T",
    r"차수\s*계약",
    r"\(\s*제?\d+차\s*\)",
]
_COMPILED = [re.compile(p, re.IGNORECASE) for p in _PATTERNS]


def detect_long_term(text):  # type: (str) -> bool
    """공고명·계약방법 등 문자열에서 장기계속·계속비 계약 여부를 판별한다."""
    if not text:
        return False
    return any(pat.search(text) for pat in _COMPILED)


def detect_long_term_from_raw(raw, keys):  # type: (dict, List[str]) -> bool
    """raw dict의 여러 키를 합쳐서 판별한다."""
    combined = " ".join(str(raw.get(k, "") or "") for k in keys)
    return detect_long_term(combined)

