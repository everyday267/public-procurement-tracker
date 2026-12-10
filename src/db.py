import hashlib
import json
import logging
import sqlite3
from pathlib import Path
from typing import Iterable, List, Optional, Set

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agencies (
  agency_code  TEXT PRIMARY KEY,
  agency_name  TEXT,
  source_type  TEXT,
  phase        INT
);

CREATE TABLE IF NOT EXISTS notices (
  notice_id               TEXT PRIMARY KEY,
  source                  TEXT NOT NULL,
  notice_no               TEXT NOT NULL,
  notice_rev              INTEGER DEFAULT 0,
  agency_code             TEXT,
  title                   TEXT,
  work_type               TEXT DEFAULT '공사',
  construction_type       TEXT,
  bid_method              TEXT,
  is_long_term_continuing INTEGER DEFAULT 0,
  estimated_price         INTEGER,
  vat_included            INTEGER DEFAULT 0,
  bid_open_at             TEXT,
  posted_at               TEXT,
  status                  TEXT,
  demand_inst             TEXT,
  notice_inst             TEXT,
  notice_url              TEXT,
  guarantee_tier          TEXT,
  guarantee_reason        TEXT,
  zone_hq                 TEXT,
  license_conditions      TEXT,
  vendor_restrictions     TEXT,
  raw_payload             TEXT,
  source_hash             TEXT,
  collected_at            TEXT DEFAULT (datetime('now'))
);

-- 공사 + 추정가격 미공개 건. notices와 동일한 컬럼을 격리 보관한다 (PRD 4장).
CREATE TABLE IF NOT EXISTS notices_unpriced (
  notice_id               TEXT PRIMARY KEY,
  source                  TEXT NOT NULL,
  notice_no               TEXT NOT NULL,
  notice_rev              INTEGER DEFAULT 0,
  agency_code             TEXT,
  title                   TEXT,
  work_type               TEXT DEFAULT '공사',
  construction_type       TEXT,
  bid_method              TEXT,
  is_long_term_continuing INTEGER DEFAULT 0,
  estimated_price         INTEGER,
  vat_included            INTEGER DEFAULT 0,
  bid_open_at             TEXT,
  posted_at               TEXT,
  status                  TEXT,
  demand_inst             TEXT,
  notice_inst             TEXT,
  notice_url              TEXT,
  guarantee_tier          TEXT,
  guarantee_reason        TEXT,
  zone_hq                 TEXT,
  license_conditions      TEXT,
  vendor_restrictions     TEXT,
  raw_payload             TEXT,
  source_hash             TEXT,
  collected_at            TEXT DEFAULT (datetime('now'))
);

-- 공고 정정/변경 이력 (bidNtceOrd 등 notice_rev 기준).
CREATE TABLE IF NOT EXISTS notice_revisions (
  notice_id       TEXT NOT NULL,
  notice_no       TEXT NOT NULL,
  notice_rev      INTEGER DEFAULT 0,
  source          TEXT,
  title           TEXT,
  estimated_price INTEGER,
  source_hash     TEXT,
  detected_at     TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (notice_id, notice_rev)
);

CREATE TABLE IF NOT EXISTS awards (
  award_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  source          TEXT,
  notice_no       TEXT NOT NULL,
  bidder_name     TEXT,
  bidder_biz_no   TEXT,
  award_price     INTEGER,
  award_rate      REAL,
  awarded_at      TEXT,
  winner_status   TEXT,
  expect_price    INTEGER,
  design_price    INTEGER,
  base_price      INTEGER,
  lot_num1        TEXT,
  lot_num2        TEXT,
  dedup_key       TEXT,
  raw_payload     TEXT,
  collected_at    TEXT DEFAULT (datetime('now'))
);

-- 계약은 "체결일 기준"으로 독립 수집한다. 공고 매칭이 아니라
-- 공사 + 계약금액/총계약금액 100억↑ 조건으로 직접 집계 → 공사이행보증서 대상
-- 계약 규모 파악. notice_no는 있으면 참고용·누적 조인용으로 저장한다.
CREATE TABLE IF NOT EXISTS contracts (
  contract_id           INTEGER PRIMARY KEY AUTOINCREMENT,
  source                TEXT,
  notice_no             TEXT,
  contract_no           TEXT,
  unity_contract_no     TEXT,
  contract_name         TEXT,
  bsns_div              TEXT,
  contract_price        INTEGER,
  total_contract_price  INTEGER,
  contracted_at         TEXT,
  contract_method       TEXT,
  contract_status       TEXT,
  contract_ord          INTEGER DEFAULT 0,
  is_long_term          TEXT,
  is_joint_contract     INTEGER DEFAULT 0,
  joint_contractors     TEXT,
  demand_inst           TEXT,
  contract_inst         TEXT,
  contractor_name       TEXT,
  contractor_bizno      TEXT,
  contractor_type       TEXT,
  contract_period       TEXT,
  start_date            TEXT,
  end_date              TEXT,
  guarantee_tier        TEXT,
  guarantee_reason      TEXT,
  dedup_key             TEXT,
  raw_payload           TEXT,
  collected_at          TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS source_runs (
  run_id          TEXT PRIMARY KEY,
  source          TEXT,
  started_at      TEXT,
  ended_at        TEXT,
  status          TEXT,
  fetched_count   INTEGER DEFAULT 0,
  filtered_count  INTEGER DEFAULT 0,
  error_message   TEXT
);

"""

INDEXES_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_notices_no          ON notices(notice_no);
CREATE INDEX IF NOT EXISTS idx_notices_unpriced_no ON notices_unpriced(notice_no);
CREATE INDEX IF NOT EXISTS idx_awards_no           ON awards(notice_no);
CREATE INDEX IF NOT EXISTS idx_contracts_no        ON contracts(notice_no);
CREATE INDEX IF NOT EXISTS idx_contracts_date      ON contracts(contracted_at);
CREATE INDEX IF NOT EXISTS idx_contracts_inst      ON contracts(demand_inst);
CREATE INDEX IF NOT EXISTS idx_notices_posted      ON notices(posted_at);
"""

# 구버전 누적 DB 업그레이드용 컬럼 마이그레이션 정의
_MIGRATIONS = {
    "notices": [
        ("posted_at", "TEXT"),
        ("demand_inst", "TEXT"),
        ("notice_inst", "TEXT"),
        ("notice_url", "TEXT"),
        ("guarantee_tier", "TEXT"),
        ("guarantee_reason", "TEXT"),
    ],
    "notices_unpriced": [
        ("posted_at", "TEXT"),
        ("demand_inst", "TEXT"),
        ("notice_inst", "TEXT"),
        ("notice_url", "TEXT"),
        ("guarantee_tier", "TEXT"),
        ("guarantee_reason", "TEXT"),
    ],
    "awards": [
        ("dedup_key", "TEXT"),
    ],
    "contracts": [
        ("demand_inst", "TEXT"),
        ("contract_ord", "INTEGER DEFAULT 0"),
        ("is_joint_contract", "INTEGER DEFAULT 0"),
        ("joint_contractors", "TEXT"),
        ("guarantee_tier", "TEXT"),
        ("guarantee_reason", "TEXT"),
        ("dedup_key", "TEXT"),
    ],
}


def award_dedup_key(row: dict) -> str:
    """낙찰 레코드 멱등 적재용 결정적 키."""
    parts = [
        str(row.get("source") or ""),
        str(row.get("notice_no") or ""),
        str(row.get("bidder_biz_no") or row.get("bidder_name") or ""),
        str(row.get("awarded_at") or ""),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def contract_dedup_key(row: dict) -> str:
    """계약 레코드 멱등 적재용 결정적 키 (백필 재실행 시 중복 적재 방지)."""
    cno = str(row.get("unity_contract_no") or row.get("contract_no") or "").strip()
    ord_val = row.get("contract_ord")
    ord_str = "0" if ord_val in (None, "") else str(ord_val)
    parts = [
        str(row.get("source") or ""),
        cno,
        ord_str,
        str(row.get("contracted_at") or ""),
    ]
    if not cno:
        parts.extend([
            str(row.get("contract_name") or ""),
            str(row.get("contractor_name") or ""),
            str(row.get("contract_price") or ""),
        ])
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def get_connection(db_path: str = "procurement.db") -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def migrate_schema(conn: sqlite3.Connection) -> None:
    """구버전 SQLite DB에 누락 컬럼과 dedup UNIQUE 인덱스를 안전하게 추가한다."""
    for table, col_defs in _MIGRATIONS.items():
        existing = set(_table_columns(conn, table))
        for col_name, col_type in col_defs:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
                logger.info("[db] 마이그레이션: %s.%s (%s) 추가", table, col_name, col_type)

    # 구버전 DB 기존 행에 dedup_key 채우고 중복 행 정리 후 UNIQUE INDEX 생성
    null_awards = conn.execute(
        "SELECT award_id, source, notice_no, bidder_name, bidder_biz_no, awarded_at "
        "FROM awards WHERE dedup_key IS NULL"
    ).fetchall()
    if null_awards:
        for r in null_awards:
            dk = award_dedup_key(dict(r))
            conn.execute("UPDATE awards SET dedup_key=? WHERE award_id=?", (dk, r["award_id"]))
        conn.execute("""
            DELETE FROM awards
            WHERE award_id NOT IN (
                SELECT MAX(award_id) FROM awards GROUP BY dedup_key
            )
        """)

    null_contracts = conn.execute(
        "SELECT contract_id, source, unity_contract_no, contract_no, contract_ord, "
        "contracted_at, contract_name, contractor_name, contract_price "
        "FROM contracts WHERE dedup_key IS NULL"
    ).fetchall()
    if null_contracts:
        for r in null_contracts:
            dk = contract_dedup_key(dict(r))
            conn.execute(
                "UPDATE contracts SET dedup_key=? WHERE contract_id=?",
                (dk, r["contract_id"]),
            )
        conn.execute("""
            DELETE FROM contracts
            WHERE contract_id NOT IN (
                SELECT MAX(contract_id) FROM contracts GROUP BY dedup_key
            )
        """)

    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_awards_dedup ON awards(dedup_key)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_contracts_dedup ON contracts(dedup_key)")
    conn.commit()


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    migrate_schema(conn)
    conn.executescript(INDEXES_SCHEMA)
    conn.commit()


def _serialize(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, (dict, list)):
            out[k] = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, bool):
            out[k] = int(v)
        else:
            out[k] = v
    return out


def _upsert(conn: sqlite3.Connection, table: str, rows: list[dict]) -> int:
    if not rows:
        return 0
    valid_cols = set(_table_columns(conn, table))
    serialized = [_serialize(r) for r in rows]
    # 모든 행의 키 합집합 중 실제 테이블에 존재하는 컬럼만 선택 (이종/부가 키 안전 처리)
    seen_keys: List[str] = []
    seen_set: Set[str] = set()
    for r in serialized:
        for k in r.keys():
            if k in valid_cols and k not in seen_set:
                seen_keys.append(k)
                seen_set.add(k)
    if not seen_keys:
        return 0
    ph = ",".join(["?"] * len(seen_keys))
    sql = f"INSERT OR REPLACE INTO {table} ({','.join(seen_keys)}) VALUES ({ph})"
    conn.executemany(sql, [tuple(r.get(c) for c in seen_keys) for r in serialized])
    conn.commit()
    return len(serialized)


def upsert_notices(conn: sqlite3.Connection, rows: list[dict]) -> int:
    return _upsert(conn, "notices", rows)


def insert_unpriced_notices(conn: sqlite3.Connection, rows: list[dict]) -> int:
    return _upsert(conn, "notices_unpriced", rows)


def upsert_notice_revisions(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """공고 정정/변경 이력을 notice_revisions 테이블에 기록한다."""
    if not rows:
        return 0
    rev_rows = [
        {
            "notice_id":       r.get("notice_id"),
            "notice_no":       r.get("notice_no"),
            "notice_rev":      r.get("notice_rev") or 0,
            "source":          r.get("source"),
            "title":           r.get("title"),
            "estimated_price": r.get("estimated_price"),
            "source_hash":     r.get("source_hash"),
        }
        for r in rows
        if r.get("notice_id") and r.get("notice_no")
    ]
    return _upsert(conn, "notice_revisions", rev_rows)


def insert_awards(conn: sqlite3.Connection, rows: list[dict]) -> int:
    if not rows:
        return 0
    enriched = []
    for r in rows:
        item = dict(r)
        if not item.get("dedup_key"):
            item["dedup_key"] = award_dedup_key(item)
        enriched.append(item)
    return _upsert(conn, "awards", enriched)


def insert_contracts(conn: sqlite3.Connection, rows: list[dict]) -> int:
    if not rows:
        return 0
    enriched = []
    for r in rows:
        item = dict(r)
        if not item.get("dedup_key"):
            item["dedup_key"] = contract_dedup_key(item)
        enriched.append(item)
    return _upsert(conn, "contracts", enriched)


# ── 누적 DB 조회 헬퍼 (크로스-월 공고↔낙찰↔계약 조인) ──────────────────────

def load_known_notice_nos(conn: sqlite3.Connection, source: Optional[str] = None) -> Set[str]:
    """누적 DB(notices + notices_unpriced)에 저장된 공고번호 집합을 반환한다."""
    out: Set[str] = set()
    for tbl in ("notices", "notices_unpriced"):
        if source:
            rows = conn.execute(
                f"SELECT DISTINCT notice_no FROM {tbl} WHERE source=? AND notice_no IS NOT NULL",
                (source,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT DISTINCT notice_no FROM {tbl} WHERE notice_no IS NOT NULL"
            ).fetchall()
        out.update(r[0] for r in rows if r[0])
    return out


def _chunked(seq: List[str], size: int = 500) -> Iterable[List[str]]:
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def load_awards_for_notices(
    conn: sqlite3.Connection, source: str, notice_nos: Iterable[str]
) -> List[dict]:
    """누적 DB에서 주어진 공고번호들의 낙찰 레코드를 모두 조회한다."""
    nos = sorted({n for n in notice_nos if n})
    if not nos:
        return []
    out: List[dict] = []
    for chunk in _chunked(nos):
        ph = ",".join(["?"] * len(chunk))
        cur = conn.execute(
            f"SELECT * FROM awards WHERE source=? AND notice_no IN ({ph}) ORDER BY awarded_at DESC",
            [source] + chunk,
        )
        out.extend(dict(r) for r in cur.fetchall())
    return out


def load_contracts_for_notices(
    conn: sqlite3.Connection, source: str, notice_nos: Iterable[str]
) -> List[dict]:
    """누적 DB에서 주어진 공고번호들의 계약 레코드를 모두 조회한다."""
    nos = sorted({n for n in notice_nos if n})
    if not nos:
        return []
    out: List[dict] = []
    for chunk in _chunked(nos):
        ph = ",".join(["?"] * len(chunk))
        cur = conn.execute(
            f"SELECT * FROM contracts WHERE source=? AND notice_no IN ({ph}) "
            f"ORDER BY contract_ord DESC, contracted_at DESC",
            [source] + chunk,
        )
        out.extend(dict(r) for r in cur.fetchall())
    return out
