"""schema_monitor.py — monthly-collect 실행 후 어댑터 장애·스키마 변경·0건 이상을 감지한다.

monthly-collect 워크플로우가 남긴 procurement.db의 source_runs / notices / contracts
테이블을 검사해:
  1. 가장 최근 실행에서 status != 'success'인 소스 (어댑터 장애)
  2. 최근 수집분 raw_payload(notices·contracts)에서 핵심 필드가 전부 사라진 소스 (스키마 변경 의심)
  3. 주요 전국/대형 소스(g2b, lh 등)가 success인데 fetched_count == 0인 경우 (무음 실패 의심)
을 찾아 GitHub Issue로 등록한다.
- 모든 오류 메시지·이슈 본문은 redact_secrets()로 마스킹하여 공개 저장소 키 유출을 차단한다.
- 이슈 제목에 run_id를 넣지 않아 동일 소스 장애 시 오픈 이슈 중복 생성을 방지한다.
- DB 파일이나 source_runs 테이블이 없으면 오류 없이 정상 종료한다.
"""
import argparse
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Union

import requests

from .http_client import redact_secrets

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("schema_monitor")

KeySpec = Union[str, Sequence[str]]

# 소스별 notices.raw_payload 핵심 필드 (문자열=단일 필드, 튜플=어느 하나라도 존재하면 통과)
EXPECTED_KEYS: Dict[str, List[KeySpec]] = {
    "lh":         ["bidNum", "bidnmKor", "presmtPrc"],
    "g2b":        ["bidNtceNo", "bidNtceNm", ("presmptPrce", "asignBdgtAmt", "bdgtAmt")],
    "g2b_opnstd": ["bidNtceNo", "bidNtceNm", "presmptPrce"],
    "kr_rail":    ["bidNtceNo", "bidNtceNm", ("presmptPrce", "asignBdgtAmt", "bdgtAmt")],
    "kepco":      ["no", "name", "presumedPrice"],
    "kowepo":     ["no", "name", "presumedPrice"],
    "kospo":      ["no", "name", "presumedPrice"],
    "komipo":     ["no", "name", "presumedPrice"],
    "koen":       ["no", "name", "presumedPrice"],
    "ewp":        ["no", "name", "presumedPrice"],
    "kwater":     ["tndrPbanno", "tndrPblancNm"],
    "kogas":      ["notice_code", "title"],
}

# 소스별 contracts.raw_payload 핵심 필드
EXPECTED_CONTRACT_KEYS: Dict[str, List[KeySpec]] = {
    "lh":         ["bidNum", "ctrctNm", "ctrctAmt"],
    "g2b":        [("untyCntrctNo", "dcsnCntrctNo", "cntrctNo"), ("cnstwkNm", "cntrctNm"),
                   ("thtmCntrctAmt", "totCntrctAmt", "cntrctAmt")],
    "g2b_opnstd": ["cntrctNo", "cntrctNm", "cntrctAmt"],
    "kr_rail":    [("untyCntrctNo", "dcsnCntrctNo", "cntrctNo"), ("cnstwkNm", "cntrctNm")],
    "ex":         ["scbdPbanNo", "cntrtNm", "cntrtAmt"],
}

# 월간 수집에서 정상이라면 0건일 수 없는 주요 소스 (0건 성공 = 무음 장애 의심)
ZERO_ROW_WATCH_SOURCES = {"g2b", "g2b_opnstd", "lh"}

ISSUE_LABEL = "schema-monitor"


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def latest_runs(conn: sqlite3.Connection) -> List[dict]:
    if not _table_exists(conn, "source_runs"):
        return []
    cur = conn.execute("""
        SELECT source, run_id, status, error_message, fetched_count, filtered_count, started_at
        FROM source_runs sr
        WHERE started_at = (
            SELECT MAX(started_at) FROM source_runs WHERE source = sr.source
        )
    """)
    return [dict(row) for row in cur.fetchall()]


def sample_raw_payloads(
    conn: sqlite3.Connection, source: str, table: str = "notices", limit: int = 20
) -> List[dict]:
    if not _table_exists(conn, table):
        return []
    cur = conn.execute(
        f"SELECT raw_payload FROM {table} WHERE source=? ORDER BY collected_at DESC LIMIT ?",
        (source, limit),
    )
    out = []
    for (raw,) in cur.fetchall():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                out.append(parsed)
        except (TypeError, json.JSONDecodeError):
            continue
    return out


def _spec_present_in_any(spec: KeySpec, samples: List[dict]) -> bool:
    if isinstance(spec, str):
        return any(spec in s for s in samples)
    return any(any(k in s for k in spec) for s in samples)


def _spec_label(spec: KeySpec) -> str:
    return spec if isinstance(spec, str) else "/".join(spec)


def _check_table_drift(
    conn: sqlite3.Connection, source: str, table: str, expected: Optional[List[KeySpec]]
) -> Optional[str]:
    if not expected:
        return None
    samples = sample_raw_payloads(conn, source, table=table)
    if not samples:
        return None
    missing_everywhere = [
        _spec_label(spec) for spec in expected if not _spec_present_in_any(spec, samples)
    ]
    if missing_everywhere:
        return f"[{table}] 최근 수집 {len(samples)}건 전체에서 필드 누락: {', '.join(missing_everywhere)}"
    return None


def check_schema_drift(conn: sqlite3.Connection, source: str) -> Optional[str]:
    messages = []
    n_drift = _check_table_drift(conn, source, "notices", EXPECTED_KEYS.get(source))
    if n_drift:
        messages.append(n_drift)
    c_drift = _check_table_drift(conn, source, "contracts", EXPECTED_CONTRACT_KEYS.get(source))
    if c_drift:
        messages.append(c_drift)
    return "\n".join(messages) if messages else None


def find_problems(db_path: str) -> List[dict]:
    if not db_path or not Path(db_path).is_file():
        logger.info("DB 파일 없음(%s) — 스키마 모니터링 생략", db_path)
        return []

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    problems = []
    try:
        if not _table_exists(conn, "source_runs"):
            logger.info("source_runs 테이블 없음(%s) — 스키마 모니터링 생략", db_path)
            return []

        for run in latest_runs(conn):
            source = run["source"]
            if run["status"] != "success":
                safe_error = redact_secrets(run.get("error_message"))
                # run_id를 제목에서 제외하여 동일 소스 장애 시 이슈 중복 생성 방지
                problems.append({
                    "source": source,
                    "title": f"[schema-monitor] {source} 어댑터 실행 실패",
                    "body": (
                        f"run_id={run['run_id']}\n"
                        f"status={run['status']}\n"
                        f"error={safe_error}\n"
                        f"started_at={run['started_at']}"
                    ),
                })
                continue

            drift = check_schema_drift(conn, source)
            if drift:
                problems.append({
                    "source": source,
                    "title": f"[schema-monitor] {source} 응답 스키마 변경 의심",
                    "body": redact_secrets(drift),
                })
                continue

            if source in ZERO_ROW_WATCH_SOURCES and (run.get("fetched_count") or 0) == 0:
                problems.append({
                    "source": source,
                    "title": f"[schema-monitor] {source} 수집 0건 이상 감지",
                    "body": (
                        f"run_id={run['run_id']}\n"
                        f"status=success 이지만 fetched_count=0 입니다.\n"
                        f"API 정책 변경(조회기간 제한·인증 만료) 또는 무음 오류 여부를 확인하세요.\n"
                        f"started_at={run['started_at']}"
                    ),
                })
    finally:
        conn.close()
    return problems


def _open_issue_titles(token: str, repo: str) -> List[str]:
    resp = requests.get(
        f"https://api.github.com/repos/{repo}/issues",
        headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"},
        params={"state": "open", "labels": ISSUE_LABEL, "per_page": 100},
        timeout=15,
    )
    resp.raise_for_status()
    return [i["title"] for i in resp.json()]


def create_github_issue(title: str, body: str, token: str, repo: str) -> None:
    safe_title = redact_secrets(title)
    safe_body = redact_secrets(body)
    if safe_title in _open_issue_titles(token, repo):
        logger.info("이미 열려있는 이슈 존재, 건너뜀: %s", safe_title)
        return
    resp = requests.post(
        f"https://api.github.com/repos/{repo}/issues",
        headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"},
        json={"title": safe_title, "body": safe_body, "labels": [ISSUE_LABEL]},
        timeout=15,
    )
    resp.raise_for_status()
    logger.info("이슈 생성: %s", safe_title)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="procurement.db")
    args = ap.parse_args()

    problems = find_problems(args.db)
    if not problems:
        logger.info("이상 없음")
        return 0

    token = os.getenv("GITHUB_TOKEN")
    repo = os.getenv("GITHUB_REPOSITORY")
    for p in problems:
        logger.warning("%s", redact_secrets(p["title"]))
        if token and repo:
            create_github_issue(p["title"], p["body"], token, repo)
        else:
            logger.info("GITHUB_TOKEN/GITHUB_REPOSITORY 없음 — 이슈 생성 생략 (로컬 실행)")

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
