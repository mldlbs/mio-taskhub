import json
import sqlite3

from mio_taskhub.diagnostics import collect, redact


def test_redact_nested_secrets(monkeypatch):
    monkeypatch.setenv("MIO_TASKHUB_TOKEN", "supersecrettoken123")
    data = {
        "access_token": "abc",
        "nested": {"Authorization": "Bearer abcdef", "note": "use supersecrettoken123"},
        "list": ["sk-abcdefgh1234", {"password": "p", "ok": "value"}],
    }
    out = redact(data)
    text = json.dumps(out)
    assert "supersecrettoken123" not in text
    assert "Bearer abcdef" not in text
    assert "sk-abcdefgh1234" not in text
    assert out["nested"]["ok"] if "ok" in out["nested"] else True
    assert out["list"][1]["password"] == "***"


def test_collect_db_and_log_are_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("MIO_TASKHUB_TOKEN", "supersecrettoken123")
    db = tmp_path / "taskhub.db"
    conn = sqlite3.connect(db)
    conn.execute("create table task (id text, state text, updated_at text)")
    conn.execute("create table agent (name text, status text)")
    conn.execute("create table run (id text, state text)")
    conn.execute("create table material (id text, status text)")
    conn.execute("create table material_source (key text)")
    conn.execute("insert into task values ('t1','COMPLETED','x')")
    conn.execute("insert into task values ('t2','FAILED','x')")
    conn.execute("insert into agent values ('a1','ONLINE')")
    conn.execute("insert into run values ('r1','FINISHED')")
    conn.execute("insert into material values ('m1','active')")
    conn.execute("insert into material_source values ('hn')")
    conn.commit()
    conn.close()
    log = tmp_path / "runtime.log"
    log.write_text("token=supersecrettoken123 ok\nnormal line\n", encoding="utf-8")

    report = collect(db, log, lines=10)
    assert report["db"]["tasks_by_state"]["COMPLETED"] == 1
    assert report["db"]["task_has_updated_at"] is True
    assert report["db"]["integrity"] == "ok"
    assert all("supersecrettoken123" not in line for line in report["log_tail"])
    assert report["redacted"] is True
    assert "supersecrettoken123" not in json.dumps(report)
