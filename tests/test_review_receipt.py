"""Commit-bound Review Receipt tests."""
import subprocess

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect
from sqlmodel import Session, SQLModel

from mio_taskhub.migrations import run_migrations
from mio_taskhub.models import Task, TaskReview
from mio_taskhub.review_receipt import (
    capture_review_receipt,
    enforce_latest_review_receipt,
    evaluate_review_receipt,
)


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _repo(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "receipt-test@example.invalid")
    _git(root, "config", "user.name", "Receipt Test")
    (root / "spec.md").write_text("# Spec v1\n", encoding="utf-8")
    _git(root, "add", "spec.md")
    _git(root, "commit", "-m", "initial spec")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "refs/remotes/origin/main", base)
    _git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(root, "checkout", "-b", "feature")
    (root / "implementation.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "implementation.py")
    _git(root, "commit", "-m", "implement feature")
    task = Task(title="receipt-test", workspace=str(root), doc_paths={"spec": "spec.md"})
    return root, task


def test_receipt_is_bound_and_valid_for_same_snapshot(tmp_path):
    _, task = _repo(tmp_path)
    receipt = capture_review_receipt(task)
    review = TaskReview(task_id="t1", decision="approve", **receipt)
    assert receipt["receipt_status"] == "bound"
    assert evaluate_review_receipt(task, review)["status"] == "valid"


def test_new_commit_makes_receipt_stale(tmp_path):
    root, task = _repo(tmp_path)
    review = TaskReview(task_id="t1", decision="approve", **capture_review_receipt(task))
    (root / "implementation.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(root, "add", "implementation.py")
    _git(root, "commit", "-m", "change implementation")
    result = evaluate_review_receipt(task, review)
    assert result["status"] == "stale"
    assert result["reason"] == "target_commit_changed"


def test_base_branch_advance_makes_receipt_stale(tmp_path):
    root, task = _repo(tmp_path)
    review = TaskReview(task_id="t1", decision="approve", **capture_review_receipt(task))
    _git(root, "checkout", "main")
    (root / "base-change.txt").write_text("base moved\n", encoding="utf-8")
    _git(root, "add", "base-change.txt")
    _git(root, "commit", "-m", "advance base")
    new_base = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "refs/remotes/origin/main", new_base)
    _git(root, "checkout", "feature")
    result = evaluate_review_receipt(task, review)
    assert result["status"] == "stale"
    assert result["reason"] == "base_commit_changed"


def test_external_spec_change_makes_receipt_stale(tmp_path):
    _, task = _repo(tmp_path)
    external_spec = tmp_path / "external-spec.md"
    external_spec.write_text("# External v1\n", encoding="utf-8")
    task.doc_paths = {"spec": str(external_spec)}
    review = TaskReview(task_id="t1", decision="approve", **capture_review_receipt(task))
    external_spec.write_text("# External v2\n", encoding="utf-8")
    result = evaluate_review_receipt(task, review)
    assert result["status"] == "stale"
    assert result["reason"] == "spec_fingerprint_changed"


def test_dirty_worktree_invalidates_receipt(tmp_path):
    root, task = _repo(tmp_path)
    review = TaskReview(task_id="t1", decision="approve", **capture_review_receipt(task))
    (root / "implementation.py").write_text("VALUE = dirty\n", encoding="utf-8")
    result = evaluate_review_receipt(task, review)
    assert result["status"] == "stale"
    assert result["reason"] == "dirty_worktree"


def test_missing_git_workspace_is_unbound(tmp_path):
    task = Task(title="no-git", workspace=str(tmp_path))
    receipt = capture_review_receipt(task)
    assert receipt["receipt_status"] == "unbound"
    assert receipt["receipt_reason"] == "git_repository_unavailable"


def test_receipt_migration_is_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'receipt.db'}")
    SQLModel.metadata.create_all(engine)
    run_migrations(engine)
    run_migrations(engine)
    columns = {c["name"] for c in inspect(engine).get_columns("taskreview")}
    assert {
        "receipt_version", "receipt_status", "receipt_reason", "target_commit",
        "base_commit", "spec_fingerprint", "scope_fingerprint", "verification_receipt_id", "review_scope",
    } <= columns


def test_block_gate_rejects_unbound_legacy_review(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'gate.db'}")
    SQLModel.metadata.create_all(engine)
    task = Task(id="t1", title="gate", workspace=str(tmp_path))
    with Session(engine) as db:
        db.add(TaskReview(task_id="t1", decision="approve", summary="legacy"))
        db.commit()
        monkeypatch.setenv("MIO_REVIEW_RECEIPT_GATE", "block")
        with pytest.raises(HTTPException) as exc_info:
            enforce_latest_review_receipt(db, task)
        assert exc_info.value.status_code == 422
        assert exc_info.value.detail["code"] == "review.receipt_invalid"


def test_block_gate_accepts_current_valid_receipt(tmp_path, monkeypatch):
    _, task = _repo(tmp_path)
    engine = create_engine(f"sqlite:///{tmp_path / 'valid-gate.db'}")
    SQLModel.metadata.create_all(engine)
    receipt = capture_review_receipt(task)
    assert receipt["receipt_status"] == "bound"
    task.id = "t1"
    with Session(engine) as db:
        db.add(TaskReview(task_id="t1", decision="approve", **receipt))
        db.commit()
        monkeypatch.setenv("MIO_REVIEW_RECEIPT_GATE", "block")
        assert enforce_latest_review_receipt(db, task)["status"] == "valid"
