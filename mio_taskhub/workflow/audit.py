"""Deterministic consistency checks for TaskEvent lifecycle chains.

This module deliberately does not claim that the first retained event is the
beginning of a task's history. It checks only the supplied ordered segment and
optionally its final Task projection.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def _field(row: Any, name: str, default: Any = None) -> Any:
    if hasattr(row, "keys") and name in row.keys():
        return row[name]
    return getattr(row, name, default)


def _value(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _canonical_state(value: Any) -> str | None:
    state = _value(value)
    if state is None:
        return None
    # Raw SQLite reads of SQLAlchemy Enum columns may return enum member names
    # (e.g. QUEUED), while TaskEvent stores lowercase enum values.
    state = state.lower()
    # Legacy persisted state accepted by transitions._orm_to_status_state().
    return "queued" if state == "blocked_failed" else state


def _canonical_stage(value: Any) -> str | None:
    stage = _value(value)
    return stage.lower() if stage is not None else None


def _event_target_stage(value: Any, state: Any) -> str | None:
    # A cancellation event stores the logical stage, but its resulting Task
    # projection uses the CANCELLED sentinel; the next transition reads it as
    # BRAINSTORMING through _orm_to_status_stage().
    return "brainstorming" if _canonical_state(state) == "cancelled" else _canonical_stage(value)


def _projection_stage(value: Any, state: Any) -> str | None:
    # Normalize only the actual persisted sentinel. Do not mask an unexpected
    # stage value merely because the task state is cancelled.
    if _canonical_stage(value) == "cancelled" and _canonical_state(state) == "cancelled":
        return "brainstorming"
    return _canonical_stage(value)


def audit_task_event_chain(
    events: Iterable[Any],
    *,
    current_state: Any = None,
    current_stage: Any = None,
) -> dict[str, Any]:
    """Audit an already ordered TaskEvent segment against itself and Task.

    Result status:
      PASS: supplied events are continuous and match the supplied projection.
      FAIL: a deterministic contradiction was found.
      INCONCLUSIVE: no events or required event fields are missing.

    A PASS does not prove that earlier events were never deleted. The first
    event is an unanchored baseline until a separately trusted creation anchor
    or sequence/integrity mechanism exists.
    """
    rows = list(events)
    if not rows:
        return {
            "status": "INCONCLUSIVE",
            "reason": "no_task_events",
            "event_count": 0,
            "history_anchor": "UNVERIFIED",
            "errors": [],
        }

    errors: list[str] = []
    for index, event in enumerate(rows):
        required = ("from_state", "from_stage", "to_state", "to_stage")
        missing = [name for name in required if _field(event, name) is None]
        if missing:
            return {
                "status": "INCONCLUSIVE",
                "reason": "missing_transition_fields",
                "event_count": len(rows),
                "event_index": index,
                "missing_fields": missing,
                "history_anchor": "UNVERIFIED",
                "errors": [],
            }

        event_id = _field(event, "id")
        if event_id is None:
            return {
                "status": "INCONCLUSIVE",
                "reason": "missing_event_id",
                "event_count": len(rows),
                "event_index": index,
                "history_anchor": "UNVERIFIED",
                "errors": [],
            }
        if index and event_id <= _field(rows[index - 1], "id"):
            errors.append(
                f"event_order: index={index} previous_id="
                f"{_field(rows[index - 1], 'id')} current_id={event_id}"
            )

        if index:
            previous = rows[index - 1]
            expected_state = _canonical_state(_field(previous, "to_state"))
            actual_state = _canonical_state(_field(event, "from_state"))
            expected_stage = _event_target_stage(_field(previous, "to_stage"), _field(previous, "to_state"))
            actual_stage = _value(_field(event, "from_stage"))
            if actual_state != expected_state or actual_stage != expected_stage:
                errors.append(
                    f"chain_break: event_id={event_id} "
                    f"expected_from=({expected_state},{expected_stage}) "
                    f"actual_from=({actual_state},{actual_stage})"
                )

    last = rows[-1]
    expected_state = _canonical_state(_field(last, "to_state"))
    expected_stage = _event_target_stage(_field(last, "to_stage"), _field(last, "to_state"))
    if current_state is not None:
        actual_state = _canonical_state(current_state)
        if actual_state != expected_state:
            errors.append(
                f"projection_state: expected={expected_state} actual={actual_state}"
            )
    if current_stage is not None:
        actual_stage = _projection_stage(current_stage, current_state)
        if actual_stage != expected_stage:
            errors.append(
                f"projection_stage: expected={expected_stage} actual={actual_stage}"
            )

    return {
        "status": "FAIL" if errors else "PASS",
        "reason": "inconsistency_detected" if errors else "segment_consistent",
        "event_count": len(rows),
        "history_anchor": "UNVERIFIED",
        "errors": errors,
    }



def audit_task_history(
    events: Iterable[Any],
    *,
    current_state: Any,
    current_stage: Any,
    initial_state: Any = "queued",
    initial_stage: Any = None,
    creation_anchor_count: int = 0,
) -> dict[str, Any]:
    """Audit a TaskEvent segment and, when available, its task-created anchor.

    The anchor is the generic Event(type=task_created, entity=task) emitted in
    the same transaction as Task creation. It records the initial stage; the
    Task model's initial state is QUEUED. A single matching anchor upgrades the
    segment baseline from UNVERIFIED to VERIFIED.
    """
    rows = list(events)
    result = audit_task_event_chain(
        rows, current_state=current_state, current_stage=current_stage
    )
    if not rows:
        return result

    if result["status"] == "INCONCLUSIVE":
        result["history_anchor"] = "UNVERIFIED"
        result["anchor_reason"] = "insufficient_transition_data"
        return result

    if creation_anchor_count != 1:
        result["history_anchor"] = "UNVERIFIED"
        if creation_anchor_count > 1:
            result["anchor_reason"] = "multiple_task_created_events"
        else:
            result["anchor_reason"] = "task_created_event_not_found"
        return result

    if initial_stage is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = "creation_anchor_missing_initial_stage"
        result["history_anchor"] = "UNVERIFIED"
        return result

    first = rows[0]
    expected_state = _canonical_state(initial_state)
    actual_state = _canonical_state(_field(first, "from_state"))
    expected_stage = _value(initial_stage)
    actual_stage = _value(_field(first, "from_stage"))
    if actual_state != expected_state or actual_stage != expected_stage:
        result["status"] = "FAIL"
        result["reason"] = "creation_anchor_mismatch"
        result["history_anchor"] = "VERIFIED"
        result["errors"].append(
            f"creation_anchor: expected_from=({expected_state},{expected_stage}) "
            f"actual_from=({actual_state},{actual_stage})"
        )
        return result

    result["history_anchor"] = "VERIFIED"
    result["anchor_reason"] = "task_created_event_matches_first_transition"
    return result
