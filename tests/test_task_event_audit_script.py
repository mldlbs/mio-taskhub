"""Integration tests for the read-only TaskEvent database audit."""
import json
import sqlite3

from scripts.audit_task_event_chain import audit_database


def make_db(path):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE task (
            id TEXT PRIMARY KEY, state TEXT NOT NULL, stage TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE taskevent (
            id INTEGER PRIMARY KEY, task_id TEXT NOT NULL,
            from_state TEXT, from_stage TEXT, to_state TEXT, to_stage TEXT
        );
        CREATE TABLE event (
            id INTEGER PRIMARY KEY, type TEXT NOT NULL, entity TEXT NOT NULL,
            entity_id TEXT NOT NULL, payload TEXT
        );
        """
    )
    connection.commit()
    return connection


def test_database_audit_verifies_creation_anchor_without_writes(tmp_path):
    path = tmp_path / "taskhub.db"
    connection = make_db(path)
    connection.execute(
        "INSERT INTO task VALUES (?, ?, ?, ?)",
        ("t1", "claimed", "implementing", "2026-01-01T00:00:00"),
    )
    connection.execute(
        "INSERT INTO taskevent VALUES (?, ?, ?, ?, ?, ?)",
        (10, "t1", "queued", "ready", "claimed", "implementing"),
    )
    connection.execute(
        "INSERT INTO event VALUES (?, ?, ?, ?, ?)",
        (1, "task_created", "task", "t1", json.dumps({"stage": "ready"})),
    )
    connection.commit()
    connection.close()

    report = audit_database(path)
    assert report["mode"] == "READ_ONLY"
    assert report["status_counts"] == {"PASS": 1}
    assert report["history_anchor_counts"] == {"VERIFIED": 1}

    check = sqlite3.connect(path)
    assert check.execute("SELECT COUNT(*) FROM taskevent").fetchone()[0] == 1
    check.close()


def test_database_audit_does_not_invent_missing_creation_anchor(tmp_path):
    path = tmp_path / "taskhub.db"
    connection = make_db(path)
    connection.execute(
        "INSERT INTO task VALUES (?, ?, ?, ?)",
        ("t1", "claimed", "implementing", "2026-01-01T00:00:00"),
    )
    connection.execute(
        "INSERT INTO taskevent VALUES (?, ?, ?, ?, ?, ?)",
        (10, "t1", "queued", "ready", "claimed", "implementing"),
    )
    connection.commit()
    connection.close()

    report = audit_database(path)
    assert report["status_counts"] == {"PASS": 1}
    assert report["history_anchor_counts"] == {"UNVERIFIED": 1}


def test_database_audit_marks_tasks_without_transitions_inconclusive(tmp_path):
    path = tmp_path / "taskhub.db"
    connection = make_db(path)
    connection.execute(
        "INSERT INTO task VALUES (?, ?, ?, ?)",
        ("t1", "queued", "ready", "2026-01-01T00:00:00"),
    )
    connection.execute(
        "INSERT INTO event VALUES (?, ?, ?, ?, ?)",
        (1, "task_created", "task", "t1", json.dumps({"stage": "ready"})),
    )
    connection.commit()
    connection.close()

    report = audit_database(path)
    assert report["status_counts"] == {"INCONCLUSIVE": 1}
    assert report["history_anchor_counts"] == {"UNVERIFIED": 1}
