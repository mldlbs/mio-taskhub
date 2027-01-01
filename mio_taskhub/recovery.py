"""Read-only recovery planning for failed task dependency graphs.

This module deliberately proposes recovery work without mutating tasks, dependencies,
runs, or decomposition records. A future apply operation must validate a versioned
plan separately before changing the graph.
"""
from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Iterable

from mio_taskhub.dependency import dependency_satisfied, task_deps
from mio_taskhub.models import TaskStage, TaskState
from mio_taskhub.planner import detect_cycle


def _value(value) -> str:
    return str(getattr(value, "value", value))


def _is_completed(task) -> bool:
    return (
        _value(task.state) == TaskState.COMPLETED.value
        or _value(task.stage) == TaskStage.DONE.value
    )


def _is_cancelled(task) -> bool:
    return (
        _value(task.state) == TaskState.CANCELLED.value
        or _value(task.stage) == TaskStage.CANCELLED.value
    )


def _is_active(task) -> bool:
    return _value(task.state) in {TaskState.CLAIMED.value, TaskState.RUNNING.value}


def build_recovery_preview(tasks: Iterable, failed_task_id: str) -> dict:
    """Build a deterministic, non-mutating recovery preview for one failed task.

    The affected set is the transitive dependent closure of the failed task.
    Completed descendants are never silently scheduled again: they are marked
    for contract/output revalidation before reuse. Active runs are left untouched.
    """
    by_id = {task.id: task for task in tasks}
    root = by_id.get(failed_task_id)
    if root is None:
        raise KeyError(failed_task_id)
    if _value(root.state) != TaskState.FAILED.value:
        raise ValueError("recovery.root_not_failed")

    dependents: dict[str, list[str]] = {task_id: [] for task_id in by_id}
    for task in by_id.values():
        for dep_id in task_deps(task):
            if dep_id in by_id:
                dependents[dep_id].append(task.id)
    for children in dependents.values():
        children.sort()

    # BFS yields a stable shortest impact path for each reachable descendant.
    paths = {root.id: [root.id]}
    queue = deque([root.id])
    while queue:
        current = queue.popleft()
        for child_id in dependents.get(current, []):
            if child_id in paths:
                continue
            paths[child_id] = [*paths[current], child_id]
            queue.append(child_id)

    affected_ids = set(paths)
    graph = {
        task_id: [
            dep_id for dep_id in task_deps(by_id[task_id])
            if dep_id in affected_ids
        ]
        for task_id in affected_ids
    }
    cycle_path = detect_cycle(graph)
    missing_dependencies = sorted({
        dep_id
        for task_id in affected_ids
        for dep_id in task_deps(by_id[task_id])
        if dep_id not in by_id
    })

    affected = []
    for task_id in sorted(
        affected_ids - {root.id},
        key=lambda item: (len(paths[item]), item),
    ):
        task = by_id[task_id]
        if _is_completed(task):
            action = "revalidate_before_reuse"
        elif _is_cancelled(task):
            action = "exclude_cancelled"
        elif _is_active(task):
            action = "wait_for_active_run"
        else:
            action = "replan_before_resume"

        blocked_by = [
            dep_id for dep_id in task_deps(task)
            if dep_id in by_id and not dependency_satisfied(by_id[dep_id])
        ]
        missing = [dep_id for dep_id in task_deps(task) if dep_id not in by_id]
        affected.append({
            "id": task.id,
            "title": task.title,
            "state": _value(task.state),
            "stage": _value(task.stage),
            "depends_on": task_deps(task),
            "impact_path": paths[task_id],
            "blocked_by": blocked_by,
            "missing_dependencies": missing,
            "action": action,
        })

    completed_count = sum(item["action"] == "revalidate_before_reuse" for item in affected)
    active_count = sum(item["action"] == "wait_for_active_run" for item in affected)
    cancelled_count = sum(item["action"] == "exclude_cancelled" for item in affected)
    replan_count = sum(item["action"] == "replan_before_resume" for item in affected)

    hazards = []
    if cycle_path:
        hazards.append({"code": "dependency_cycle", "path": cycle_path})
    if missing_dependencies:
        hazards.append({
            "code": "missing_dependencies",
            "task_ids": sorted(
                task_id for task_id in affected_ids
                if any(dep_id not in by_id for dep_id in task_deps(by_id[task_id]))
            ),
            "dependency_ids": missing_dependencies,
        })

    if hazards:
        strategy = "stop_and_inspect"
    elif affected:
        strategy = "replan_affected_subgraph"
    else:
        strategy = "repair_failed_node"

    fingerprint_input = {
        "root": {
            "id": root.id,
            "state": _value(root.state),
            "stage": _value(root.stage),
            "attempt": int(root.attempt or 0),
            "max_retries": int(root.max_retries or 0),
        },
        "affected": [
            {
                "id": item["id"],
                "state": item["state"],
                "stage": item["stage"],
                "depends_on": item["depends_on"],
                "action": item["action"],
            }
            for item in affected
        ],
        "hazards": hazards,
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_input, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    return {
        "task_id": root.id,
        "strategy": strategy,
        "failure_classification": "unclassified",
        "retry_budget_exhausted": int(root.attempt or 0) >= int(root.max_retries or 0),
        "safe_to_resume": False,
        "mutates_state": False,
        "plan_fingerprint": fingerprint,
        "affected": affected,
        "hazards": hazards,
        "summary": {
            "affected": len(affected),
            "replan_required": replan_count,
            "completed_revalidation_required": completed_count,
            "active_runs_untouched": active_count,
            "cancelled_excluded": cancelled_count,
        },
    }
