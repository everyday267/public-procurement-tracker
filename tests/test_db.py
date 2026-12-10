import os
import sqlite3
import tempfile

from src.db import (
    ensure_schema,
    get_connection,
    insert_awards,
    insert_contracts,
    load_awards_for_notices,
    load_contracts_for_notices,
    load_known_notice_nos,
    upsert_notice_revisions,
    upsert_notices,
)


def test_schema_creation():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    try:
        conn = get_connection(db_path)
        ensure_schema(conn)
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cursor.fetchall()}
        expected = {
            "agencies", "notices", "notices_unpriced", "awards",
            "contracts", "notice_revisions", "source_runs",
        }
        assert expected <= tables
        conn.close()
    finally:
        os.unlink(db_path)


def test_idempotent_awards_and_contracts_upsert(tmp_path):
    """동일 낙찰/계약 레코드를 두 번 적재(분기 백필 등)해도 중복 행이 생기지 않아야 함."""
    conn = get_connection(str(tmp_path / "t.db"))
    ensure_schema(conn)

    award = {
        "source": "g2b", "notice_no": "N100",
        "bidder_name": "현대건설", "bidder_biz_no": "101-81-16293",
        "award_price": 35_000_000_000, "awarded_at": "2026-07-01",
    }
    contract = {
        "source": "g2b", "notice_no": "N100", "contract_no": "C100",
        "contract_name": "고속도로 건설공사", "contract_price": 35_000_000_000,
        "contracted_at": "2026-08-01", "contract_ord": 0,
        "guarantee_tier": "의무(법정)", "extra_ignored_field": "ok",
    }

    insert_awards(conn, [award])
    insert_awards(conn, [award])
    insert_contracts(conn, [contract])
    insert_contracts(conn, [contract])

    assert conn.execute("SELECT COUNT(*) FROM awards").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0] == 1
    conn.close()


def test_legacy_db_migration_adds_columns_and_deduplicates(tmp_path):
    """구버전 스키마 DB에 ensure_schema를 실행하면 누락 컬럼 추가 + 중복 제거가 안전하게 수행돼야 함."""
    db_file = str(tmp_path / "legacy.db")
    raw_conn = sqlite3.connect(db_file)
    raw_conn.executescript("""
        CREATE TABLE notices (
            notice_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            notice_no TEXT NOT NULL,
            title TEXT
        );
        CREATE TABLE notices_unpriced (
            notice_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            notice_no TEXT NOT NULL,
            title TEXT
        );
        CREATE TABLE awards (
            award_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,
            notice_no TEXT NOT NULL,
            bidder_name TEXT,
            bidder_biz_no TEXT,
            awarded_at TEXT
        );
        CREATE TABLE contracts (
            contract_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,
            notice_no TEXT,
            contract_no TEXT,
            unity_contract_no TEXT,
            contract_name TEXT,
            contract_price INTEGER,
            contracted_at TEXT,
            contractor_name TEXT
        );
        INSERT INTO contracts (source, contract_no, contract_name, contract_price, contracted_at, contractor_name)
        VALUES ('lh', 'C-1', '아파트공사', 20000000000, '2026-05-01', 'A건설'),
               ('lh', 'C-1', '아파트공사', 20000000000, '2026-05-01', 'A건설');
    """)
    raw_conn.commit()
    raw_conn.close()

    conn = get_connection(db_file)
    ensure_schema(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(contracts)").fetchall()}
    assert {"contract_ord", "is_joint_contract", "joint_contractors", "guarantee_tier", "dedup_key"} <= cols
    assert conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0] == 1
    conn.close()


def test_cross_month_queries_and_revisions(tmp_path):
    conn = get_connection(str(tmp_path / "cum.db"))
    ensure_schema(conn)

    upsert_notices(conn, [
        {"notice_id": "g2b:N1:0", "source": "g2b", "notice_no": "N1", "notice_rev": 0, "title": "도로공사"},
    ])
    upsert_notice_revisions(conn, [
        {"notice_id": "g2b:N1:0", "source": "g2b", "notice_no": "N1", "notice_rev": 0, "title": "도로공사"},
        {"notice_id": "g2b:N1:1", "source": "g2b", "notice_no": "N1", "notice_rev": 1, "title": "도로공사(정정)"},
    ])
    insert_awards(conn, [
        {"source": "g2b", "notice_no": "N1", "bidder_name": "A건설", "award_price": 15_000_000_000, "awarded_at": "2026-08-01"},
    ])
    insert_contracts(conn, [
        {"source": "g2b", "notice_no": "N1", "contract_no": "C1", "contract_price": 15_000_000_000, "contracted_at": "2026-09-01"},
    ])

    assert load_known_notice_nos(conn, "g2b") == {"N1"}
    assert len(load_awards_for_notices(conn, "g2b", ["N1"])) == 1
    assert len(load_contracts_for_notices(conn, "g2b", ["N1"])) == 1
    assert conn.execute("SELECT COUNT(*) FROM notice_revisions WHERE notice_no='N1'").fetchone()[0] == 2
    conn.close()
