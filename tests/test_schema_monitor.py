import json
import os
import sqlite3
import tempfile

import pytest

from src.db import ensure_schema, get_connection
from src.schema_monitor import find_problems


@pytest.fixture
def db_path():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    conn = get_connection(path)
    ensure_schema(conn)
    yield path, conn
    conn.close()
    os.unlink(path)


def test_no_problems_when_all_success(db_path):
    path, conn = db_path
    conn.execute(
        "INSERT INTO source_runs (run_id, source, started_at, ended_at, status, fetched_count, filtered_count) "
        "VALUES ('r1','lh','2026-06-01T00:00:00','2026-06-01T00:01:00','success',10,5)"
    )
    conn.execute(
        "INSERT INTO notices (notice_id, source, notice_no, raw_payload) VALUES (?,?,?,?)",
        ("lh:1:1", "lh", "1", json.dumps({"bidNum": "1", "bidnmKor": "x", "presmtPrc": "1"})),
    )
    conn.commit()
    assert find_problems(path) == []


def test_flags_failed_run_redacts_secret_and_dedups_title(db_path):
    path, conn = db_path
    conn.execute(
        "INSERT INTO source_runs (run_id, source, started_at, ended_at, status, error_message) "
        "VALUES ('r999','g2b','2026-06-01T00:00:00','2026-06-01T00:01:00','error',"
        "'403 for https://apis.data.go.kr/x?serviceKey=SECRET_XYZ&type=json')"
    )
    conn.commit()
    problems = find_problems(path)
    assert len(problems) == 1
    assert problems[0]["title"] == "[schema-monitor] g2b 어댑터 실행 실패"
    assert "r999" not in problems[0]["title"]
    assert "SECRET_XYZ" not in problems[0]["body"]
    assert "serviceKey=***" in problems[0]["body"]


def test_flags_schema_drift(db_path):
    path, conn = db_path
    conn.execute(
        "INSERT INTO source_runs (run_id, source, started_at, ended_at, status) "
        "VALUES ('r1','lh','2026-06-01T00:00:00','2026-06-01T00:01:00','success')"
    )
    conn.execute(
        "INSERT INTO notices (notice_id, source, notice_no, raw_payload) VALUES (?,?,?,?)",
        ("lh:1:1", "lh", "1", json.dumps({"someOtherField": "x"})),
    )
    conn.commit()
    problems = find_problems(path)
    assert len(problems) == 1
    assert "스키마 변경 의심" in problems[0]["title"]


def test_flags_contract_schema_drift(db_path):
    path, conn = db_path
    conn.execute(
        "INSERT INTO source_runs (run_id, source, started_at, ended_at, status, fetched_count) "
        "VALUES ('r1','ex','2026-06-01T00:00:00','2026-06-01T00:01:00','success',5)"
    )
    conn.execute(
        "INSERT INTO contracts (source, contract_no, dedup_key, raw_payload) VALUES (?,?,?,?)",
        ("ex", "C1", "k1", json.dumps({"renamedField": "x"})),
    )
    conn.commit()
    problems = find_problems(path)
    assert len(problems) == 1
    assert "[contracts]" in problems[0]["body"]


def test_flags_zero_row_anomaly_on_major_source(db_path):
    path, conn = db_path
    conn.execute(
        "INSERT INTO source_runs (run_id, source, started_at, ended_at, status, fetched_count) "
        "VALUES ('r1','g2b','2026-06-01T00:00:00','2026-06-01T00:01:00','success',0)"
    )
    conn.commit()
    problems = find_problems(path)
    assert len(problems) == 1
    assert "0건 이상 감지" in problems[0]["title"]


def test_missing_db_or_empty_db_returns_empty(tmp_path):
    assert find_problems(str(tmp_path / "nonexistent.db")) == []
    empty_db = str(tmp_path / "empty.db")
    sqlite3.connect(empty_db).close()
    assert find_problems(empty_db) == []
