"""g2b.py — 조달청 나라장터 기본 어댑터 진입점.

실제 구현은 공사 전용 OpenAPI 3종(BidPublicInfoService02 / ScsbidInfoService /
CntrctInfoService)을 사용하는 g2b_cnstwk.G2BCnstwkAdapter에 있으며, 기존
`from src.adapters.g2b import G2BAdapter` 경로 호환을 위해 별칭으로 제공한다.
"""
from .g2b_cnstwk import G2BCnstwkAdapter as G2BAdapter

__all__ = ["G2BAdapter"]
