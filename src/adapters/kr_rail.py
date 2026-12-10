"""kr_rail.py — 국가철도공단 어댑터

수집 경로:
  국가철도공단은 자체 OpenAPI가 없으며, 나라장터(G2B) 공사 전용 OpenAPI
  (`G2BCnstwkAdapter`)에서 국가철도공단 기관명/기관코드 필터를 적용하여 수집한다.
  ebid.kr.or.kr 자체 게재 건은 나라장터에 미등록될 수 있으므로
  커버리지 모니터링이 필요하다.
"""
from __future__ import annotations

from datetime import date
from typing import Iterator

from .g2b_cnstwk import G2BCnstwkAdapter, parse_dminstt_list

# 나라장터 기관코드 — 국가철도공단
KR_INST_CODE = "5270000"
KR_INST_NAME = "국가철도공단"


class KRRailAdapter(G2BCnstwkAdapter):
    """나라장터 G2B 공사 전용 OpenAPI에서 국가철도공단 데이터만 수집하는 어댑터."""

    source = "kr_rail"
    agency_codes = ["KR_RAIL"]

    def fetch_notices(self, since: date, until: date) -> Iterator[dict]:
        """국가철도공단 입찰공고 수집."""
        for row in super().fetch_notices(since, until):
            if self._is_kr_rail(row):
                yield row

    def fetch_awards(self, since: date, until: date) -> Iterator[dict]:
        """국가철도공단 낙찰결과 수집."""
        for row in super().fetch_awards(since, until):
            if self._is_kr_rail(row):
                yield row

    def fetch_contracts(self, since: date, until: date) -> Iterator[dict]:
        """국가철도공단 계약현황 수집."""
        for row in super().fetch_contracts(since, until):
            if self._is_kr_rail(row):
                yield row

    def _is_kr_rail(self, row: dict) -> bool:
        """기관명 또는 기관코드로 국가철도공단 여부 확인.

        공사 전용 API(dminsttNm/ntceInsttNm/dminsttList)와 개방표준 API
        (dmndInsttNm/ntceInsttNm) 양쪽 필드명을 모두 지원한다.
        """
        list_name, list_code = parse_dminstt_list(row.get("dminsttList"))
        names = (
            row.get("dmndInsttNm"),
            row.get("dminsttNm"),
            row.get("ntceInsttNm"),
            row.get("cntrctInsttNm"),
            row.get("instNm"),
            list_name,
        )
        codes = (
            row.get("dmndInsttCd"),
            row.get("dminsttCd"),
            row.get("ntceInsttCd"),
            row.get("instCd"),
            list_code,
        )
        return (
            any(KR_INST_NAME in str(n) for n in names if n)
            or any(str(c) == KR_INST_CODE for c in codes if c)
        )

    def normalize(self, raw: dict) -> dict:
        """G2B 정규화 결과에 source/agency_code/notice_id를 kr_rail로 지정한다."""
        normalized = super().normalize(raw)
        normalized["source"] = self.source
        normalized["agency_code"] = "KR_RAIL"
        if normalized.get("notice_id"):
            parts = normalized["notice_id"].split(":", 1)
            normalized["notice_id"] = f"kr_rail:{parts[1]}" if len(parts) == 2 else f"kr_rail:{parts[0]}"
        return normalized

    def normalize_award(self, raw: dict) -> dict:
        normalized = super().normalize_award(raw)
        normalized["source"] = self.source
        return normalized

    def normalize_contract(self, raw: dict) -> dict:
        normalized = super().normalize_contract(raw)
        normalized["source"] = self.source
        return normalized

    def health_check(self) -> bool:
        """G2B API 상태 확인."""
        return super().health_check()
