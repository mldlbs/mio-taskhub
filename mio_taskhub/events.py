# mio_taskhub/events.py
"""统一事件日志：emit_event 写 Event 表（与业务同事务），broadcast_for_event 统一 WS 广播。

约定：写操作端点先 emit_event(db, ...) 拿到 Event 对象，随业务 db.commit()，
提交后调用 broadcast_for_event(event) 触发 WS 推送。
"""
from __future__ import annotations

import asyncio
import contextlib
import json

from fastapi import WebSocket
from sqlalchemy import event
from sqlmodel import Session

from mio_taskhub.models import Event


class WSManager:
    def __init__(self):
        self.active: set[WebSocket] = set()

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket):
        self.active.discard(ws)

    async def broadcast(self, message: dict):
        data = json.dumps(message)
        dead = set()
        for ws in list(self.active):
            try:
                await ws.send_text(data)
            except Exception:
                dead.add(ws)
        if dead:
            self.active -= dead


ws_manager = WSManager()

# entity → WS 消息 type
MESSAGE_TYPES = {
    "task": "task_update",
    "idea": "idea_update",
    "discussion": "discussion_update",
    "memory": "memory_update",
}


def emit_event(db: Session, type: str, entity: str = "", entity_id: str | None = "",
               run_id: str | None = "", payload: dict | None = None) -> Event:
    """构造并 db.add 一条事件（不 commit，与业务同事务提交）。返回 Event 对象（含自增 seq）。"""
    e = Event(
        type=type,
        entity=entity,
        entity_id=entity_id or "",
        run_id=run_id or "",
        payload=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
    )
    db.add(e)
    return e


def event_to_dict(e: Event) -> dict:
    return {
        "seq": e.id,
        "type": e.type,
        "entity": e.entity,
        "entity_id": e.entity_id,
        "run_id": e.run_id or "",
        "payload": json.loads(e.payload) if e.payload else None,
        "at": e.at.isoformat(),
    }


def broadcast_for_event(event: Event):
    """按 entity 映射 WS 消息类型并广播。异步隔离，异常静默。"""
    msg_type = MESSAGE_TYPES.get(event.entity, "event_update")
    with contextlib.suppress(Exception):
        asyncio.run(ws_manager.broadcast({"type": msg_type, "event": event_to_dict(event)}))


def broadcast_json(message: dict) -> None:
    """从任意线程安全地广播一条裸消息（用于非 Event 行驱动的场景，如更新状态）。

    与 broadcast_for_event 一致：asyncio.run 隔离事件循环；任何异常静默，
    广播失败绝不影响主流程。
    """
    try:
        asyncio.run(ws_manager.broadcast(message))
    except RuntimeError:
        # 已在事件循环中：改调度到当前循环（best-effort）。
        # 保留引用防 GC 中途回收（RUF006），完成后自动出表。
        try:
            loop = asyncio.get_event_loop()
            task = loop.create_task(ws_manager.broadcast(message))
            _fire_and_forget_tasks.add(task)
            task.add_done_callback(_fire_and_forget_tasks.discard)
        except Exception:
            pass
    except Exception:
        pass


_fire_and_forget_tasks: set = set()


# ── Auto-broadcast on commit ───────────────────────────────────────────

_pending_broadcasts: list = []


def _collect_event_for_broadcast(session, flush_context):
    """SQLAlchemy after_flush hook: collect Event objects for post-commit broadcast."""
    for obj in session.new:
        if isinstance(obj, Event):
            _pending_broadcasts.append(obj)


def _broadcast_after_commit(session):
    """SQLAlchemy after_commit hook: broadcast all collected events.

    防御性加固（c32a2145）：逐事件 try/except。广播发生在**事务已提交之后**，
    任何异常都不允许反向冒泡出 db.commit()（否则调用方会误判写入失败并重复提交）。
    """
    if not _pending_broadcasts:
        return
    events_to_send = list(_pending_broadcasts)
    _pending_broadcasts.clear()
    for ev in events_to_send:
        try:
            broadcast_for_event(ev)
        except Exception:
            import logging
            logging.getLogger("mio_taskhub.events").warning(
                "post-commit broadcast failed for event %s", getattr(ev, "id", "?"),
                exc_info=True,
            )


def install_broadcast_hooks(engine):
    """Register session hooks for auto-broadcast. Call once at startup."""
    from sqlalchemy.orm import Session as SASession
    event.listen(SASession, "after_flush", _collect_event_for_broadcast)
    event.listen(SASession, "after_commit", _broadcast_after_commit)
