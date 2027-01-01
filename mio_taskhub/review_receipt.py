"""Commit-bound Review Receipt.

This receipt binds an approval to an exact Git HEAD, base-ref HEAD and registered
specification-document fingerprint. It is provenance metadata, not proof that
tests were independently executed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlmodel import select

from mio_taskhub.doc_paths import doc_path_of
from mio_taskhub.models import TaskReview
from mio_taskhub.read_evidence import file_fingerprint, resolve_doc_path

RECEIPT_VERSION = 1
_SPEC_KINDS = ("requirement", "spec", "api", "plan", "test")
_OFF = ("0", "off", "false", "no", "disabled")


def receipt_mode() -> str:
    raw = (os.environ.get("MIO_REVIEW_RECEIPT_GATE") or "warn").strip().lower()
    if raw in _OFF:
        return "off"
    return "block" if raw == "block" else "warn"


def _git(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _unbound(reason: str) -> dict[str, Any]:
    return {
        "receipt_version": RECEIPT_VERSION,
        "receipt_status": "unbound",
        "receipt_reason": reason,
        "target_commit": None,
        "base_commit": None,
        "spec_fingerprint": None,
        "scope_fingerprint": None,
        "review_scope": [],
    }


def _base_snapshot(root: Path, head: str) -> tuple[str, str, str] | None:
    """Return base ref, its current HEAD and merge-base for scope calculation."""
    upstream = _git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    origin_head = _git(root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    candidates = [origin_head] if origin_head else []
    candidates.extend(("origin/main", "origin/master"))
    if upstream:
        candidates.append(upstream)
    for ref in dict.fromkeys(candidates):
        if not ref:
            continue
        base_commit = _git(root, "rev-parse", "--verify", ref)
        merge_base = _git(root, "merge-base", head, ref)
        if base_commit and merge_base:
            return ref, base_commit, merge_base
    return None


def _spec_fingerprint(task: Any) -> str | None:
    entries = []
    for kind in _SPEC_KINDS:
        rel = doc_path_of(task, kind)
        if not rel:
            continue
        path = resolve_doc_path(task, kind)
        fp = file_fingerprint(path)
        if not fp:
            return None
        entries.append({"kind": kind, "path": rel.replace("\\", "/"), "sha256": fp})
    raw = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def capture_review_receipt(task: Any) -> dict[str, Any]:
    """Capture a receipt only for a clean Git worktree with a resolvable base."""
    workspace = str(getattr(task, "workspace", "") or "").strip()
    if not workspace:
        return _unbound("workspace_missing")
    root_raw = _git(Path(workspace), "rev-parse", "--show-toplevel")
    if not root_raw:
        return _unbound("git_repository_unavailable")
    root = Path(root_raw)
    head = _git(root, "rev-parse", "HEAD")
    if not head or len(head) != 40:
        return _unbound("head_unavailable")
    status = _git(root, "status", "--porcelain", "--untracked-files=normal")
    if status is None:
        return _unbound("git_status_unavailable")
    if status:
        return _unbound("dirty_worktree")
    base_snapshot = _base_snapshot(root, head)
    if not base_snapshot:
        return _unbound("base_ref_unavailable")
    _base_ref, base_commit, merge_base = base_snapshot
    spec_fp = _spec_fingerprint(task)
    if spec_fp is None:
        return _unbound("spec_document_unavailable")
    names_raw = _git(root, "diff", "--name-only", "--no-renames", f"{merge_base}...{head}")
    if names_raw is None:
        return _unbound("review_scope_unavailable")
    scope = sorted({line.strip().replace("\\", "/") for line in names_raw.splitlines() if line.strip()})
    scope_raw = json.dumps(scope, ensure_ascii=False, separators=(",", ":"))
    scope_fp = "sha256:" + hashlib.sha256(scope_raw.encode("utf-8")).hexdigest()
    return {
        "receipt_version": RECEIPT_VERSION,
        "receipt_status": "bound",
        "receipt_reason": "",
        "target_commit": head,
        "base_commit": base_commit,
        "spec_fingerprint": spec_fp,
        "scope_fingerprint": scope_fp,
        "review_scope": scope,
    }


def evaluate_review_receipt(
    task: Any, review: TaskReview, current_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recompute current provenance and compare it with the immutable review snapshot."""
    stored = {
        "receipt_version": getattr(review, "receipt_version", None),
        "receipt_status": getattr(review, "receipt_status", "unbound"),
        "receipt_reason": getattr(review, "receipt_reason", ""),
        "target_commit": getattr(review, "target_commit", None),
        "base_commit": getattr(review, "base_commit", None),
        "spec_fingerprint": getattr(review, "spec_fingerprint", None),
        "scope_fingerprint": getattr(review, "scope_fingerprint", None),
    }
    if stored["receipt_status"] != "bound" or stored["receipt_version"] != RECEIPT_VERSION:
        return {"status": "unbound", "reason": stored["receipt_reason"] or "legacy_or_unbound"}
    current = current_snapshot if current_snapshot is not None else capture_review_receipt(task)
    if current["receipt_status"] != "bound":
        reason = current["receipt_reason"]
        status = "stale" if reason == "dirty_worktree" else "workspace_unavailable"
        return {"status": status, "reason": reason}
    for key in ("target_commit", "base_commit", "spec_fingerprint", "scope_fingerprint"):
        if stored[key] != current[key]:
            return {"status": "stale", "reason": f"{key}_changed",
                    "expected": stored[key], "current": current[key]}
    return {"status": "valid", "reason": "", "target_commit": stored["target_commit"],
            "base_commit": stored["base_commit"],
            "verification_receipt_id": getattr(review, "verification_receipt_id", None)}


def enforce_latest_review_receipt(db: Any, task: Any) -> dict[str, Any]:
    """Apply opt-in completion gate against the newest review record."""
    mode = receipt_mode()
    if mode == "off":
        return {"status": "disabled"}
    review = db.exec(
        select(TaskReview).where(TaskReview.task_id == task.id)
        .order_by(TaskReview.created_at.desc())
    ).first()
    if review is None or review.decision != "approve":
        result = {"status": "unbound", "reason": "latest_review_not_approved"}
    else:
        result = evaluate_review_receipt(task, review)
    if mode == "block" and result["status"] != "valid":
        raise HTTPException(status_code=422, detail={
            "code": "review.receipt_invalid",
            "message": "任务完成被 Commit-bound Review Receipt 门禁阻断",
            "receipt": result,
        })
    return result
