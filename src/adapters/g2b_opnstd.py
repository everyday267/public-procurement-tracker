"""나라장터 공공데이터개방표준서비스 어댑터 (PubDataOpnStdService v1.2 — 레거시 폴백).

OpenAPI 참고자료 및 2026-11-10 조달청 조회기간 단축 정책 반영:
  - Base URL : https://apis.data.go.kr/1230000/ao/PubDataOpnStdService
  - 입찰공고 : getDataSetOpnStdBidPblancInfo  (조회범위: 7일 — 2026-11-10 1개월→7일 단축)
  - 낙찰정보 : getDataSetOpnStdScsbidInfo     (조회범위: 7일)
  - 계약정보 : getDataSetOpnStdCntrctInfo     (조회범위: 1일 — 2026-11-10 7일→1일 단축)

※ 기본 G2B 수집은 공사 전용 어댑터(`g2b_cnstwk.py`, source='g2b')를 사용한다.
  본 어댑터는 `--sources g2b_opnstd`로 명시 지정 시에만 동작하는 opt-in 폴백이다.
"""
import hashlib
import json
import logging
import os
import time
from datetime import date, timedelta
from typing import Dict, Iterator, Optional, Tuple
from urllib.parse import unquote

import requests

from .base import BaseProcurementAdapter
from .g2b_cnstwk import validate_data_go_kr_json_response
from ..guarantee_classifier import (
    classify_construction_type,
    classify_contract_guarantee,
    classify_notice_guarantee,
    is_non_construction_service,
)
from ..http_client import get_with_retry
from ..long_term_detector import detect_long_term_from_raw

logger = logging.getLogger(__name__)

# 무한/폭주 순회 방지용 페이지 상한 (999건×2000 = 약 200만 건). 실제로는
# totalCount 기준으로 훨씬 먼저 종료된다. 상한 도달 시 경고 로그를 남긴다.
_MAX_PAGES = 2000

_BASE_URL = "https://apis.data.go.kr/1230000/ao/PubDataOpnStdService"
_NOTICE_OP   = "getDataSetOpnStdBidPblancInfo"   # 입찰공고 (2026-11-10: 7일 제한)
_AWARD_OP    = "getDataSetOpnStdScsbidInfo"       # 낙찰정보 (7일 제한)
_CONTRACT_OP = "getDataSetOpnStdCntrctInfo"       # 계약정보 (2026-11-10: 1일 제한)

# 낙찰 조회 시 업무구분코드: 3=공사
_BSNS_DIV_CONSTRUCTION = "3"

# 장기계속 판별 필드
_LT_KEYS = ["cntrctCnclsMthdNm", "bidNtceNm", "lngTmCntrctYn", "lngtrmCtnuDivNm"]

# 2026-11-10 이후 조회범위 제한 일수
_NOTICE_LIMIT_DAYS = 7
_AWARD_LIMIT_DAYS = 7
_CONTRACT_LIMIT_DAYS = 1

# 계약 규모 필터: 계약금액 100억 이상. (공사이행보증서 대상 계약 규모 파악)
CONTRACT_MIN_PRICE = 10_000_000_000


class G2BOpnStdAdapter(BaseProcurementAdapter):
    """PubDataOpnStdService 기반 레거시 폴백 어댑터."""

    source = "g2b_opnstd"
    agency_codes = ["G2B"]

    def __init__(self, api_key=None, timeout=30, rate_limit=0.2):
        # type: (Optional[str], int, float) -> None
        raw_key = api_key or os.getenv("G2B_API_KEY")
        if not raw_key:
            raise ValueError("G2B_API_KEY 환경변수가 없습니다.")
        # data.go.kr 키는 Encoding/Decoding 두 형태가 있다. 이미 URL 인코딩된
        # 키(%2B, %2F 포함)를 그대로 requests에 넘기면 이중 인코딩(%→%25)되어
        # 게이트웨이가 403을 반환한다. 한 번 unquote 해두면 어느 형태든
        # 최종적으로 requests가 올바르게 단일 인코딩한다.
        self.api_key = unquote(raw_key)
        self.timeout = timeout
        self.rate_limit = rate_limit
        self.session = requests.Session()

    # ------------------------------------------------------------------ #
    # 내부 유틸                                                             #
    # ------------------------------------------------------------------ #

    def _request(self, operation, params, max_pages=_MAX_PAGES):
        # type: (str, dict, int) -> Iterator[Dict]
        """단일 날짜 범위로 API 호출 → items를 페이지 단위로 yield.

        data.go.kr JSON/XML 게이트웨이 응답을 검증하여 resultCode!='00'이나
        HTML 점검 페이지가 0건 성공으로 묻히지 않게 한다.
        """
        url = "{}/{}".format(_BASE_URL, operation)
        page_no = 1
        fetched = 0

        while True:
            query = {
                "serviceKey": self.api_key,
                "type": "json",
                "numOfRows": 999,
                "pageNo": page_no,
            }
            query.update(params)

            parsed_holder: dict = {}

            def _validate(resp):
                parsed_holder["data"] = validate_data_go_kr_json_response(
                    resp, service_name=f"G2B_OPNSTD:{operation}"
                )

            resp = get_with_retry(
                url, query, timeout=self.timeout, session=self.session, label="G2B",
                max_retries=6, backoff_base=3.0, validate_response=_validate,
            )
            data = parsed_holder.get("data")
            if data is None:
                data = validate_data_go_kr_json_response(
                    resp, service_name=f"G2B_OPNSTD:{operation}"
                )

            body = data.get("response", {}).get("body", {})
            total_count = int(body.get("totalCount", 0) or 0)
            items = body.get("items", [])

            if isinstance(items, dict):
                items = items.get("item", [])
            if isinstance(items, dict):
                items = [items]
            items = items or []

            if page_no == 1 and total_count > 5000:
                logger.info("[G2B] %s totalCount=%d — 대량 수집 시작", operation, total_count)

            for item in items:
                yield item
            fetched += len(items)

            if fetched >= total_count or not items:
                break
            if page_no >= max_pages:
                logger.warning("[G2B] %s max_pages=%d 도달, 중단 (total=%d fetched=%d)",
                               operation, max_pages, total_count, fetched)
                break
            page_no += 1
            if page_no % 50 == 0:
                logger.info("[G2B] %s 진행 page=%d fetched=%d/%d",
                            operation, page_no, fetched, total_count)
            if self.rate_limit:
                time.sleep(self.rate_limit)

    def _date_windows(self, since: date, until: date, days: int) -> Iterator[Tuple[date, date]]:
        cursor = since
        while cursor <= until:
            end = min(cursor + timedelta(days=days - 1), until)
            yield cursor, end
            cursor = end + timedelta(days=1)

    def _request_contract_chunks(self, operation, since, until, extra_params):
        # type: (str, date, date, dict) -> Iterator[Dict]
        """조회범위 1일 제한 오퍼레이션 대응(2026-11-10 개정): 1일 단위로 분할 호출."""
        for ws, we in self._date_windows(since, until, _CONTRACT_LIMIT_DAYS):
            params = {
                "cntrctCnclsBgnDate": ws.strftime("%Y%m%d"),
                "cntrctCnclsEndDate": we.strftime("%Y%m%d"),
            }
            params.update(extra_params)
            for item in self._request(operation, params):
                yield item

    def _request_weekly_chunks_award(self, since, until):
        # type: (date, date) -> Iterator[Dict]
        """낙찰정보 전용 분할 호출 (개찰일시 기준, bsnsDivCd=공사 고정, 7일 단위)."""
        for ws, we in self._date_windows(since, until, _AWARD_LIMIT_DAYS):
            params = {
                "bsnsDivCd": _BSNS_DIV_CONSTRUCTION,
                "opengBgnDt": ws.strftime("%Y%m%d") + "0000",
                "opengEndDt": we.strftime("%Y%m%d") + "2359",
            }
            for item in self._request(_AWARD_OP, params):
                yield item

    def _to_int(self, value):
        # type: (object) -> Optional[int]
        if value in (None, "", "-"):
            return None
        try:
            return int(float(str(value).replace(",", "").replace("원", "").strip()))
        except (ValueError, TypeError):
            return None

    def _estimated_price_vat_excl(self, raw):
        # type: (dict) -> Tuple[Optional[int], bool]
        """추정가격(VAT 제외) 반환. VAT 포함 표기이면 /1.1 환산."""
        vat_included = False
        for key in ["presmptPrce", "asignBdgtAmt", "bssAmt"]:
            amt = self._to_int(raw.get(key))
            if amt:
                if raw.get("vatIncldYn") == "Y":
                    vat_included = True
                    amt = int(amt / 1.1)
                return amt, vat_included
        return None, vat_included

    def _is_construction(self, raw):
        # type: (dict) -> bool
        """bsnsDivNm 엄격 판별 + 감리/설계/CM 오탐 차단.

        bsnsDivNm이 명시되어 있으면 반드시 '공사'여야 한다(기존에는 제목에 '공사'가
        들어가면 bsnsDivNm='용역'인 감리자 모집 302억 건이 공사로 오탐됐다).
        """
        bsns = str(raw.get("bsnsDivNm") or "").strip()
        title = str(raw.get("bidNtceNm") or "")
        if is_non_construction_service(title, bsns or None):
            return False
        if bsns:
            return "공사" in bsns
        return "공사" in title

    def _construction_type(self, raw):
        # type: (dict) -> Optional[str]
        return classify_construction_type(
            raw.get("bidprcPsblIndstrytyNm"),
            raw.get("indstrytyLmtYn"),
            raw.get("bidNtceNm"),
        )

    # ------------------------------------------------------------------ #
    # 공개 인터페이스                                                        #
    # ------------------------------------------------------------------ #

    def fetch_notices(self, since, until):
        # type: (date, date) -> Iterator[Dict]
        """입찰공고 수집 (입찰공고일시 기준, 2026-11-10 개정 7일 단위 자동 분할)."""
        for begin, end in self._date_windows(since, until, _NOTICE_LIMIT_DAYS):
            params = {
                "bidNtceBgnDt": begin.strftime("%Y%m%d") + "0000",
                "bidNtceEndDt": end.strftime("%Y%m%d") + "2359",
            }
            for item in self._request(_NOTICE_OP, params):
                yield item

    def fetch_awards(self, since, until):
        # type: (date, date) -> Iterator[Dict]
        """낙찰정보 수집 (개찰일시 기준, 7일 단위 자동 분할)."""
        for item in self._request_weekly_chunks_award(since, until):
            yield item

    def fetch_contracts(self, since, until):
        # type: (date, date) -> Iterator[Dict]
        """계약정보 수집 (계약체결일자 기준, 2026-11-10 개정 1일 단위 자동 분할)."""
        for item in self._request_contract_chunks(_CONTRACT_OP, since, until, {}):
            yield item

    def _contract_params(self, ws, we):
        # type: (date, date) -> dict
        return {
            "cntrctCnclsBgnDate": ws.strftime("%Y%m%d"),
            "cntrctCnclsEndDate": we.strftime("%Y%m%d"),
        }

    def fetch_contracts_scoped(self, notice_nos, since, until):
        # type: (set, date, date) -> Iterator[Dict]
        """계약 수집 (1일 단위 스윕 + 어댑터단 공사 100억↑ 필터)."""
        kept = 0
        for ws, we in self._date_windows(since, until, _CONTRACT_LIMIT_DAYS):
            for item in self._request(_CONTRACT_OP, self._contract_params(ws, we)):
                if self.is_large_construction_contract(item):
                    kept += 1
                    yield item
        logger.info("[G2B_OPNSTD] 계약 일별 스윕 완료 %s~%s: 공사100억↑ %d건", since, until, kept)

    def fetch_awards_scoped(self, notice_nos, since, until):
        # type: (set, date, date) -> Iterator[Dict]
        """낙찰 수집 — 개방표준 낙찰 API는 공고번호 타겟 불가로 레거시 폴백에서는 생략."""
        logger.info("[G2B_OPNSTD] 낙찰 스코프 수집 생략(개방표준 API 공고번호 타겟 불가)")
        return iter(())

    def normalize(self, raw):
        # type: (dict) -> dict
        estimated_price, vat_included = self._estimated_price_vat_excl(raw)
        notice_no  = raw.get("bidNtceNo") or raw.get("ntceNo")
        notice_rev = self._to_int(raw.get("bidNtceOrd")) or 0
        payload_hash = hashlib.sha256(
            json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str).encode()
        ).hexdigest()

        notice_url = None
        if notice_no:
            notice_url = (
                "https://www.g2b.go.kr/link/PNPE027_01/single/"
                f"?bidPbancNo={notice_no}&bidPbancOrd={notice_rev:03d}"
            )

        row = {
            "notice_id":               "{}:{}:{}".format(self.source, notice_no, notice_rev),
            "source":                  self.source,
            "notice_no":               notice_no,
            "notice_rev":              notice_rev,
            "agency_code":             "G2B",
            "title":                   raw.get("bidNtceNm"),
            "work_type":               "공사" if self._is_construction(raw) else (raw.get("bsnsDivNm") or "용역"),
            "construction_type":       self._construction_type(raw),
            "is_long_term_continuing": detect_long_term_from_raw(raw, _LT_KEYS),
            "bid_method":              raw.get("cntrctCnclsMthdNm") or raw.get("bidwinrDcsnMthdNm"),
            "estimated_price":         estimated_price,
            "vat_included":            vat_included,
            "posted_at":               raw.get("bidNtceDate"),
            "bid_open_at":             raw.get("opengDate") or raw.get("bidClseDate"),
            "status":                  raw.get("bidNtceSttusNm") or raw.get("cntrctCnclsSttusNm") or "공고중",
            "demand_inst":             raw.get("dmndInsttNm"),   # 수요기관명
            "notice_inst":             raw.get("ntceInsttNm"),   # 공고기관명(발주처)
            "notice_url":              notice_url,
            "raw_payload":             raw,
            "source_hash":             payload_hash,
            "collected_at":            None,
            "_award_corp":             raw.get("fnlSucsfCorpNm"),
            "_award_corp_bizrno":      raw.get("fnlSucsfCorpBizrno"),
            "_award_amt":              self._to_int(raw.get("fnlSucsfAmt")),
            "_award_rate":             raw.get("fnlSucsfRt"),
            "_contract_amt":           self._to_int(raw.get("cntrctAmt")),
            "_contract_date":          raw.get("cntrctCnclsDate"),
            "_demand_inst":            raw.get("dmndInsttNm"),
        }
        tier, reason = classify_notice_guarantee(row)
        row["guarantee_tier"] = tier
        row["guarantee_reason"] = reason
        return row

    def normalize_contract(self, raw):
        # type: (dict) -> dict
        """계약 레코드를 계약 중심 스키마로 변환 (체결일 기준 독립 수집용)."""
        ord_val = self._to_int(raw.get("cntrctChgOrd") or raw.get("cntrctOrd"))
        contract_ord = ord_val if ord_val is not None else 0
        is_joint = str(raw.get("cmmnCntrctYn", "")).upper() == "Y"
        row = {
            "source":               self.source,
            "notice_no":            raw.get("bidNtceNo"),
            "contract_no":          raw.get("cntrctNo"),
            "unity_contract_no":    raw.get("untyCntrctNo"),
            "contract_name":        raw.get("cntrctNm") or raw.get("bidNtceNm"),
            "bsns_div":             raw.get("bsnsDivNm"),
            "contract_price":       self._to_int(raw.get("cntrctAmt")),
            "total_contract_price": self._to_int(raw.get("ttalCntrctAmt")),
            "contracted_at":        raw.get("cntrctCnclsDate"),
            "contract_method":      raw.get("cntrctCnclsMthdNm"),
            "contract_status":      raw.get("cntrctCnclsSttusNm"),
            "contract_ord":         contract_ord,
            "is_long_term":         raw.get("lngtrmCtnuDivNm"),
            "is_joint_contract":    is_joint,
            "joint_contractors":    None,
            "demand_inst":          raw.get("dmndInsttNm"),
            "contract_inst":        raw.get("cntrctInsttNm"),
            "contractor_name":      raw.get("rprsntCorpNm"),
            "contractor_bizno":     raw.get("rprsntCorpBizrno"),
            "contract_period":      raw.get("cntrctPrd"),
            "raw_payload":          raw,
        }
        tier, reason = classify_contract_guarantee(row)
        row["guarantee_tier"] = tier
        row["guarantee_reason"] = reason
        return row

    def is_large_construction_contract(self, raw):
        # type: (dict) -> bool
        """공사 + 100억↑ 계약인지 (raw 레코드 기준, 빠른 사전 필터).

        장기계속공사의 차수(연차) 계약은 cntrctAmt(이번 차수 금액)가 100억
        미만이어도 ttalCntrctAmt(총계약금액)가 100억↑이면 대상이다.
        """
        bsns = str(raw.get("bsnsDivNm", "")).strip()
        name = str(raw.get("cntrctNm") or raw.get("bidNtceNm") or "")
        if "공사" not in bsns or is_non_construction_service(name, bsns):
            return False
        amounts = [a for a in (self._to_int(raw.get("cntrctAmt")),
                               self._to_int(raw.get("ttalCntrctAmt"))) if a is not None]
        return bool(amounts) and max(amounts) >= CONTRACT_MIN_PRICE

    def health_check(self):
        # type: () -> bool
        try:
            today = date.today()
            begin = (today - timedelta(days=2)).strftime("%Y%m%d") + "0000"
            end = today.strftime("%Y%m%d") + "2359"
            for _ in self._request(
                _NOTICE_OP,
                {"bidNtceBgnDt": begin, "bidNtceEndDt": end},
                max_pages=1,
            ):
                break
            return True
        except Exception:
            return False
