"""Deterministic consistency checks for TaskEvent lifecycle chains.

This module deliberately does not claim that the first retained event is the
beginning of a task's history. It checks only the supplied ordered segment and
optionally its final Task projection.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def _value(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _canonical_state(value: Any) -> str | None:
    state = _value(value)
    # Legacy persisted state accepted by transitions._orm_to_status_state().
    return "queued" if state == "blocked_failed" else state


def _event_target_stage(value: Any, state: Any) -> str | None:
    # A cancellation event stores the logical stage, but its resulting Task
    # projection uses the CANCELLED sentinel; the next transition reads it as
    # BRAINSTORMING through _orm_to_status_stage().
    return "brainstorming" if _canonical_state(state) == "cancelled" else _value(value)


def _projection_stage(value: Any, state: Any) -> str | None:
    # Normalize only the actual persisted sentinel. Do not mask an unexpected
    # stage value merely because the task state is cancelled.
    if _value(value) == "cancelled" and _canonical_state(state) == "cancelled":
        return "brainstorming"
    return _value(value)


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
        missing = [name for name in required if getattr(event, name, None) is None]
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

        event_id = getattr(event, "id", None)
        if event_id is None:
            return {
                "status": "INCONCLUSIVE",
                "reason": "missing_event_id",
                "event_count": len(rows),
                "event_index": index,
                "history_anchor": "UNVERIFIED",
                "errors": [],
            }
        if index and event_id <= getattr(rows[index - 1], "id"):
            errors.append(
                f"event_order: index={index} previous_id="
                f"{getattr(rows[index - 1], 'id')} current_id={event_id}"
            )

        if index:
            previous = rows[index - 1]
            expected_state = _canonical_state(previous.to_state)
            actual_state = _canonical_state(event.from_state)
            expected_stage = _event_target_stage(previous.to_stage, previous.to_state)
            actual_stage = _value(event.from_stage)
            if actual_state != expected_state or actual_stage != expected_stage:
                errors.append(
                    f"chain_break: event_id={event_id} "
                    f"expected_from=({expected_state},{expected_stage}) "
                    f"actual_from=({actual_state},{actual_stage})"
                )

    last = rows[-1]
    expected_state = _canonical_state(last.to_state)
    expected_stage = _event_target_stage(last.to_stage, last.to_state)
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
