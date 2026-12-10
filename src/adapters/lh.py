import hashlib
import json
import logging
import os
from collections import OrderedDict
from datetime import date
from typing import Iterator, List, Optional
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import requests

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

BASE_URL = "http://openapi.ebid.lh.or.kr/ebid.com.openapi.service"
CONSTRUCTION_MIN_PRICE = 10_000_000_000  # 100억 VAT 제외
REQUEST_INTERVAL = 1.0  # 초당 최대 1 req
MAX_RETRIES = 4         # 커넥션 거부/타임아웃 시 지수 백오프 재시도 횟수

_RETRYABLE_RESULT_CODES = {"01", "04", "05", "23"}
_RATE_LIMIT_RESULT_CODES = {"23"}
_LT_NOTICE_KEYS = ["bidnmKor", "sunjungNm", "tndrCtrctMedCd", "tndrCtrctMedNm"]
_LT_CONTRACT_KEYS = ["ctrctNm", "tndrCtrctMedNm"]


def _parse_and_validate_lh_xml(text: str, endpoint: str) -> ET.Element:
    """LH e-Bid XML 응답을 파싱하고 resultCode를 검증한다."""
    body = (text or "").strip()
    if not body:
        raise RetryableResponseError(f"[LH:{endpoint}] 빈 응답 수신")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise RetryableResponseError(
            f"[LH:{endpoint}] XML 파싱 실패(점검 HTML 의심): {body[:160]}"
        ) from e

    if root.tag.lower() == "html":
        raise RetryableResponseError(
            f"[LH:{endpoint}] HTML 점검/오류 페이지 수신: {body[:160]}"
        )

    code = (
        root.findtext(".//resultCode")
        or root.findtext(".//returnReasonCode")
        or ""
    ).strip()
    msg = (
        root.findtext(".//resultMsg")
        or root.findtext(".//returnAuthMsg")
        or root.findtext(".//errMsg")
        or ""
    ).strip()

    if code and code != "00":
        if code in _RETRYABLE_RESULT_CODES:
            raise RetryableResponseError(
                f"[LH:{endpoint}] 일시 오류 (resultCode={code}): {msg}",
                is_rate_limit=(code in _RATE_LIMIT_RESULT_CODES),
            )
        raise NonRetryableAPIError(
            f"[LH:{endpoint}] API 오류 (resultCode={code}): {msg}",
            code=code,
        )
    return root


class LHAdapter:
    """
    LH e-Bid OpenAPI 어댑터.
    입찰공고(OpenBidInfoList) / 개찰결과(OpenTenderopenList) / 계약현황(OpenContractInfoList)
    3개 엔드포인트를 사용하며, bidNum으로 조인 가능하다.
    """
    source = "lh"
    agency_codes = ["LH"]

    def __init__(self, service_key: Optional[str] = None, timeout: int = 30):
        raw_key = service_key or os.getenv("LH_API_KEY", "")
        if not raw_key:
            raise ValueError("LH_API_KEY 환경변수 또는 service_key 인자 필요")
        # Encoding/Decoding 키 혼용 시 이중 인코딩 방지
        self.service_key = unquote(raw_key)
        self.timeout = timeout
        # keep-alive 세션: 매 요청마다 새 커넥션을 열면 LH e-Bid가 거부(Connection
        # refused)하는 패턴이 있어 커넥션을 재사용한다.
        self.session = requests.Session()

    # ── HTTP ──────────────────────────────────────────────────────────────

    def _get(self, endpoint: str, params: dict) -> ET.Element:
        url = f"{BASE_URL}.{endpoint}.dev"
        params = {**params, "serviceKey": self.service_key}
        parsed_holder: dict = {}

        def _validate(resp):
            parsed_holder["root"] = _parse_and_validate_lh_xml(resp.text, endpoint)

        r = get_with_retry(
            url, params, timeout=self.timeout, session=self.session,
            max_retries=MAX_RETRIES, sleep_before=REQUEST_INTERVAL, label="LH",
            validate_response=_validate,
        )
        root = parsed_holder.get("root")
        if root is None:
            root = _parse_and_validate_lh_xml(r.text, endpoint)
        return root

    def _items(self, root: ET.Element) -> list[dict]:
        items = []
        for item in root.findall(".//item"):
            d = {}
            for child in list(item):
                d[child.tag] = (child.text or "").strip()
            items.append(d)
        return items

    def _paginate(self, endpoint: str, params: dict, page_size: int = 500) -> Iterator[dict]:
        # page_size를 100→500으로 키워 요청 수를 1/5로 줄인다. LH e-Bid는 짧은
        # 시간 다수 요청 시 커넥션을 거부(throttle)하는 경향이 있어, 페이지 수를
        # 줄이는 것이 속도·안정성 모두에 유리하다.
        page = 1
        fetched = 0
        while True:
            root = self._get(endpoint, {**params, "numOfRows": page_size, "pageNo": page})
            rows = self._items(root)
            for row in rows:
                yield row
            fetched += len(rows)
            total = int(root.findtext(".//totalCount") or 0)
            if page == 1 and total > 2000:
                logger.info("[LH] %s totalCount=%d — 대량 수집 시작", endpoint, total)
            if page * page_size >= total or not rows:
                break
            page += 1
            if page % 20 == 0:
                logger.info("[LH] %s 진행 page=%d fetched=%d/%d", endpoint, page, fetched, total)

    # ── Fetch ──────────────────────────────────────────────────────────────

    def fetch_notices(self, since: date, until: date) -> Iterator[dict]:
        """입찰공고정보 수집 (tndrbidRegDt 기준)."""
        yield from self._paginate("OpenBidInfoList", {
            "tndrbidRegDtStart": since.strftime("%Y%m%d"),
            "tndrbidRegDtEnd":   until.strftime("%Y%m%d"),
        })

    def fetch_awards(self, since: date, until: date) -> Iterator[dict]:
        """개찰결과정보 수집 (openDtm 기준)."""
        yield from self._paginate("OpenTenderopenList", {
            "openDtmStart": since.strftime("%Y%m%d"),
            "openDtmEnd":   until.strftime("%Y%m%d"),
        })

    def fetch_contracts(self, since: date, until: date) -> Iterator[dict]:
        """계약현황정보 수집 (contractDt 기준)."""
        yield from self._paginate("OpenContractInfoList", {
            "contractDtStart": since.strftime("%Y%m%d"),
            "contractDtEnd":   until.strftime("%Y%m%d"),
        })

    # ── Normalize ──────────────────────────────────────────────────────────

    def _classify_work_type(self, raw: dict, title_key: str) -> str:
        """cstrtnJobGbNm(업무구분) 및 공고명/계약명으로 공사·용역·물품을 구분.

        실서비스 응답에는 cstrtnJobGbNm(공사/용역/물품/지급자재)이 존재한다.
        건설사업관리(CM)·감리자 모집 등 용역 건이 공사로 섞이지 않도록 차단한다.
        """
        job_gb = (raw.get("cstrtnJobGbNm") or "").strip()
        title = (raw.get(title_key) or "").strip()
        if is_non_construction_service(title, job_gb or None):
            return job_gb if (job_gb and "공사" not in job_gb) else "용역"
        if job_gb:
            return "공사" if "공사" in job_gb else job_gb
        return "공사"

    def normalize_notice(self, raw: dict) -> dict:
        ep = self._to_int(raw.get("presmtPrc"))
        vat = self._to_int(raw.get("addtTax"))
        bid_num = raw.get("bidNum")
        notice_rev = self._to_int(raw.get("bidDegree")) or 1
        zone_hq = raw.get("zoneHqCd") or None
        work_type = self._classify_work_type(raw, "bidnmKor")

        row = {
            "source":                  self.source,
            "notice_id":               f"lh:{bid_num}:{notice_rev}",
            "notice_no":               bid_num,
            "notice_rev":              notice_rev,
            "agency_code":             "LH",
            "title":                   raw.get("bidnmKor"),
            "work_type":               work_type,
            "construction_type":       self._construction_type(raw),
            "bid_method":              raw.get("sunjungNm"),
            "is_long_term_continuing": self._detect_long_term(raw),
            "estimated_price":         ep,
            "vat_included":            vat is not None and vat > 0,
            "bid_open_at":             self._parse_dt(raw.get("openDtm")),
            "posted_at":               self._parse_dt(raw.get("tndrbidRegDt")),
            "status":                  raw.get("bidProgrsStatus"),
            "demand_inst":             "한국토지주택공사",
            "notice_inst":             f"한국토지주택공사 {zone_hq}".strip() if zone_hq else "한국토지주택공사",
            "zone_hq":                 zone_hq,
            "license_conditions":      self._license_summary(raw),
            "vendor_restrictions":     self._vendor_restrictions(raw),
            "raw_payload":             raw,
            "source_hash":             self._hash(raw),
        }
        tier, reason = classify_notice_guarantee(row)
        row["guarantee_tier"] = tier
        row["guarantee_reason"] = reason
        return row

    def normalize_award(self, raw: dict) -> dict:
        return {
            "source":         self.source,
            "notice_no":      raw.get("bidNum"),
            "bidder_name":    raw.get("tndrVndrNm"),
            "bidder_biz_no":  raw.get("taxregno"),
            "award_price":    self._to_int(raw.get("decTndrAmt")),
            "award_rate":     self._to_float(raw.get("invtgtRate")),
            "awarded_at":     self._parse_dt(raw.get("openDtm")),
            "winner_status":  raw.get("vndrSccfBidStatusNm"),
            "expect_price":   self._to_int(raw.get("expectPrc")),
            "design_price":   self._to_int(raw.get("designPrc")),
            "base_price":     self._to_int(raw.get("fdmtlAmt")),
            "lot_num1":       raw.get("decLotNum1"),
            "lot_num2":       raw.get("decLotNum2"),
            "raw_payload":    raw,
        }

    def is_large_construction_contract(self, raw: dict) -> bool:
        """공사 + 계약금액 100억↑ 사전 필터 (감리·CM 용역 차단)."""
        bsns = self._classify_work_type(raw, "ctrctNm")
        if bsns != "공사":
            return False
        amt = self._to_int(raw.get("ctrctAmt"))
        return amt is not None and amt >= CONSTRUCTION_MIN_PRICE

    def normalize_contract(self, raw: dict) -> dict:
        bsns_div = self._classify_work_type(raw, "ctrctNm")
        is_lt = "장기계속" if detect_long_term_from_raw(raw, _LT_CONTRACT_KEYS) else None
        ord_val = self._to_int(raw.get("ctrctChgCnt") or raw.get("ctrctChgOrd")) or 0
        row = {
            "source":            self.source,
            "notice_no":         raw.get("bidNum"),
            "contract_no":       raw.get("bidNum"),
            "contract_name":     raw.get("ctrctNm"),
            "bsns_div":          bsns_div,
            "contract_price":    self._to_int(raw.get("ctrctAmt")),
            "contracted_at":     self._parse_dt(raw.get("ctrctCntrctgDt")),
            "contract_method":   raw.get("tndrCtrctMedNm"),
            "contract_status":   "변경계약" if ord_val > 0 else "신규계약",
            "contract_ord":      ord_val,
            "is_long_term":      is_lt,
            "is_joint_contract": False,
            "joint_contractors": None,
            "demand_inst":       "한국토지주택공사",
            "contract_inst":     (raw.get("revertDeptNm") or "").strip() or "한국토지주택공사",
            "contractor_name":   raw.get("ctrctVndrNm"),
            "contractor_bizno":  (raw.get("ctrctTaxregno") or "").strip() or None,
            "contractor_type":   raw.get("ctrctVndrTypeNm"),
            "start_date":        raw.get("initBgnwrkDt"),
            "end_date":          raw.get("finlCompwrkDt"),
            "raw_payload":       raw,
        }
        tier, reason = classify_contract_guarantee(row)
        row["guarantee_tier"] = tier
        row["guarantee_reason"] = reason
        return row

    def deduplicate_contracts(self, contracts: List[dict]) -> List[dict]:
        """공동수급(컨소시엄) 중복 행 병합.

        LH OpenContractInfoList는 공동수급 구성원(대표사·구성원)마다 전체 계약금액
        (ctrctAmt)이 그대로 들어간 별도 행을 내려준다. 동일 계약(contract_no +
        contracted_at)을 1건으로 병합하고 대표사를 contractor_name으로, 전체 참여사를
        joint_contractors에 기록해 계약 건수·금액 부풀림(2~4배)을 방지한다.
        """
        if not contracts:
            return []
        groups: "OrderedDict[tuple, List[dict]]" = OrderedDict()
        for c in contracts:
            key = (
                c.get("contract_no") or c.get("notice_no") or c.get("contract_name") or "",
                c.get("contracted_at") or "",
            )
            groups.setdefault(key, []).append(c)

        merged: List[dict] = []
        for grp in groups.values():
            if len(grp) == 1:
                merged.append(grp[0])
                continue
            rep = next(
                (
                    r for r in grp
                    if any(k in str(r.get("contractor_type") or "") for k in ("대표", "주계약"))
                ),
                grp[0],
            )
            rep_copy = dict(rep)
            # 대표사를 맨 앞에 두고 중복 제거한 구성원 목록 구성
            names = []
            for r in [rep] + [x for x in grp if x is not rep]:
                nm = (r.get("contractor_name") or "").strip()
                if nm and nm not in names:
                    names.append(nm)
            rep_copy["is_joint_contract"] = len(names) > 1 or len(grp) > 1
            rep_copy["joint_contractors"] = ", ".join(names) if names else None
            tier, reason = classify_contract_guarantee(rep_copy)
            rep_copy["guarantee_tier"] = tier
            rep_copy["guarantee_reason"] = reason
            merged.append(rep_copy)
        return merged

    # ── Helpers ────────────────────────────────────────────────────────────

    def _construction_type(self, raw: dict) -> Optional[str]:
        parts = []
        for i in range(1, 11):
            parts.append(raw.get(f"req{i}LicGbNm", ""))
            parts.append(raw.get(f"req{i}BsncatGrpNm", ""))
            for j in range(1, 11):
                parts.append(raw.get(f"req{i}Reqlic{j}Nm", ""))
        parts.append(raw.get("bidnmKor", ""))
        return classify_construction_type(*parts)

    def _license_summary(self, raw: dict) -> list[dict]:
        result = []
        for i in range(1, 11):
            gb  = raw.get(f"req{i}LicGbNm", "")
            bsn = raw.get(f"req{i}BsncatGrpNm", "")
            cond = raw.get(f"req{i}LicctNm", "")
            lics = [raw.get(f"req{i}Reqlic{j}Nm", "") for j in range(1, 11)]
            lics = [x for x in lics if x]
            if gb or bsn or lics:
                result.append({
                    "seq": i, "type": gb, "group": bsn,
                    "condition": cond, "licenses": lics
                })
        return result

    def _vendor_restrictions(self, raw: dict) -> list[str]:
        return [raw.get(f"vndrrstrctNm{i}", "") for i in range(1, 5)
                if raw.get(f"vndrrstrctNm{i}")]

    def _detect_long_term(self, raw: dict) -> bool:
        return detect_long_term_from_raw(raw, _LT_NOTICE_KEYS)

    def passes_filter(self, normalized: dict) -> bool:
        wt = normalized.get("work_type")
        if wt is not None and wt != "공사":
            return False
        ep = normalized.get("estimated_price")
        return ep is not None and ep >= CONSTRUCTION_MIN_PRICE

    def health_check(self) -> bool:
        try:
            today = date.today()
            root = self._get("OpenBidInfoList", {
                "numOfRows": 1, "pageNo": 1,
                "tndrbidRegDtStart": today.strftime("%Y%m%d"),
                "tndrbidRegDtEnd":   today.strftime("%Y%m%d"),
            })
            return root.findtext(".//resultCode") == "00"
        except Exception:
            return False

    def _to_int(self, v) -> Optional[int]:
        try:
            return int(float(str(v).replace(",", ""))) if v not in (None, "") else None
        except Exception:
            return None

    def _to_float(self, v) -> Optional[float]:
        try:
            return float(str(v).replace(",", "")) if v not in (None, "") else None
        except Exception:
            return None

    def _parse_dt(self, v: Optional[str]) -> Optional[str]:
        if not v:
            return None
        v = v.strip().replace(" ", "T")
        return v if len(v) >= 8 else None

    def _hash(self, raw: dict) -> str:
        return hashlib.md5(
            json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
