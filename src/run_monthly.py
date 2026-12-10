"""run_monthly.py — 월간 수집 (G2B 공사전용·LH·KR Rail·KEPCO·발전5사·도공·수공·가스) + 누적 조인 + 통합 리포트

사용법:
    python -m src.run_monthly --month auto
    python -m src.run_monthly --month 2026-05
    python -m src.run_monthly --month 2026-05 --db procurement.db
    python -m src.run_monthly --month 2026-05 --sources lh,kr_rail
    python -m src.run_monthly --since 2026-06-01 --until 2026-06-07 --sources g2b
"""
import argparse
import logging
import os
import uuid
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from dateutil.relativedelta import relativedelta
import pandas as pd

from src.adapters.base import CONSTRUCTION_MIN_PRICE
from src.adapters.ex import EXAdapter
from src.adapters.g2b_cnstwk import G2BCnstwkAdapter
from src.adapters.g2b_opnstd import G2BOpnStdAdapter
from src.adapters.kepco import KEPCOAdapter
from src.adapters.kepco_family import GENCO_ADAPTERS
from src.adapters.kogas import KOGASAdapter
from src.adapters.kr_rail import KRRailAdapter
from src.adapters.kwater import KWaterAdapter
from src.adapters.lh import LHAdapter
from src.db import (
    ensure_schema,
    get_connection,
    insert_awards,
    insert_contracts,
    insert_unpriced_notices,
    load_awards_for_notices,
    load_contracts_for_notices,
    load_known_notice_nos,
    upsert_notice_revisions,
    upsert_notices,
)
from src.guarantee_classifier import (
    classify_contract_guarantee,
    classify_notice_guarantee,
    effective_contract_price,
    is_cancelled_notice,
)
from src.http_client import redact_secrets
from src.reporter import CONTRACT_REPORT_COLS, generate_reports

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("run_monthly")

KST = timezone(timedelta(hours=9))

# 어댑터별 API 키 환경변수는 각 어댑터가 생성 시점에 직접 읽는다.
SOURCES: Dict[str, Callable] = {
    "lh":         lambda: LHAdapter(),         # LH_API_KEY
    "g2b":        lambda: G2BCnstwkAdapter(),  # G2B_API_KEY (공사 전용 3종 — 기본)
    "g2b_opnstd": lambda: G2BOpnStdAdapter(),  # G2B_API_KEY (개방표준 — opt-in 폴백)
    "kr_rail":    lambda: KRRailAdapter(),     # G2B_API_KEY 공유
    "kepco":      lambda: KEPCOAdapter(),      # KEPCO_API_KEY
    "kwater":     lambda: KWaterAdapter(),     # 키 불필요 (비로그인 XHR)
    "ex":         lambda: EXAdapter(),         # EX_API_KEY (data.ex.co.kr, 계약 중심)
    "kogas":      lambda: KOGASAdapter(),      # 키 불필요 (비로그인 스크래핑)
}
# Wave B 발전 5사: 한전 빅데이터 API 재사용 (KEPCO_API_KEY 공유)
SOURCES.update({name: (lambda cls=cls: cls()) for name, cls in GENCO_ADAPTERS.items()})

# 자체 시스템으로 기관 범위가 이미 한정된 소스 (fetch→process를 소스별 독립 실행)
SELF_SCOPED = ["lh", "kepco", "kwater", "ex", "kogas"] + list(GENCO_ADAPTERS)

# --sources 미지정 시 기본 실행 목록 (레거시 폴백 g2b_opnstd 제외)
DEFAULT_SOURCES = SELF_SCOPED + ["g2b", "kr_rail"]

NOTICE_COLS = [
    "guarantee_tier", "guarantee_reason",
    "notice_no", "notice_rev", "title", "construction_type", "bid_method",
    "is_long_term_continuing", "estimated_price", "posted_at", "bid_open_at", "status",
    "demand_inst", "notice_inst", "notice_url",
    "zone_hq", "license_conditions", "vendor_restrictions",
]
AWARD_COLS = ["notice_no", "bidder_name", "bidder_biz_no", "award_price", "award_rate", "expect_price"]
CONTRACT_COLS = ["notice_no", "contract_name", "contract_price", "contracted_at",
                 "contractor_name", "start_date", "end_date"]

# 소스별 체결일 기준 100억↑ 공사계약 CSV 출력 컬럼
CONTRACT_OUT_COLS = CONTRACT_REPORT_COLS


def _is_target_contract(c: dict) -> bool:
    """체결일 기준 대상 계약: 공사 + (계약금액 또는 총계약금액) 100억↑.

    장기계속공사 차수 계약은 contract_price(차수 금액)가 100억 미만이어도
    total_contract_price(총계약금액)가 100억↑이면 대상 — 총액 기준 판단.
    """
    eff = effective_contract_price(c)
    if eff is None or eff < CONSTRUCTION_MIN_PRICE:
        return False
    bd = c.get("bsns_div")
    return bd is None or "공사" in str(bd)


# ── 기간 계산 ──────────────────────────────────────────────────────────────

def previous_month_kst(now: Optional[datetime] = None) -> str:
    """KST(UTC+9) 기준 직전 달력 월을 'YYYY-MM'으로 반환한다.

    GNU `date -d '1 month ago'`는 31일 실행 시 다음 달로 롤오버되는 버그가 있어
    (예: 10월 31일 → 10월 1일) 달의 1일에서 하루를 빼는 방식으로 안전하게 계산한다.
    """
    ref = now.astimezone(KST) if now else datetime.now(KST)
    first_of_this_month = date(ref.year, ref.month, 1)
    prev_last_day = first_of_this_month - timedelta(days=1)
    return f"{prev_last_day.year:04d}-{prev_last_day.month:02d}"


def month_bounds(ym: str) -> tuple[date, date]:
    y, m = map(int, ym.split("-"))
    start = date(y, m, 1)
    end = (start + relativedelta(months=1)) - timedelta(days=1)
    return start, end


# ── 어댑터 형태 흡수 ──────────────────────────────────────────────────────

def _normalize_notices(adapter, raw: list) -> list:
    if hasattr(adapter, "normalize_notice"):
        rows = [adapter.normalize_notice(r) for r in raw]
    else:
        # G2B계열 normalize()는 낙찰/계약 임시필드(_award_*, _contract_*)를
        # 같은 dict에 함께 담아 반환한다. notices 테이블에는 불필요하므로 제거.
        rows = [{k: v for k, v in adapter.normalize(r).items() if not k.startswith("_")} for r in raw]
    for row in rows:
        if not row.get("guarantee_tier"):
            tier, reason = classify_notice_guarantee(row)
            row["guarantee_tier"] = tier
            row["guarantee_reason"] = reason
    return rows


def _normalize_awards(adapter, raw: list) -> list:
    if hasattr(adapter, "normalize_award"):
        return [adapter.normalize_award(r) for r in raw]
    awards = []
    for r in raw:
        n = adapter.normalize(r)
        awards.append({
            "source":        n.get("source"),
            "notice_no":     n.get("notice_no"),
            "bidder_name":   n.get("_award_corp"),
            "bidder_biz_no": n.get("_award_corp_bizrno"),
            "award_price":   n.get("_award_amt"),
            "award_rate":    n.get("_award_rate"),
            "winner_status": "낙찰" if n.get("_award_corp") else None,
            "raw_payload":   r,
        })
    return awards


def _normalize_contracts(adapter, raw: list) -> list:
    if hasattr(adapter, "normalize_contract"):
        rows = [adapter.normalize_contract(r) for r in raw]
    else:
        rows = []
        for r in raw:
            n = adapter.normalize(r)
            rows.append({
                "source":         n.get("source"),
                "notice_no":      n.get("notice_no"),
                "contract_name":  n.get("title"),
                "contract_price": n.get("_contract_amt"),
                "contracted_at":  n.get("_contract_date"),
                "raw_payload":    r,
            })
    for row in rows:
        if not row.get("guarantee_tier"):
            tier, reason = classify_contract_guarantee(row)
            row["guarantee_tier"] = tier
            row["guarantee_reason"] = reason
    return rows


def _deduplicate_notice_revisions(notices: List[dict]) -> List[dict]:
    """동일 notice_no의 여러 차수(원공고·정정공고·취소공고) 중 최신 차수만 유지한다."""
    grouped: "OrderedDict[str, dict]" = OrderedDict()
    no_key_rows: List[dict] = []
    for n in notices:
        nno = n.get("notice_no")
        if not nno:
            no_key_rows.append(n)
            continue
        prev = grouped.get(nno)
        if prev is None:
            grouped[nno] = n
            continue
        prev_rev = int(prev.get("notice_rev") or 0)
        curr_rev = int(n.get("notice_rev") or 0)
        if curr_rev >= prev_rev:
            grouped[nno] = n
    return list(grouped.values()) + no_key_rows


def _fetch_all(adapter, start: date, until: date) -> Tuple[list, list, list]:
    """어댑터에서 공고·낙찰·계약 원본을 각각 materialize."""
    return (
        list(adapter.fetch_notices(start, until)),
        list(adapter.fetch_awards(start, until)),
        list(adapter.fetch_contracts(start, until)),
    )


def _log_schema(kind: str, rows: list) -> None:
    """원본 레코드의 실제 필드명을 1회 로그로 남긴다(스키마 파악·모델 설계용)."""
    if rows:
        logger.info("[schema] %s 레코드 %d건, 필드=%s",
                    kind, len(rows), sorted(rows[0].keys()))


# ── 조인 ──────────────────────────────────────────────────────────────────

def _select(df: pd.DataFrame, cols: List[str]) -> pd.DataFrame:
    for c in cols:
        if c not in df.columns:
            df[c] = None
    return df[cols]


def join_all(source: str, notices: list[dict], awards: list[dict], contracts: list[dict]) -> pd.DataFrame:
    ndf = pd.DataFrame(notices)
    ndf = _select(ndf, NOTICE_COLS).drop_duplicates("notice_no") if not ndf.empty else pd.DataFrame(columns=NOTICE_COLS)

    adf = pd.DataFrame(awards)
    if not adf.empty:
        if "winner_status" in adf.columns:
            winners = adf[adf["winner_status"].astype(str).str.contains("낙찰", na=False)]
            adf = winners if not winners.empty else adf
        adf = _select(adf, AWARD_COLS).rename(columns={
            "bidder_name": "winner_name", "bidder_biz_no": "winner_biz_no",
        }).drop_duplicates("notice_no")
    else:
        adf = pd.DataFrame(columns=["notice_no", "winner_name", "winner_biz_no", "award_price", "award_rate", "expect_price"])

    cdf = pd.DataFrame(contracts)
    cdf = _select(cdf, CONTRACT_COLS).drop_duplicates("notice_no") if not cdf.empty else pd.DataFrame(columns=CONTRACT_COLS)

    merged = ndf.merge(adf, on="notice_no", how="left").merge(cdf, on="notice_no", how="left")
    merged.insert(0, "source", source)
    return merged


# ── 메인 ──────────────────────────────────────────────────────────────────

def _process_source(
    conn,
    source: str,
    adapter,
    raw_notices: list,
    raw_awards: list,
    raw_contracts: list,
    label: str,
    output_dir: str,
    all_joined: list,
    all_contracts: Optional[list] = None,
    all_unpriced: Optional[list] = None,
    run_summary: Optional[list] = None,
) -> bool:
    """이미 fetch된 원본을 정규화·필터링·적재하고 조인 CSV를 만든다. 성공 여부 반환."""
    run_id = str(uuid.uuid4())[:8]
    started_at = datetime.now().isoformat()
    try:
        notices = _normalize_notices(adapter, raw_notices)
        notices_const = [n for n in notices if n.get("work_type") == "공사"]

        # 정정/취소 공고 이력은 모두 notice_revisions에 기록하고, 공고번호별 최신 차수만 활성 판정
        revisions_to_store = [
            n for n in notices_const
            if adapter.passes_filter(n) or n.get("estimated_price") is None
        ]
        upsert_notice_revisions(conn, revisions_to_store)

        notices_latest = _deduplicate_notice_revisions(notices_const)
        notices_ok_all = [n for n in notices_latest if adapter.passes_filter(n)]
        notices_active = [
            n for n in notices_ok_all
            if not is_cancelled_notice(n.get("status"), n.get("title"))
        ]
        cancelled_count = len(notices_ok_all) - len(notices_active)
        notices_unpriced = [
            n for n in notices_latest
            if n.get("estimated_price") is None
            and not is_cancelled_notice(n.get("status"), n.get("title"))
        ]
        logger.info(
            "  [%s] 공고 전체=%d 공사=%d 100억이상(유효)=%d 취소제외=%d 미공개=%d",
            source, len(notices), len(notices_const),
            len(notices_active), cancelled_count, len(notices_unpriced),
        )
        upsert_notices(conn, notices_ok_all)
        insert_unpriced_notices(conn, notices_unpriced)
        if all_unpriced is not None:
            all_unpriced.extend(notices_unpriced)

        # 누적 DB에 기존 등록된 공고번호 + 당월 대상 공고번호 + 낙찰가 100억↑ 건 모두 보존
        # (대형공사는 공고→개찰까지 1~4개월 시차가 있어 당월 공고번호로만 자르면 낙찰이 유실됨)
        known_nos = load_known_notice_nos(conn, source)
        target_nos = known_nos | {n.get("notice_no") for n in notices_active if n.get("notice_no")}

        awards_norm = _normalize_awards(adapter, raw_awards)
        awards = [
            a for a in awards_norm
            if (a.get("notice_no") in target_nos)
            or ((a.get("award_price") or 0) >= CONSTRUCTION_MIN_PRICE)
            or ((a.get("expect_price") or 0) >= CONSTRUCTION_MIN_PRICE)
        ]
        insert_awards(conn, awards)
        logger.info("  [%s] 개찰/낙찰 %d건 적재 (수집 %d건 중 대상·100억↑)",
                    source, len(awards), len(raw_awards))

        # 계약: 체결일 기준 독립 수집 + 100억↑ 공사 필터 + 공동수급 중복 병합(LH 등)
        if hasattr(adapter, "is_large_construction_contract"):
            raw_c_target = [r for r in raw_contracts if adapter.is_large_construction_contract(r)]
        else:
            raw_c_target = raw_contracts
        contracts = [
            c for c in _normalize_contracts(adapter, raw_c_target)
            if _is_target_contract(c)
        ]
        if hasattr(adapter, "deduplicate_contracts"):
            before_dedup = len(contracts)
            contracts = adapter.deduplicate_contracts(contracts)
            if len(contracts) != before_dedup:
                logger.info("  [%s] 공동수급 중복 병합: %d건 → %d건",
                            source, before_dedup, len(contracts))
        insert_contracts(conn, contracts)
        logger.info("  [%s] 100억↑ 공사계약 %d건 적재 (수집 %d건 중)",
                    source, len(contracts), len(raw_contracts))

        if all_contracts is not None:
            all_contracts.extend(contracts)

        # 소스별 계약 CSV
        if contracts:
            cdf = pd.DataFrame([
                {**c, "effective_price": effective_contract_price(c)} for c in contracts
            ])
            cols = [c for c in CONTRACT_OUT_COLS if c in cdf.columns]
            cpath = Path(output_dir) / f"{source}_contracts_{label}.csv"
            cdf[cols].sort_values("effective_price", ascending=False).to_csv(
                cpath, index=False, encoding="utf-8-sig")
            logger.info("  [%s] 계약 CSV 저장: %s", source, cpath)

        # 누적 DB 기반 크로스-월 공고↔낙찰↔계약 조인
        active_nos = [n["notice_no"] for n in notices_active if n.get("notice_no")]
        db_awards = load_awards_for_notices(conn, source, active_nos)
        db_contracts = load_contracts_for_notices(conn, source, active_nos)
        joined = join_all(source, notices_active, db_awards or awards, db_contracts or contracts)
        csv_path = Path(output_dir) / f"{source}_joined_{label}.csv"
        joined.to_csv(csv_path, index=False, encoding="utf-8-sig")
        logger.info("  [%s] 공고기준 조인 CSV 저장: %s (%d행)", source, csv_path, len(joined))
        all_joined.append(joined)

        ended_at = datetime.now().isoformat()
        conn.execute("""
            INSERT OR REPLACE INTO source_runs
              (run_id, source, started_at, ended_at, status, fetched_count, filtered_count, error_message)
            VALUES (?,?,?,?,?,?,?,?)
        """, (run_id, source, started_at, ended_at, "success",
              len(raw_notices) + len(raw_awards) + len(raw_contracts),
              len(notices_active) + len(contracts), None))
        conn.commit()
        if run_summary is not None:
            run_summary.append({
                "source": source,
                "status": "success",
                "notices_100b": len(notices_active),
                "contracts_100b": len(contracts),
                "unpriced": len(notices_unpriced),
                "note": f"취소 {cancelled_count}건 제외" if cancelled_count else "",
            })
        return True
    except Exception as e:
        safe_err = redact_secrets(e)
        logger.exception("[%s] 처리 실패: %s", source, safe_err)
        ended_at = datetime.now().isoformat()
        conn.execute("""
            INSERT OR REPLACE INTO source_runs
              (run_id, source, started_at, ended_at, status, fetched_count, filtered_count, error_message)
            VALUES (?,?,?,?,?,?,?,?)
        """, (run_id, source, started_at, ended_at, "error", 0, 0, safe_err))
        conn.commit()
        if run_summary is not None:
            run_summary.append({
                "source": source,
                "status": "error",
                "notices_100b": 0,
                "contracts_100b": 0,
                "unpriced": 0,
                "note": safe_err[:120],
            })
        return False


def _record_fetch_error(conn, source: str, started_at: str, err,
                        run_summary: Optional[list] = None) -> None:
    safe_err = redact_secrets(err)
    conn.execute("""
        INSERT OR REPLACE INTO source_runs
          (run_id, source, started_at, ended_at, status, fetched_count, filtered_count, error_message)
        VALUES (?,?,?,?,?,?,?,?)
    """, (str(uuid.uuid4())[:8], source, started_at, datetime.now().isoformat(),
          "error", 0, 0, safe_err))
    conn.commit()
    if run_summary is not None:
        run_summary.append({
            "source": source,
            "status": "error",
            "notices_100b": 0,
            "contracts_100b": 0,
            "unpriced": 0,
            "note": safe_err[:120],
        })


def _run_g2b_shared(
    conn,
    primary_source: str,
    family: List[str],
    start: date,
    end: date,
    label: str,
    output_dir: str,
    all_joined: list,
    all_contracts: list,
    all_unpriced: list,
    run_summary: list,
    collect_awards: bool,
    collect_contracts: bool,
) -> bool:
    """나라장터 계열(g2b/kr_rail 또는 레거시 g2b_opnstd/kr_rail)을 1회 fetch로 공유 실행.

    g2b(또는 g2b_opnstd)와 kr_rail이 동시에 활성화된 경우, kr_rail 분량을 g2b에서
    제외하여 전체 통합 CSV/DB 합계에서 국가철도공단 건이 이중 집계되지 않도록 한다.
    """
    any_ok = False
    logger.info("=== [G2B 공용:%s] 수집 시작 | %s ~ %s | 대상 소스=%s ===",
                primary_source, start, end, ",".join(family))
    started_at = datetime.now().isoformat()
    try:
        g2b = SOURCES[primary_source]()
    except ValueError as e:
        logger.warning("[%s] 어댑터 생성 실패 — skip: %s", primary_source, e)
        for src in family:
            run_summary.append({
                "source": src, "status": "skipped",
                "notices_100b": 0, "contracts_100b": 0, "unpriced": 0,
                "note": str(e),
            })
        return False

    try:
        raw_n = list(g2b.fetch_notices(start, end))
        g2b_norm = _normalize_notices(g2b, raw_n)
        current_target_nos = {
            n.get("notice_no") for n in g2b_norm
            if n.get("work_type") == "공사" and g2b.passes_filter(n) and n.get("notice_no")
        }
        known_nos = set()
        for src in family:
            known_nos |= load_known_notice_nos(conn, src)
        target_nos = current_target_nos | known_nos
        logger.info("[G2B 공용:%s] 공고=%d, 당월100억↑=%d, 누적알려진공고=%d",
                    primary_source, len(raw_n), len(current_target_nos), len(known_nos))

        raw_a, raw_c = [], []
        if collect_awards:
            try:
                raw_a = list(g2b.fetch_awards_scoped(target_nos, start, end))
            except Exception as ae:
                logger.warning("[G2B 공용:%s] 낙찰 수집 실패 — 공고는 유지, 낙찰만 스킵: %s",
                               primary_source, redact_secrets(ae))
        if collect_contracts:
            try:
                raw_c = list(g2b.fetch_contracts_scoped(target_nos, start, end))
            except Exception as ce:
                logger.warning("[G2B 공용:%s] 계약 수집 실패 — 공고는 유지, 계약만 스킵: %s",
                               primary_source, redact_secrets(ce))
        else:
            logger.info("[G2B 공용:%s] 계약 수집 생략 설정됨", primary_source)

        logger.info("[G2B 공용:%s] 수집 완료: 공고=%d 낙찰=%d 계약=%d",
                    primary_source, len(raw_n), len(raw_a), len(raw_c))
        _log_schema(f"{primary_source} 공고", raw_n)
        _log_schema(f"{primary_source} 낙찰", raw_a)
        _log_schema(f"{primary_source} 계약", raw_c)
    except Exception as e:
        safe_err = redact_secrets(e)
        logger.exception("[G2B 공용:%s] 수집 실패 — %s 스킵: %s",
                         primary_source, ",".join(family), safe_err)
        for src in family:
            _record_fetch_error(conn, src, started_at, e, run_summary)
        return False

    has_kr = "kr_rail" in family
    kr = SOURCES["kr_rail"]() if has_kr else None

    for src in family:
        if src == "kr_rail":
            fn = [r for r in raw_n if kr._is_kr_rail(r)]
            fa = [r for r in raw_a if kr._is_kr_rail(r)]
            fc = [r for r in raw_c if kr._is_kr_rail(r)]
            logger.info("=== [kr_rail] 국가철도공단 필터 | 공고=%d 낙찰=%d 계약=%d ===",
                        len(fn), len(fa), len(fc))
            if _process_source(
                conn, "kr_rail", kr, fn, fa, fc, label, output_dir,
                all_joined, all_contracts, all_unpriced, run_summary,
            ):
                any_ok = True
        else:
            # kr_rail이 함께 실행되는 경우 국가철도공단 건을 제외하여 이중 집계를 차단
            if has_kr and kr is not None:
                gn = [r for r in raw_n if not kr._is_kr_rail(r)]
                ga = [r for r in raw_a if not kr._is_kr_rail(r)]
                gc = [r for r in raw_c if not kr._is_kr_rail(r)]
            else:
                gn, ga, gc = raw_n, raw_a, raw_c
            logger.info("=== [%s] 전국 처리 (kr_rail 제외=%s) ===", src, has_kr)
            if _process_source(
                conn, src, g2b, gn, ga, gc, label, output_dir,
                all_joined, all_contracts, all_unpriced, run_summary,
            ):
                any_ok = True
    return any_ok


def run(month: Optional[str] = None, db_path: str = "procurement.db", output_dir: str = "output",
        sources: Optional[List[str]] = None,
        since: Optional[str] = None, until: Optional[str] = None) -> str:
    active = sources or list(DEFAULT_SOURCES)
    unknown = [s for s in active if s not in SOURCES]
    if unknown:
        raise ValueError(f"알 수 없는 source: {unknown} (사용가능: {list(SOURCES.keys())})")

    # 기간: --since/--until 우선, 없으면 --month (auto면 KST 기준 직전 달력 월)
    if since and until:
        start = datetime.strptime(since, "%Y-%m-%d").date()
        end = datetime.strptime(until, "%Y-%m-%d").date()
        if start > end:
            raise ValueError(f"since({since}) > until({until})")
        label = f"{start:%Y%m%d}_{end:%Y%m%d}"
    elif month:
        resolved_month = previous_month_kst() if month.lower() == "auto" else month
        start, end = month_bounds(resolved_month)
        label = resolved_month.replace("-", "")
    else:
        raise ValueError("--month 또는 --since/--until 중 하나는 필요합니다.")
    logger.info("수집 기간: %s ~ %s (label=%s)", start, end, label)

    Path(output_dir).mkdir(parents=True, exist_ok=True)
    conn = get_connection(db_path)
    ensure_schema(conn)

    all_joined: List[pd.DataFrame] = []
    all_contracts: List[dict] = []
    all_unpriced: List[dict] = []
    run_summary: List[dict] = []
    any_success = False

    # ── 자체 OpenAPI/스크래핑 소스 (기관 범위가 이미 한정됨) ────────────────
    for source in [s for s in SELF_SCOPED if s in active]:
        logger.info("=== [%s] 수집 시작 | %s ~ %s ===", source, start, end)
        started_at = datetime.now().isoformat()
        try:
            adapter = SOURCES[source]()
        except ValueError as e:
            # API 키 미설정 소스는 경고 후 skip (부분 운영 허용, 실행계획 §2.3)
            logger.warning("[%s] 어댑터 생성 실패 — skip: %s", source, e)
            run_summary.append({
                "source": source, "status": "skipped",
                "notices_100b": 0, "contracts_100b": 0, "unpriced": 0,
                "note": str(e),
            })
            continue
        try:
            rn, ra, rc = _fetch_all(adapter, start, end)
            _log_schema(f"{source} 공고", rn)
            _log_schema(f"{source} 개찰", ra)
            _log_schema(f"{source} 계약", rc)
            if _process_source(
                conn, source, adapter, rn, ra, rc, label, output_dir,
                all_joined, all_contracts, all_unpriced, run_summary,
            ):
                any_success = True
        except Exception as e:
            logger.exception("[%s] 수집 실패: %s", source, redact_secrets(e))
            _record_fetch_error(conn, source, started_at, e, run_summary)

    # ── G2B 공사 전용 계열 (g2b + kr_rail 공용 1회 수집) ────────────────────
    # 공사 전용 API는 물품/용역이 제외돼 훨씬 가볍므로 공고·낙찰·계약 모두 기본 수집.
    g2b_cnstwk_family = [s for s in active if s in ("g2b", "kr_rail")]
    # 단, 사용자가 명시적으로 g2b_opnstd + kr_rail만 요청했다면 opnstd 쪽에서 공유
    if g2b_cnstwk_family == ["kr_rail"] and "g2b_opnstd" in active:
        g2b_cnstwk_family = []

    if g2b_cnstwk_family:
        collect_awards = os.getenv("G2B_SKIP_AWARDS") != "1"
        collect_contracts = os.getenv("G2B_SKIP_CONTRACTS") != "1"
        if _run_g2b_shared(
            conn, "g2b", g2b_cnstwk_family, start, end, label, output_dir,
            all_joined, all_contracts, all_unpriced, run_summary,
            collect_awards=collect_awards, collect_contracts=collect_contracts,
        ):
            any_success = True

    # ── 레거시 G2B 개방표준 폴백 (--sources g2b_opnstd 명시 지정 시) ─────────
    if "g2b_opnstd" in active:
        opnstd_family = ["g2b_opnstd"]
        if "kr_rail" in active and "kr_rail" not in g2b_cnstwk_family:
            opnstd_family.append("kr_rail")
        collect_contracts_legacy = os.getenv("G2B_COLLECT_CONTRACTS") == "1"
        if _run_g2b_shared(
            conn, "g2b_opnstd", opnstd_family, start, end, label, output_dir,
            all_joined, all_contracts, all_unpriced, run_summary,
            collect_awards=False, collect_contracts=collect_contracts_legacy,
        ):
            any_success = True

    # ── 통합 산출물 생성 (all_contracts / all_notices_pipeline / xlsx / md) ──
    report_paths = generate_reports(
        contracts=all_contracts,
        joined_frames=all_joined,
        unpriced=all_unpriced,
        run_summary=run_summary,
        output_dir=output_dir,
        label=label,
        period_str=f"{start} ~ {end}",
    )

    conn.close()
    if not any_success:
        raise RuntimeError("모든 소스 수집 실패 — 위 로그의 개별 에러 확인 필요")
    logger.info("=== 완료 ===")
    return report_paths["all_joined_csv"]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--month",
        default="auto",
        help="YYYY-MM (예: 2026-05) 또는 'auto'(KST 기준 직전 달력 월). --since/--until 없을 때 사용",
    )
    ap.add_argument("--since", default=None, help="YYYY-MM-DD 임의 시작일 (짧은 스모크 테스트용)")
    ap.add_argument("--until", default=None, help="YYYY-MM-DD 임의 종료일")
    ap.add_argument("--db", default="procurement.db")
    ap.add_argument("--output", default="output")
    ap.add_argument("--sources", default=None, help="쉼표구분 source 목록 (예: lh,g2b,kr_rail). 미지정시 기본 전체")
    args = ap.parse_args()
    source_list = [s.strip() for s in args.sources.split(",") if s.strip()] if args.sources else None
    run(args.month, args.db, args.output, source_list, since=args.since, until=args.until)
