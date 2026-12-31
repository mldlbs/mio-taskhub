"""Tests for deterministic TaskEvent chain auditing."""
from types import SimpleNamespace

from mio_taskhub.workflow.audit import audit_task_event_chain, audit_task_history


def ev(event_id, from_state, from_stage, to_state, to_stage):
    return SimpleNamespace(
        id=event_id,
        from_state=from_state,
        from_stage=from_stage,
        to_state=to_state,
        to_stage=to_stage,
    )


def test_contiguous_chain_and_projection_pass():
    events = [
        ev(10, "queued", "ready", "claimed", "implementing"),
        ev(11, "claimed", "implementing", "running", "implementing"),
        ev(12, "running", "implementing", "completed", "implementing"),
    ]
    result = audit_task_event_chain(
        events, current_state="completed", current_stage="implementing"
    )
    assert result["status"] == "PASS"
    assert result["history_anchor"] == "UNVERIFIED"


def test_missing_middle_transition_is_detected():
    # Event 12 follows event 10's target, but event 11 has been omitted.
    events = [
        ev(10, "queued", "ready", "claimed", "implementing"),
        ev(12, "running", "implementing", "completed", "implementing"),
    ]
    result = audit_task_event_chain(events)
    assert result["status"] == "FAIL"
    assert any("chain_break" in item for item in result["errors"])


def test_projection_mismatch_is_detected():
    events = [ev(10, "queued", "ready", "claimed", "implementing")]
    result = audit_task_event_chain(
        events, current_state="running", current_stage="implementing"
    )
    assert result["status"] == "FAIL"
    assert any("projection_state" in item for item in result["errors"])


def test_cancelled_sentinel_is_normalized_for_reopen_chain():
    events = [
        ev(10, "queued", "ready", "cancelled", "ready"),
        ev(11, "cancelled", "brainstorming", "queued", "ready"),
    ]
    result = audit_task_event_chain(
        events, current_state="queued", current_stage="ready"
    )
    assert result["status"] == "PASS"


def test_legacy_blocked_failed_state_is_normalized():
    events = [
        ev(10, "queued", "ready", "blocked_failed", "ready"),
        ev(11, "queued", "ready", "claimed", "implementing"),
    ]
    result = audit_task_event_chain(events)
    assert result["status"] == "PASS"


def test_out_of_order_or_duplicate_ids_fail():
    events = [
        ev(12, "queued", "ready", "claimed", "implementing"),
        ev(11, "claimed", "implementing", "running", "implementing"),
    ]
    result = audit_task_event_chain(events)
    assert result["status"] == "FAIL"
    assert any("event_order" in item for item in result["errors"])


def test_empty_history_is_inconclusive():
    result = audit_task_event_chain([])
    assert result["status"] == "INCONCLUSIVE"
    assert result["history_anchor"] == "UNVERIFIED"


def test_missing_transition_fields_are_inconclusive():
    event = SimpleNamespace(
        id=1, from_state="queued", from_stage="ready",
        to_state="claimed", to_stage=None,
    )
    result = audit_task_event_chain([event])
    assert result["status"] == "INCONCLUSIVE"
    assert result["reason"] == "missing_transition_fields"


def test_cancelled_event_source_stage_is_not_over_normalized():
    events = [
        ev(10, "queued", "ready", "cancelled", "ready"),
        ev(11, "cancelled", "ready", "queued", "ready"),
    ]
    result = audit_task_event_chain(events)
    assert result["status"] == "FAIL"
    assert any("chain_break" in item for item in result["errors"])


def test_cancelled_projection_must_use_cancelled_stage_sentinel():
    events = [ev(10, "queued", "ready", "cancelled", "ready")]
    result = audit_task_event_chain(
        events, current_state="cancelled", current_stage="ready"
    )
    assert result["status"] == "FAIL"
    assert any("projection_stage" in item for item in result["errors"])



def test_creation_anchor_verifies_first_transition_baseline():
    events = [
        ev(10, "queued", "ready", "claimed", "implementing"),
        ev(11, "claimed", "implementing", "running", "implementing"),
    ]
    result = audit_task_history(
        events,
        current_state="running",
        current_stage="implementing",
        initial_state="queued",
        initial_stage="ready",
        creation_anchor_count=1,
    )
    assert result["status"] == "PASS"
    assert result["history_anchor"] == "VERIFIED"


def test_creation_anchor_detects_missing_prefix():
    events = [
        ev(11, "claimed", "implementing", "running", "implementing"),
    ]
    result = audit_task_history(
        events,
        current_state="running",
        current_stage="implementing",
        initial_state="queued",
        initial_stage="ready",
        creation_anchor_count=1,
    )
    assert result["status"] == "FAIL"
    assert result["reason"] == "creation_anchor_mismatch"


def test_missing_creation_anchor_keeps_segment_unverified():
    events = [ev(10, "queued", "ready", "claimed", "implementing")]
    result = audit_task_history(
        events,
        current_state="claimed",
        current_stage="implementing",
        initial_stage="ready",
        creation_anchor_count=0,
    )
    assert result["status"] == "PASS"
    assert result["history_anchor"] == "UNVERIFIED"


def test_ambiguous_creation_anchors_do_not_claim_verified_history():
    events = [ev(10, "queued", "ready", "claimed", "implementing")]
    result = audit_task_history(
        events,
        current_state="claimed",
        current_stage="implementing",
        initial_stage="ready",
        creation_anchor_count=2,
    )
    assert result["status"] == "PASS"
    assert result["history_anchor"] == "UNVERIFIED"
    assert result["anchor_reason"] == "multiple_task_created_events"



def test_creation_anchor_does_not_upgrade_missing_transition_fields_to_fail():
    event = ev(10, "queued", "ready", "claimed", None)
    result = audit_task_history(
        [event],
        current_state="claimed",
        current_stage="implementing",
        initial_state="queued",
        initial_stage="ready",
        creation_anchor_count=1,
    )
    assert result["status"] == "INCONCLUSIVE"
    assert result["history_anchor"] == "UNVERIFIED"
