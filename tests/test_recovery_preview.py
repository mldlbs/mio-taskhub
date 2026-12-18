"""Tests for read-only failure-aware task graph recovery previews."""
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from mio_taskhub.db import engine
from mio_taskhub.main import app
from mio_taskhub.models import Task, TaskStage, TaskState
from mio_taskhub.recovery import build_recovery_preview

client = TestClient(app)


def _mk(title, state=TaskState.QUEUED, stage=TaskStage.READY, deps=None):
    with Session(engine) as db:
        task = Task(title=title, state=state, stage=stage, depends_on=list(deps or []))
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def test_preview_finds_transitive_impact_and_protects_completed_and_active_nodes():
    failed = _mk("failed", state=TaskState.FAILED, stage=TaskStage.IMPLEMENTING)
    queued = _mk("queued", deps=[failed])
    completed = _mk(
        "completed",
        state=TaskState.COMPLETED,
        stage=TaskStage.DONE,
        deps=[queued],
    )
    active = _mk(
        "active",
        state=TaskState.RUNNING,
        stage=TaskStage.IMPLEMENTING,
        deps=[failed],
    )
    unrelated = _mk("unrelated")

    with Session(engine) as db:
        preview = build_recovery_preview(db.exec(select(Task)).all(), failed)

    by_id = {item["id"]: item for item in preview["affected"]}
    assert set(by_id) == {queued, completed, active}
    assert unrelated not in by_id
    assert by_id[completed]["action"] == "revalidate_before_reuse"
    assert by_id[completed]["impact_path"] == [failed, queued, completed]
    assert by_id[active]["action"] == "wait_for_active_run"
    assert by_id[queued]["action"] == "replan_before_resume"
    assert preview["safe_to_resume"] is False
    assert preview["mutates_state"] is False
    assert preview["summary"] == {
        "affected": 3,
        "replan_required": 1,
        "completed_revalidation_required": 1,
        "active_runs_untouched": 1,
        "cancelled_excluded": 0,
    }


def test_preview_stops_on_cycle_and_reports_missing_dependencies():
    failed = _mk("failed", state=TaskState.FAILED, stage=TaskStage.IMPLEMENTING)
    child = _mk("child", deps=[failed, "missing-dependency"])
    with Session(engine) as db:
        root = db.get(Task, failed)
        root.depends_on = [child]
        db.add(root)
        db.commit()
        preview = build_recovery_preview(db.exec(select(Task)).all(), failed)

    assert preview["strategy"] == "stop_and_inspect"
    codes = {item["code"] for item in preview["hazards"]}
    assert "dependency_cycle" in codes
    assert "missing_dependencies" in codes
    missing = next(item for item in preview["hazards"]
                   if item["code"] == "missing_dependencies")
    assert missing["dependency_ids"] == ["missing-dependency"]


def test_preview_fingerprint_is_stable_and_tracks_graph_state():
    failed = _mk("failed", state=TaskState.FAILED, stage=TaskStage.IMPLEMENTING)
    child = _mk("child", deps=[failed])
    with Session(engine) as db:
        first = build_recovery_preview(db.exec(select(Task)).all(), failed)
        second = build_recovery_preview(db.exec(select(Task)).all(), failed)
        assert first["plan_fingerprint"] == second["plan_fingerprint"]
        task = db.get(Task, child)
        task.state = TaskState.RUNNING
        task.stage = TaskStage.IMPLEMENTING
        db.add(task)
        db.commit()
        third = build_recovery_preview(db.exec(select(Task)).all(), failed)

    assert third["plan_fingerprint"] != first["plan_fingerprint"]


def test_recovery_preview_endpoint_is_read_only_and_rejects_non_failed_roots():
    failed = _mk("failed", state=TaskState.FAILED, stage=TaskStage.IMPLEMENTING)
    child = _mk("child", deps=[failed])
    before = client.get(f"/api/v1/tasks/{child}").json()["state"]

    response = client.get(f"/api/v1/tasks/{failed}/recovery-preview")
    assert response.status_code == 200, response.text
    assert response.json()["strategy"] == "replan_affected_subgraph"
    assert client.get(f"/api/v1/tasks/{child}").json()["state"] == before

    healthy = _mk("healthy")
    rejected = client.get(f"/api/v1/tasks/{healthy}/recovery-preview")
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "recovery.root_not_failed"


def test_recovery_preview_endpoint_returns_404_for_missing_task():
    response = client.get("/api/v1/tasks/not-a-task/recovery-preview")
    assert response.status_code == 404


def test_cancelled_descendants_are_reported_but_never_reopened_automatically():
    failed = _mk("failed", state=TaskState.FAILED, stage=TaskStage.IMPLEMENTING)
    cancelled = _mk(
        "cancelled",
        state=TaskState.CANCELLED,
        stage=TaskStage.CANCELLED,
        deps=[failed],
    )
    with Session(engine) as db:
        preview = build_recovery_preview(db.exec(select(Task)).all(), failed)

    item = next(item for item in preview["affected"] if item["id"] == cancelled)
    assert item["action"] == "exclude_cancelled"
    assert preview["summary"]["cancelled_excluded"] == 1
