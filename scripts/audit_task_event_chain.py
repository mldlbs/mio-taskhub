"""Read-only Task/TaskEvent consistency audit.

The database is opened with SQLite mode=ro and PRAGMA query_only=ON.
This script never migrates, repairs, or writes task data.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mio_taskhub.workflow.audit import audit_task_history  # noqa: E402


def _find_table(connection: sqlite3.Connection, preferred: str, required: set[str]) -> str:
    tables = {
        row[0]: {column[1] for column in connection.execute(f'PRAGMA table_info("{row[0]}")')}
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if preferred in tables and required <= tables[preferred]:
        return preferred
    matches = [name for name, columns in tables.items() if required <= columns]
    if len(matches) != 1:
        raise RuntimeError(
            f"cannot uniquely identify table for {sorted(required)}; "
            f"preferred={preferred!r}, matches={matches}"
        )
    return matches[0]


def _load_creation_stage(payload: str | None) -> str | None:
    if not payload:
        return None
    try:
        value = json.loads(payload)
    except (TypeError, ValueError):
        return None
    stage = value.get("stage") if isinstance(value, dict) else None
    return str(getattr(stage, "value", stage)) if stage is not None else None


def audit_database(db_path: Path) -> dict:
    uri = db_path.expanduser().resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        task_table = _find_table(
            connection, "task", {"id", "state", "stage", "created_at"}
        )
        task_event_table = _find_table(
            connection,
            "taskevent",
            {"id", "task_id", "from_state", "from_stage", "to_state", "to_stage"},
        )
        event_table = _find_table(
            connection, "event", {"id", "type", "entity", "entity_id", "payload"}
        )

        tasks = connection.execute(
            f'SELECT id, state, stage FROM "{task_table}" ORDER BY id'
        ).fetchall()
        task_events: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in connection.execute(
            f'SELECT id, task_id, from_state, from_stage, to_state, to_stage '
            f'FROM "{task_event_table}" ORDER BY task_id, id'
        ):
            task_events[str(row["task_id"])].append(row)

        creation_events: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in connection.execute(
            f'SELECT entity_id, payload FROM "{event_table}" '
            "WHERE type='task_created' AND entity='task' ORDER BY id"
        ):
            creation_events[str(row["entity_id"])].append(row)

        status_counts: Counter[str] = Counter()
        anchor_counts: Counter[str] = Counter()
        reason_counts: Counter[str] = Counter()
        samples: list[dict] = []
        for task in tasks:
            task_id = str(task["id"])
            events = task_events.get(task_id, [])
            anchors = creation_events.get(task_id, [])
            initial_stage = (
                _load_creation_stage(anchors[0]["payload"])
                if len(anchors) == 1 else None
            )
            result = audit_task_history(
                events,
                current_state=task["state"],
                current_stage=task["stage"],
                initial_state="queued",
                initial_stage=initial_stage,
                creation_anchor_count=len(anchors),
            )
            status_counts[result["status"]] += 1
            anchor_counts[result["history_anchor"]] += 1
            reason_counts[result["reason"]] += 1
            if result["status"] != "PASS" or result["history_anchor"] != "VERIFIED":
                if len(samples) < 30:
                    samples.append({
                        "task_id": task_id,
                        "status": result["status"],
                        "reason": result["reason"],
                        "history_anchor": result["history_anchor"],
                        "event_count": result["event_count"],
                        "errors": result.get("errors", [])[:5],
                    })

        return {
            "database": str(db_path.expanduser().resolve()),
            "mode": "READ_ONLY",
            "tables": {
                "task": task_table,
                "task_event": task_event_table,
                "event": event_table,
            },
            "task_count": len(tasks),
            "task_event_count": sum(len(rows) for rows in task_events.values()),
            "task_created_event_count": sum(len(rows) for rows in creation_events.values()),
            "status_counts": dict(status_counts),
            "history_anchor_counts": dict(anchor_counts),
            "reason_counts": dict(reason_counts),
            "non_pass_or_unanchored_samples": samples,
            "limitations": [
                "A verified creation anchor plus a continuous TaskEvent chain "
                "does not provide cryptographic tamper evidence.",
                "This audit checks state/stage only, not every Task projection field.",
                "Tasks with no TaskEvent transitions remain INCONCLUSIVE.",
            ],
        }
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=Path.home() / ".mio_taskhub" / "taskhub.db",
        help="SQLite database path (opened strictly read-only)",
    )
    args = parser.parse_args()
    try:
        report = audit_database(args.db)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
