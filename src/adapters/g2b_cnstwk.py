"""g2b_cnstwk.py — 조달청 나라장터 공사 전용 OpenAPI 어댑터.

공공데이터개방표준서비스(PubDataOpnStdService, 전 업종 통합·계약 1일 제한) 대신
공사 전용 3개 서비스를 사용하여 물품/용역 노이즈와 호출량을 대폭 줄인다:
  1. 입찰공고정보서비스 (15129394)
     - https://apis.data.go.kr/1230000/ad/BidPublicInfoService02/getBidPblancListInfoCnstwk02
     - (HTTP 404 또는 resultCode=12 시 구버전 BidPublicInfoService/getBidPblancListInfoCnstwk 자동 폴백)
  2. 낙찰정보서비스 (15129397)
     - https://apis.data.go.kr/1230000/as/ScsbidInfoService/getScsbidListSttusCnstwk
  3. 계약정보서비스 (15129427)
     - https://apis.data.go.kr/1230000/ao/CntrctInfoService/getCntrctInfoListCnstwk

2026-11-10 조달청 조회기간 단축 정책 반영:
  - 3개 오퍼레이션 모두 조회범위를 7일 단위 윈도우로 자동 분할 호출한다.
"""
import hashlib
import json
import logging
import os
import re
import time
from datetime import date, timedelta
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import requests

from .base import BaseProcurementAdapter, CONSTRUCTION_MIN_PRICE
from ..guarantee_classifier import (
    classify_construction_type,
    classify_contract_guarantee,
    classify_notice_guarantee,
    is_non_construction_service,
)
from ..http_client import (
    NonRetryableAPIError,
    RetryableResponseError,
    get_with_retry,
)
from ..long_term_detector import detect_long_term_from_raw

logger = logging.getLogger(__name__)

_MAX_PAGES = 2000
_WINDOW_DAYS = 7  # 2026-11-10 이후 공사 전용 API 최대 조회기간(7일)

# 1. 입찰공고정보서비스 (15129394)
_BID_BASE_V2 = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService02"
_BID_OP_V2 = "getBidPblancListInfoCnstwk02"
_BID_BASE_V1 = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService"
_BID_OP_V1 = "getBidPblancListInfoCnstwk"

# 2. 낙찰정보서비스 (15129397)
_AWARD_BASE = "https://apis.data.go.kr/1230000/as/ScsbidInfoService"
_AWARD_OP = "getScsbidListSttusCnstwk"

# 3. 계약정보서비스 (15129427)
_CONTRACT_BASE = "https://apis.data.go.kr/1230000/ao/CntrctInfoService"
_CONTRACT_OP = "getCntrctInfoListCnstwk"

# data.go.kr 게이트웨이/서비스 에러코드 분류
_RETRYABLE_RESULT_CODES = {"01", "04", "05", "23"}
_RATE_LIMIT_RESULT_CODES = {"23"}
_AUTH_HINT_CODES = {"20", "30", "31", "32"}

# 장기계속 판별 대상 필드
_NOTICE_LT_KEYS = [
    "cntrctCnclsMthdNm", "bidNtceNm", "rgstTyNm", "lngTmCntrctYn",
    "lngtrmCtnuDivNm", "sucsfbidMthdNm", "ntceKindNm",
]
_CONTRACT_LT_KEYS = [
    "lngtrmCtnuDivNm", "cntrctCnclsMthdNm", "cnstwkNm", "cntrctNm", "cntrctRefNo",
]

_BIZNO_RE = re.compile(r"^\d{3}-?\d{2}-?\d{5}$")
_SHARE_RE = re.compile(r"^\d+(?:\.\d+)?%?$")
_BRACKET_RE = re.compile(r"\[([^\]]+)\]")
_ROLE_TOKENS = {"Y", "N", "대표", "대표사", "구성원", "공동수급", "공동수급자", "주계약자", "단독", "계약상대자", "공급업체"}

CONTRACT_MIN_PRICE = CONSTRUCTION_MIN_PRICE


def validate_data_go_kr_json_response(resp, service_name: str = "G2B") -> dict:
    """data.go.kr JSON 응답 검증 (g2b_cnstwk / g2b_opnstd 공용).

    - 빈 본문·HTML 점검·XML 일시 에러(01/04/05/23) → RetryableResponseError
    - 인증/활용신청/파라미터/폐기 에러(10/12/20/22/29/30/31/32 등) → NonRetryableAPIError
    - 정상 JSON 응답 → 파싱된 dict 반환
    """
    text = (getattr(resp, "text", None) or "").strip()
    if not text:
        raise RetryableResponseError(f"[{service_name}] 빈 응답 수신")

    # data.go.kr 게이트웨이는 type=json 요청에도 장애·인증오류 시 XML을 내려준다.
    if text.startswith("<"):
        try:
            root = ET.fromstring(text)
            code = (
                root.findtext(".//returnReasonCode")
                or root.findtext(".//resultCode")
                or ""
            ).strip()
            msg = (
                root.findtext(".//returnAuthMsg")
                or root.findtext(".//errMsg")
                or root.findtext(".//resultMsg")
                or text[:160]
            ).strip()
        except ET.ParseError:
            raise RetryableResponseError(
                f"[{service_name}] 비JSON/HTML 응답 수신: {text[:160]}"
            )
        if code in _RETRYABLE_RESULT_CODES or not code:
            raise RetryableResponseError(
                f"[{service_name}] 게이트웨이 일시 오류 (code={code or 'XML'}): {msg}",
                is_rate_limit=(code in _RATE_LIMIT_RESULT_CODES),
            )
        hint = ""
        if code in _AUTH_HINT_CODES:
            hint = " — 공공데이터포털(data.go.kr)에서 해당 서비스 활용신청 및 인증키 상태를 확인하세요."
        raise NonRetryableAPIError(
            f"[{service_name}] API 오류 (code={code}): {msg}{hint}",
            code=code,
        )

    try:
        data = json.loads(text)
    except ValueError:
        raise RetryableResponseError(
            f"[{service_name}] JSON 파싱 실패: {text[:160]}"
        )

    if not isinstance(data, dict):
        raise RetryableResponseError(
            f"[{service_name}] 예상 밖 JSON 타입: {type(data).__name__}"
        )

    # 일부 조달청 API는 오류 시 {"nkoneps.com.response.ResponseError": {"header": ...}} 반환
    header = None
    if "response" in data and isinstance(data["response"], dict):
        header = data["response"].get("header")
    else:
        for k, v in data.items():
            if "ResponseError" in str(k) and isinstance(v, dict):
                header = v.get("header") or v
                break

    if isinstance(header, dict):
        code = str(header.get("resultCode", "")).strip()
        msg = str(header.get("resultMsg", "")).strip()
        if code and code != "00":
            if code in _RETRYABLE_RESULT_CODES:
                raise RetryableResponseError(
                    f"[{service_name}] 일시 오류 (resultCode={code}): {msg}",
                    is_rate_limit=(code in _RATE_LIMIT_RESULT_CODES),
                )
            hint = ""
            if code in _AUTH_HINT_CODES:
                hint = " — 공공데이터포털 활용신청/인증키 확인 필요"
            raise NonRetryableAPIError(
                f"[{service_name}] API 오류 (resultCode={code}): {msg}{hint}",
                code=code,
            )

    return data


def _extract_bracket_entries(raw_str: Optional[str]) -> List[str]:
    """`[...][...]` 또는 `[...], [...]` 형식에서 대괄호 항목 목록을 추출한다."""
    if not raw_str:
        return []
    s = str(raw_str).strip()
    if not s:
        return []
    matches = _BRACKET_RE.findall(s)
    if matches:
        return [m.strip() for m in matches if m.strip()]
    return [s]


def parse_dminstt_list(dminstt_list: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """조달청 CntrctInfoService의 dminsttList(`[1^기관코드^기관명^...]`)에서
    대표 수요기관명과 기관코드를 추출한다.
    """
    entries = _extract_bracket_entries(dminstt_list)
    if not entries:
        return None, None
    parts = [p.strip() for p in entries[0].split("^")]
    if len(parts) >= 3:
        code = parts[1] or None
        name = parts[2] or None
        return name, code
    if len(parts) == 2:
        return (parts[1] or None), (parts[0] or None)
    return (parts[0] or None), None


def parse_corp_list(
    corp_list: Optional[str],
) -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
    """조달청 CntrctInfoService의 corpList에서 계약상대자 정보를 추출한다.

    반환: (대표사명, 대표사_사업자번호, 공동수급_요약문자열, 공동계약여부)
    지원 포맷:
      - 10필드 표준: [순번^계약구분^주계약구분^업체명^대표자^지분율^전화^주소^대표여부^사업자번호]
      - 축약 포맷:   [순번^대표여부(Y/N)^업체명^대표자^지분율^사업자번호]
      - 단순 문자열: "현대건설(주)"
    """
    entries = _extract_bracket_entries(corp_list)
    if not entries:
        return None, None, None, False

    parsed = []
    for entry in entries:
        parts = [p.strip() for p in entry.split("^")]
        if len(parts) == 1:
            parsed.append({
                "name": parts[0] or None,
                "bizno": None,
                "share": None,
                "is_rep": True,
            })
            continue

        bizno = next((p for p in parts if _BIZNO_RE.match(p)), None)
        is_rep = any(
            p.upper() == "Y" or "대표" in p or "주계약" in p
            for p in parts
        )

        # 업체명 위치 추론: 10필드 표준은 index 3, 축약 포맷은 index 2
        name = None
        if len(parts) >= 8:
            name = parts[3] or parts[2] or None
        elif len(parts) >= 4:
            if parts[1].upper() in _ROLE_TOKENS or parts[1] in _ROLE_TOKENS:
                if parts[2] in _ROLE_TOKENS and parts[3]:
                    name = parts[3]
                else:
                    name = parts[2] or parts[3] or None
            else:
                name = parts[2] or parts[1] or None
        elif len(parts) >= 3:
            name = parts[2] or parts[1] or None
        else:
            name = parts[1] or parts[0] or None

        # 지분율 추론 (순번 index 0 및 사업자번호 제외)
        share = None
        for idx in (5, 4):
            if idx < len(parts):
                cand = parts[idx]
                if cand and cand != bizno and _SHARE_RE.match(cand):
                    share = cand.rstrip("%")
                    break

        if name:
            parsed.append({
                "name": name,
                "bizno": bizno,
                "share": share,
                "is_rep": is_rep,
            })

    if not parsed:
        return None, None, None, False

    rep = next((p for p in parsed if p["is_rep"]), parsed[0])
    is_joint = len(parsed) > 1
    summary = None
    if is_joint:
        labels = [
            f"{p['name']}({p['share']}%)" if p.get("share") else p["name"]
            for p in parsed
        ]
        summary = ", ".join(labels)

    return rep["name"], rep["bizno"], summary, is_joint


class G2BCnstwkAdapter(BaseProcurementAdapter):
    """조달청 공사 전용 OpenAPI 어댑터 (입찰공고 + 낙찰 + 계약)."""

    source = "g2b"
    agency_codes = ["G2B"]

    def __init__(self, api_key: Optional[str] = None, timeout: int = 30,
                 rate_limit: float = 0.2):
        raw_key = api_key or os.getenv("G2B_API_KEY")
        if not raw_key:
            raise ValueError("G2B_API_KEY 환경변수가 없습니다.")
        # Encoding/Decoding 키 혼용 시 이중 인코딩(%→%25) 방지
        self.api_key = unquote(raw_key)
        self.timeout = timeout
        self.rate_limit = rate_limit
        self.session = requests.Session()
        self._use_bid_v1 = False

    # ------------------------------------------------------------------ #
    # 내부 HTTP / 윈도우 분할                                               #
    # ------------------------------------------------------------------ #

    def _date_windows(self, since: date, until: date,
                      days: int = _WINDOW_DAYS) -> Iterator[Tuple[date, date]]:
        cursor = since
        while cursor <= until:
            end = min(cursor + timedelta(days=days - 1), until)
            yield cursor, end
            cursor = end + timedelta(days=1)

    def _request_pages(
        self,
        base_url: str,
        operation: str,
        params: dict,
        service_name: str,
        max_pages: int = _MAX_PAGES,
    ) -> Iterator[Dict]:
        url = f"{base_url}/{operation}"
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
                    resp, service_name=service_name
                )

            resp = get_with_retry(
                url,
                query,
                timeout=self.timeout,
                session=self.session,
                label=service_name,
                max_retries=6,
                backoff_base=3.0,
                validate_response=_validate,
            )
            data = parsed_holder.get("data")
            if data is None:
                data = validate_data_go_kr_json_response(resp, service_name=service_name)

            body = data.get("response", {}).get("body", {})
            total_count = int(body.get("totalCount", 0) or 0)
            items = body.get("items", [])

            if isinstance(items, dict):
                items = items.get("item", [])
            if isinstance(items, dict):
                items = [items]
            items = items or []

            if page_no == 1 and total_count > 5000:
                logger.info("[%s] %s totalCount=%d — 대량 수집 시작",
                            service_name, operation, total_count)

            for item in items:
                yield item
            fetched += len(items)

            if fetched >= total_count or not items:
                break
            if page_no >= max_pages:
                logger.warning("[%s] %s max_pages=%d 도달, 중단 (total=%d fetched=%d)",
                               service_name, operation, max_pages, total_count, fetched)
                break
            page_no += 1
            if page_no % 50 == 0:
                logger.info("[%s] %s 진행 page=%d fetched=%d/%d",
                            service_name, operation, page_no, fetched, total_count)
            if self.rate_limit:
                time.sleep(self.rate_limit)

    def _request_bid_window(self, params: dict, max_pages: int = _MAX_PAGES) -> Iterator[Dict]:
        """BidPublicInfoService02 호출. HTTP 404 또는 resultCode=12 시 구버전 자동 폴백."""
        if not self._use_bid_v1:
            try:
                yield from self._request_pages(
                    _BID_BASE_V2, _BID_OP_V2, params,
                    service_name="G2B:BidCnstwk02", max_pages=max_pages,
                )
                return
            except requests.HTTPError as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status != 404:
                    raise
                logger.warning("[G2B] BidPublicInfoService02 404 — 구버전 BidPublicInfoService로 폴백")
                self._use_bid_v1 = True
            except NonRetryableAPIError as e:
                if e.code != "12":
                    raise
                logger.warning("[G2B] BidPublicInfoService02 code=12 — 구버전 BidPublicInfoService로 폴백")
                self._use_bid_v1 = True

        yield from self._request_pages(
            _BID_BASE_V1, _BID_OP_V1, params,
            service_name="G2B:BidCnstwk", max_pages=max_pages,
        )

    # ------------------------------------------------------------------ #
    # Fetch (입찰공고 / 낙찰 / 계약 — 모두 7일 단위 분할)                      #
    # ------------------------------------------------------------------ #

    def fetch_notices(self, since: date, until: date) -> Iterator[Dict]:
        """공사 입찰공고 수집 (inqryDiv=1 등록일시 기준, 7일 단위 분할)."""
        for ws, we in self._date_windows(since, until):
            params = {
                "inqryDiv": "1",
                "inqryBgnDt": ws.strftime("%Y%m%d") + "0000",
                "inqryEndDt": we.strftime("%Y%m%d") + "2359",
            }
            yield from self._request_bid_window(params)

    def fetch_awards(self, since: date, until: date) -> Iterator[Dict]:
        """공사 최종낙찰자 수집 (inqryDiv=1 입력일시 기준, 7일 단위 분할)."""
        for ws, we in self._date_windows(since, until):
            params = {
                "inqryDiv": "1",
                "inqryBgnDt": ws.strftime("%Y%m%d") + "0000",
                "inqryEndDt": we.strftime("%Y%m%d") + "2359",
            }
            yield from self._request_pages(
                _AWARD_BASE, _AWARD_OP, params, service_name="G2B:ScsbidCnstwk",
            )

    def fetch_awards_scoped(self, notice_nos: set, since: date, until: date) -> Iterator[Dict]:
        """공사 낙찰 수집 — 알려진 공고번호 매칭 또는 낙찰금액 100억↑ 건만 스트리밍 통과.

        대형공사는 공고→개찰/낙찰까지 1~4개월 시차가 있으므로, 당월 공고번호에 없더라도
        낙찰금액이 100억 이상이면 보관하여 누적 DB 크로스-월 조인에 활용한다.
        """
        kept = 0
        for item in self.fetch_awards(since, until):
            nno = item.get("bidNtceNo") or item.get("ntceNo")
            amt = self._to_int(item.get("sucsfbidAmt") or item.get("fnlSucsfAmt"))
            if (nno and nno in notice_nos) or (amt is not None and amt >= CONTRACT_MIN_PRICE):
                kept += 1
                yield item
        logger.info("[G2B] 공사 낙찰 수집 완료 %s~%s: 대상 %d건", since, until, kept)

    def fetch_contracts(self, since: date, until: date) -> Iterator[Dict]:
        """공사 계약현황 수집 (inqryDiv=1 등록일시 기준, 7일 단위 분할)."""
        for ws, we in self._date_windows(since, until):
            params = {
                "inqryDiv": "1",
                "inqryBgnDt": ws.strftime("%Y%m%d") + "0000",
                "inqryEndDt": we.strftime("%Y%m%d") + "2359",
            }
            yield from self._request_pages(
                _CONTRACT_BASE, _CONTRACT_OP, params, service_name="G2B:CntrctCnstwk",
            )

    def fetch_contracts_scoped(self, notice_nos: set, since: date, until: date) -> Iterator[Dict]:
        """공사 계약 수집 — 공사 전용 7일 스윕 + 100억↑ 사전 필터."""
        kept = 0
        for item in self.fetch_contracts(since, until):
            if self.is_large_construction_contract(item):
                kept += 1
                yield item
        logger.info("[G2B] 공사 계약 수집 완료 %s~%s: 100억↑ %d건", since, until, kept)

    # ------------------------------------------------------------------ #
    # 파싱 헬퍼                                                             #
    # ------------------------------------------------------------------ #

    def _clean(self, v) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip()
        return s if s not in ("", "-") else None

    def _to_int(self, value) -> Optional[int]:
        if value in (None, "", "-"):
            return None
        try:
            return int(float(str(value).replace(",", "").replace("원", "").strip()))
        except (ValueError, TypeError):
            return None

    def _to_float(self, value) -> Optional[float]:
        if value in (None, "", "-"):
            return None
        try:
            return float(str(value).replace(",", "").replace("%", "").strip())
        except (ValueError, TypeError):
            return None

    def _estimated_price_vat_excl(self, raw: dict) -> Tuple[Optional[int], bool]:
        """추정가격(VAT 제외) 반환.

        - presmptPrce(추정가격)는 국가계약법상 VAT 제외 금액(단, vatIncldYn=='Y' 명시 시 환산).
        - presmptPrce 부재 시 asignBdgtAmt/bdgtAmt/estmtPrce에서 VAT 차감 또는 /1.1 환산.
        """
        presmpt = self._to_int(raw.get("presmptPrce"))
        if presmpt:
            if str(raw.get("vatIncldYn", "")).upper() == "Y":
                return int(presmpt / 1.1), True
            return presmpt, False

        for key in ("asignBdgtAmt", "bdgtAmt", "estmtPrce", "bssAmt"):
            amt = self._to_int(raw.get(key))
            if amt:
                vat = self._to_int(raw.get("VAT") or raw.get("vat"))
                if vat and 0 < vat < amt:
                    return amt - vat, True
                if str(raw.get("vatIncldYn", "")).upper() == "Y":
                    return int(amt / 1.1), True
                return amt, False
        return None, False

    def _work_type(self, raw: dict) -> str:
        bsns = self._clean(raw.get("bsnsDivNm"))
        title = self._clean(raw.get("bidNtceNm")) or ""
        if is_non_construction_service(title, bsns):
            return bsns if (bsns and "공사" not in bsns) else "용역"
        if bsns:
            return "공사" if "공사" in bsns else bsns
        # 공사 전용 엔드포인트(getBidPblancListInfoCnstwk02)는 bsnsDivNm 없이 공사만 반환
        return "공사"

    def _construction_type(self, raw: dict) -> Optional[str]:
        return classify_construction_type(
            raw.get("mainCnsttyNm"),
            raw.get("subsiCnsttyNm1"),
            raw.get("indstrytyNm"),
            raw.get("bidprcPsblIndstrytyNm"),
            raw.get("indstrytyLmtYn"),
            raw.get("bidNtceNm"),
        )

    def _bid_method(self, raw: dict) -> Optional[str]:
        parts = []
        for k in ("sucsfbidMthdNm", "cntrctCnclsMthdNm", "bidwinrDcsnMthdNm", "bidMethdNm"):
            v = self._clean(raw.get(k))
            if v and v not in parts:
                parts.append(v)
        return " / ".join(parts) if parts else None

    def _notice_url(self, raw: dict, notice_no: Optional[str], notice_rev: int) -> Optional[str]:
        direct = self._clean(raw.get("bidNtceDtlUrl") or raw.get("bidNtceUrl"))
        if direct:
            return direct
        if notice_no:
            return (
                "https://www.g2b.go.kr/link/PNPE027_01/single/"
                f"?bidPbancNo={notice_no}&bidPbancOrd={notice_rev:03d}"
            )
        return None

    # ------------------------------------------------------------------ #
    # Normalize                                                            #
    # ------------------------------------------------------------------ #

    def normalize(self, raw: dict) -> dict:
        estimated_price, vat_included = self._estimated_price_vat_excl(raw)
        notice_no = self._clean(raw.get("bidNtceNo") or raw.get("ntceNo"))
        notice_rev = self._to_int(raw.get("bidNtceOrd")) or 0
        payload_hash = hashlib.sha256(
            json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str).encode()
        ).hexdigest()

        status = (
            self._clean(raw.get("ntceKindNm"))
            or self._clean(raw.get("bidNtceSttusNm"))
            or self._clean(raw.get("cntrctCnclsSttusNm"))
            or "공고중"
        )
        demand_inst = self._clean(raw.get("dminsttNm") or raw.get("dmndInsttNm"))
        notice_inst = self._clean(raw.get("ntceInsttNm"))

        row = {
            "notice_id":               f"{self.source}:{notice_no}:{notice_rev}",
            "source":                  self.source,
            "notice_no":               notice_no,
            "notice_rev":              notice_rev,
            "agency_code":             self.agency_codes[0],
            "title":                   self._clean(raw.get("bidNtceNm")),
            "work_type":               self._work_type(raw),
            "construction_type":       self._construction_type(raw),
            "is_long_term_continuing": detect_long_term_from_raw(raw, _NOTICE_LT_KEYS),
            "bid_method":              self._bid_method(raw),
            "estimated_price":         estimated_price,
            "vat_included":            vat_included,
            "posted_at":               self._clean(raw.get("bidNtceDt") or raw.get("bidNtceDate")),
            "bid_open_at":             self._clean(
                raw.get("opengDt") or raw.get("opengDate")
                or raw.get("bidClseDt") or raw.get("bidClseDate")
            ),
            "status":                  status,
            "demand_inst":             demand_inst,
            "notice_inst":             notice_inst,
            "notice_url":              self._notice_url(raw, notice_no, notice_rev),
            "raw_payload":             raw,
            "source_hash":             payload_hash,
            "collected_at":            None,
            # 하위 호환 임시 필드 (run_monthly가 DB 적재 전 '_' 접두어 제거)
            "_award_corp":             self._clean(raw.get("bidwinnrNm") or raw.get("fnlSucsfCorpNm")),
            "_award_corp_bizrno":      self._clean(raw.get("bidwinnrBizno") or raw.get("fnlSucsfCorpBizrno")),
            "_award_amt":              self._to_int(raw.get("sucsfbidAmt") or raw.get("fnlSucsfAmt")),
            "_award_rate":             self._to_float(raw.get("sucsfbidRate") or raw.get("fnlSucsfRt")),
            "_contract_amt":           self._to_int(raw.get("thtmCntrctAmt") or raw.get("cntrctAmt")),
            "_contract_date":          self._clean(raw.get("cntrctDate") or raw.get("cntrctCnclsDate")),
            "_demand_inst":            demand_inst,
        }
        tier, reason = classify_notice_guarantee(row)
        row["guarantee_tier"] = tier
        row["guarantee_reason"] = reason
        return row

    def normalize_award(self, raw: dict) -> dict:
        """ScsbidInfoService/getScsbidListSttusCnstwk 레코드 정규화."""
        bidder = self._clean(raw.get("bidwinnrNm") or raw.get("fnlSucsfCorpNm"))
        return {
            "source":        self.source,
            "notice_no":     self._clean(raw.get("bidNtceNo") or raw.get("ntceNo")),
            "bidder_name":   bidder,
            "bidder_biz_no": self._clean(raw.get("bidwinnrBizno") or raw.get("fnlSucsfCorpBizrno")),
            "award_price":   self._to_int(raw.get("sucsfbidAmt") or raw.get("fnlSucsfAmt")),
            "award_rate":    self._to_float(raw.get("sucsfbidRate") or raw.get("fnlSucsfRt")),
            "awarded_at":    self._clean(
                raw.get("rlOpengDt") or raw.get("fnlSucsfDate") or raw.get("opengDt")
            ),
            "winner_status": "낙찰" if bidder else self._clean(raw.get("progrsDivCdNm")),
            "expect_price":  self._to_int(raw.get("presmptPrce") or raw.get("bssAmt")),
            "raw_payload":   raw,
        }

    def normalize_contract(self, raw: dict) -> dict:
        """CntrctInfoService/getCntrctInfoListCnstwk 레코드 정규화."""
        # 수요기관: dminsttList 우선 파싱, 없으면 dmndInsttNm/dminsttNm 폴백
        parsed_inst, _ = parse_dminstt_list(raw.get("dminsttList"))
        demand_inst = (
            parsed_inst
            or self._clean(raw.get("dmndInsttNm"))
            or self._clean(raw.get("dminsttNm"))
        )

        # 계약상대자: corpList 파싱(대표사 + 공동수급 요약), 없으면 rprsntCorpNm 폴백
        rep_name, rep_bizno, joint_summary, is_joint_parsed = parse_corp_list(raw.get("corpList"))
        contractor_name = rep_name or self._clean(raw.get("rprsntCorpNm"))
        contractor_bizno = rep_bizno or self._clean(raw.get("rprsntCorpBizrno"))
        is_joint = (
            is_joint_parsed
            or str(raw.get("cmmnCntrctYn", "")).upper() == "Y"
        )

        # 변경차수: cntrctChgOrd / chgOrd / cntrctOrd
        ord_val = self._to_int(
            raw.get("cntrctChgOrd")
            if raw.get("cntrctChgOrd") not in (None, "")
            else (
                raw.get("chgOrd")
                if raw.get("chgOrd") not in (None, "")
                else raw.get("cntrctOrd")
            )
        )
        contract_ord = ord_val if ord_val is not None else 0

        # 장기계속 여부
        lt_label = self._clean(raw.get("lngtrmCtnuDivNm"))
        if not lt_label and detect_long_term_from_raw(raw, _CONTRACT_LT_KEYS):
            lt_label = "장기계속"

        contract_name = self._clean(
            raw.get("cnstwkNm") or raw.get("cntrctNm") or raw.get("bidNtceNm")
        )
        bsns_div = self._clean(raw.get("bsnsDivNm")) or "공사"
        contract_price = self._to_int(
            raw.get("thtmCntrctAmt")
            if raw.get("thtmCntrctAmt") not in (None, "")
            else raw.get("cntrctAmt")
        )
        total_price = self._to_int(
            raw.get("totCntrctAmt")
            if raw.get("totCntrctAmt") not in (None, "")
            else raw.get("ttalCntrctAmt")
        )
        if contract_price is None:
            contract_price = total_price
        start_date = self._clean(raw.get("cbgnDate"))
        end_date = self._clean(raw.get("ttalCcmplDate") or raw.get("thtmCcmplDate"))
        period = self._clean(raw.get("cntrctPrd"))
        if not period and (start_date or end_date):
            period = f"{start_date or ''}~{end_date or ''}".strip("~")

        row = {
            "source":               self.source,
            "notice_no":            self._clean(raw.get("ntceNo") or raw.get("bidNtceNo")),
            "contract_no":          self._clean(raw.get("dcsnCntrctNo") or raw.get("cntrctNo")),
            "unity_contract_no":    self._clean(raw.get("untyCntrctNo")),
            "contract_name":        contract_name,
            "bsns_div":             bsns_div,
            "contract_price":       contract_price,
            "total_contract_price": total_price,
            "contracted_at":        self._clean(raw.get("cntrctDate") or raw.get("cntrctCnclsDate")),
            "contract_method":      self._clean(raw.get("cntrctCnclsMthdNm")),
            "contract_status":      self._clean(raw.get("cntrctCnclsSttusNm")) or ("변경계약" if contract_ord > 0 else "신규계약"),
            "contract_ord":         contract_ord,
            "is_long_term":         lt_label,
            "is_joint_contract":    is_joint,
            "joint_contractors":    joint_summary,
            "demand_inst":          demand_inst,
            "contract_inst":        self._clean(raw.get("cntrctInsttNm")),
            "contractor_name":      contractor_name,
            "contractor_bizno":     contractor_bizno,
            "contract_period":      period,
            "start_date":           start_date,
            "end_date":             end_date,
            "raw_payload":          raw,
        }
        tier, reason = classify_contract_guarantee(row)
        row["guarantee_tier"] = tier
        row["guarantee_reason"] = reason
        return row

    def is_large_construction_contract(self, raw: dict) -> bool:
        """공사 + (금차계약금액 또는 총계약금액) 100억↑ 사전 필터."""
        bsns = self._clean(raw.get("bsnsDivNm"))
        name = self._clean(raw.get("cnstwkNm") or raw.get("cntrctNm") or raw.get("bidNtceNm"))
        if is_non_construction_service(name, bsns):
            return False
        amounts = [
            a for a in (
                self._to_int(raw.get("thtmCntrctAmt")),
                self._to_int(raw.get("cntrctAmt")),
                self._to_int(raw.get("totCntrctAmt")),
                self._to_int(raw.get("ttalCntrctAmt")),
            )
            if a is not None
        ]
        return bool(amounts) and max(amounts) >= CONTRACT_MIN_PRICE

    def health_check(self) -> bool:
        try:
            today = date.today()
            begin = (today - timedelta(days=2)).strftime("%Y%m%d") + "0000"
            end = today.strftime("%Y%m%d") + "2359"
            for _ in self._request_bid_window(
                {"inqryDiv": "1", "inqryBgnDt": begin, "inqryEndDt": end},
                max_pages=1,
            ):
                break
            return True
        except Exception:
            return False
