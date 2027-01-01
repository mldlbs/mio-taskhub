"""Read-only API for failure-aware task graph recovery previews."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from mio_taskhub.db import get_session
from mio_taskhub.models import Task
from mio_taskhub.recovery import build_recovery_preview

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.get("/{task_id}/recovery-preview")
def preview_recovery(task_id: str, db: Session = Depends(get_session)):
    """Return the impacted downstream subgraph without changing task state."""
    if db.get(Task, task_id) is None:
        raise HTTPException(404, "task not found")
    tasks = db.exec(select(Task)).all()
    try:
        return build_recovery_preview(tasks, task_id)
    except ValueError as exc:
        if str(exc) == "recovery.root_not_failed":
            raise HTTPException(409, detail={
                "code": "recovery.root_not_failed",
                "message": "recovery preview requires a task in failed state",
                "task_id": task_id,
            }) from exc
        raise
