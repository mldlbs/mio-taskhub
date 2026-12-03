"""审批前查漏关卡的显式确认 / 异议闭环 / 快照查询 API（规格 §5.2–§5.5）。

关键约定：
  · `by` / `at` / `bound_sha` 三项证据由服务端注入，请求体里的同名字段一律忽略（AC-4）；
  · 没有 gap_review 的存量任务按全 UNCOVERED 处理，不豁免；
  · 内容 sha 漂移先回落 UNCOVERED 再返回 409，要求重新确认；
  · MIO_GAP_SELF_REVIEW=deny 时，审阅人 == 状态推进人的确认在关卡处不计入有效证据并留痕。
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlmodel import Session, select

from mio_taskhub.admin_guard import require_admin
from mio_taskhub.api.task_documents import (
    _actor_of,
    _doc_content_of,
    _flag_doc_statuses,
    _gap_ensure_review,
    _gap_gate_mode,
    _gap_merge_explicit,
    _gap_run_checks,
    _gap_snapshot_write,
    _gap_verdict,
)
from mio_taskhub.db import get_session
from mio_taskhub.events import emit_event
from mio_taskhub.models import Task

router = APIRouter(prefix="/tasks", tags=["approval-gap"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_gap(db, t, kind):
    """返回 (statuses, entry, gap_review)；缺载体时初始化但不落库。"""
    from mio_taskhub.approval_gap import compute_sha, ensure_gap_review
    statuses = copy.deepcopy(getattr(t, 'doc_statuses', None) or {})
    entry = statuses.get(kind) or {}
    raw = entry.get('gap_review')
    sha = compute_sha(_doc_content_of(t, kind))
    old_sha = (raw or {}).get('content_sha') if isinstance(raw, dict) else None
    gr = _gap_ensure_review(ensure_gap_review, statuses, kind, sha,
                            raw if isinstance(raw, dict) else None) or {}
    return statuses, entry, gr, old_sha, sha


def _persist(db, t, statuses, kind, entry, gr):
    entry['gap_review'] = gr
    statuses[kind] = entry
    t.doc_statuses = statuses
    db.add(t)
    _flag_doc_statuses(t)
    db.commit()


def _remaining(gr: dict) -> dict:
    items = gr.get('items') or {}
    return {
        'uncovered': [q for q, it in items.items()
                      if it.get('kind') == 'explicit' and it.get('state') == 'UNCOVERED'],
        'objected': [q for q, it in items.items() if it.get('state') == 'OBJECTED'],
    }


def _snapshot_payload_safe(db, t, kind, gr, items, actor, forced, snapshot_id=None):
    """兼容核心引擎 snapshot_payload 的若干签名演进；不吞掉真正的业务异常。"""
    from mio_taskhub.approval_gap import snapshot_payload
    tried = []
    forms = (
        ((db, t, kind), {}),
        ((db, t, kind, gr, items, 'manual', actor, forced),
         {'snapshot_id': snapshot_id}),
        ((db, t, kind, gr, items), {'trigger': 'manual', 'actor': actor,
                                    'forced': forced, 'snapshot_id': snapshot_id}),
        ((db, t, kind, gr), {'snapshot_id': snapshot_id}),
    )
    for args, kwargs in forms:
        try:
            payload = snapshot_payload(*args, **kwargs)
            if isinstance(payload, dict) and snapshot_id:
                payload['snapshot_id'] = snapshot_id   # 与落库快照 id 保持一致
            return payload
        except TypeError as e:
            tried.append(f'{type(e).__name__}: {e}')
    raise HTTPException(500, detail={'code': 'GAP_SNAPSHOT_PAYLOAD_SIGNATURE',
                                     'message': 'snapshot_payload 签名不匹配', 'tried': tried})


@router.post('/{task_id}/approval-gap/{kind}/confirm', dependencies=[Depends(require_admin)])
def confirm_gap_items(task_id: str, kind: str, body: dict, request: Request,
                      db: Session = Depends(get_session)):
    """逐条显式确认（CONFIRMED_CLEAN）或提出异议（OBJECTED）。"""
    from mio_taskhub.approval_gap import EXPLICIT_QIDS

    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    payload = body or {}
    items_in = payload.get('items')
    if not isinstance(items_in, list) or not items_in:
        raise HTTPException(422, 'items must be a non-empty list')

    statuses, entry, gr, old_sha, sha = _load_gap(db, t, kind)
    if old_sha and sha and old_sha != sha:
        emit_event(db, type='approval_gap_sha_drift_reset', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'old_sha': old_sha, 'new_sha': sha,
                            'reset_items': [q for q, it in (gr.get('items') or {}).items()
                                            if it.get('state') == 'UNCOVERED']})
        _persist(db, t, statuses, kind, entry, gr)
        raise HTTPException(409, detail={
            'code': 'GAP_SHA_DRIFT',
            'message': '文档内容已变更，之前的确认已作废；请基于当前内容重新确认',
            'kind': kind, 'bound_sha': old_sha, 'content_sha': sha,
        })

    actor = _actor_of(request)
    at = _now()
    current = dict(gr.get('items') or {})
    updated = []
    for raw in items_in:
        if not isinstance(raw, dict):
            raise HTTPException(400, 'each item must be an object')
        qid = str(raw.get('qid') or '')
        if qid not in EXPLICIT_QIDS:
            raise HTTPException(400, detail={
                'code': 'GAP_QID_INVALID',
                'message': f'qid {qid!r} 不是可显式确认项；hard/hint 类不可人工确认',
                'explicit_qids': list(EXPLICIT_QIDS),
            })
        verdict = str(raw.get('verdict') or '')
        if verdict not in ('CONFIRMED_CLEAN', 'OBJECTED'):
            raise HTTPException(400, "verdict must be 'CONFIRMED_CLEAN' or 'OBJECTED'")
        scope = str(raw.get('scope') or '').strip()
        if len(scope) < 4:
            raise HTTPException(400, 'scope is required and must be at least 4 chars')
        evidence = raw.get('evidence')
        objection = None
        if verdict == 'OBJECTED':
            obj = raw.get('objection')
            if not isinstance(obj, dict):
                raise HTTPException(422, detail={
                    'code': 'GAP_OBJECTION_INCOMPLETE',
                    'message': 'OBJECTED 时 objection 必填：issue_no/owner/due 缺一不可',
                })
            missing = [k for k in ('issue_no', 'owner', 'due')
                       if not str(obj.get(k) or '').strip()]
            if missing:
                raise HTTPException(422, detail={
                    'code': 'GAP_OBJECTION_INCOMPLETE',
                    'message': f'objection 缺字段：{", ".join(missing)}',
                    'missing': missing,
                })
            try:
                datetime.strptime(str(obj.get('due')), '%Y-%m-%d')
            except ValueError:
                raise HTTPException(422, detail={
                    'code': 'GAP_OBJECTION_INCOMPLETE',
                    'message': 'objection.due 必须是 ISO8601 date（YYYY-MM-DD）',
                })
            decision_ref = obj.get('decision_ref')
            if not decision_ref and not str(evidence or '').strip():
                raise HTTPException(422, detail={
                    'code': 'GAP_OBJECTION_INCOMPLETE',
                    'message': 'decision_ref 为空时必须在 evidence 注明依据',
                })
            objection = {
                'issue_no': str(obj.get('issue_no')).strip(),
                'decision_ref': decision_ref,
                'owner': str(obj.get('owner')).strip(),
                'due': str(obj.get('due')).strip(),
                'closed': False, 'closed_at': None, 'closed_by': None,
                'resolution': None,
            }
        # 服务端强制注入四项证据；客户端传的 by/at/bound_sha 一律不读。
        current[qid] = {
            'state': verdict, 'kind': 'explicit', 'machine_result': 'N/A',
            'by': actor, 'at': at, 'bound_sha': sha, 'scope': scope,
            'evidence': evidence, 'objection': objection,
        }
        updated.append(qid)

    gr['items'] = current
    gr['content_sha'] = sha
    self_review = (os.environ.get('MIO_GAP_SELF_REVIEW') or 'allow').strip().lower() in (
        'deny', '0', 'false', 'off')
    if self_review:
        emit_event(db, type='approval_gap_confirm_self_review_denied_candidate',
                   entity='task', entity_id=t.id,
                   payload={'kind': kind, 'qids': updated, 'by': actor,
                            'hint': 'MIO_GAP_SELF_REVIEW=deny：若审阅人 == 状态推进人，'
                                    '该确认在关卡处不计入有效证据'})
    emit_event(db, type='approval_gap_confirm', entity='task', entity_id=t.id,
               payload={'kind': kind, 'qids': updated, 'by': actor,
                        'content_sha': sha, 'note': payload.get('note')})
    _persist(db, t, statuses, kind, entry, gr)
    return {
        'task_id': t.id, 'kind': kind, 'content_sha': sha,
        'updated': updated, 'gap_review': gr, 'remaining': _remaining(gr),
        'self_review_policy': os.environ.get('MIO_GAP_SELF_REVIEW') or 'allow',
    }


@router.post('/{task_id}/approval-gap/{kind}/objection/{qid}/close',
             dependencies=[Depends(require_admin)])
def close_objection(task_id: str, kind: str, qid: str, body: dict, request: Request,
                    db: Session = Depends(get_session)):
    """闭环异议：关闭后 item 直接回 CONFIRMED_CLEAN（保留确认时的四项证据）。"""
    from mio_taskhub.approval_gap import derive_verdict

    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    resolution = str((body or {}).get('resolution') or '').strip()
    if not resolution:
        raise HTTPException(422, 'resolution is required')
    statuses, entry, gr, old_sha, sha = _load_gap(db, t, kind)
    if old_sha and sha and old_sha != sha:
        emit_event(db, type='approval_gap_sha_drift_reset', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'old_sha': old_sha, 'new_sha': sha,
                            'reset_items': [q for q, it in (gr.get('items') or {}).items()
                                            if it.get('state') == 'UNCOVERED']})
        _persist(db, t, statuses, kind, entry, gr)
        raise HTTPException(409, detail={
            'code': 'GAP_SHA_DRIFT',
            'message': '内容已漂移，异议项已回落 UNCOVERED，不能关闭；请重新确认',
            'kind': kind, 'qid': qid, 'bound_sha': old_sha, 'content_sha': sha,
        })
    items = dict(gr.get('items') or {})
    it = items.get(qid)
    if not it or it.get('state') != 'OBJECTED':
        raise HTTPException(409, detail={
            'code': 'GAP_OBJECTION_NOT_OPEN',
            'message': f'{qid} 当前不是 OBJECTED，无法关闭',
        })
    obj = dict(it.get('objection') or {})
    actor = _actor_of(request)
    obj.update({'closed': True, 'closed_by': actor, 'closed_at': _now(),
                'resolution': resolution})
    # 选择：闭环后直接回 CONFIRMED_CLEAN（规格 §5.3）；四项证据沿用 confirm 时注入的值。
    evidence = str(it.get('evidence') or '')
    it['state'] = 'CONFIRMED_CLEAN'
    it['objection'] = obj
    it['evidence'] = (evidence + '；' if evidence else '') + f'异议闭环：{resolution}'
    if not it.get('bound_sha'):
        it['bound_sha'] = sha
    if not it.get('by'):
        it['by'] = actor
    if not it.get('at'):
        it['at'] = _now()
    if not it.get('scope'):
        it['scope'] = f'异议 {obj.get("issue_no") or qid} 闭环'
    items[qid] = it
    gr['items'] = items
    gr['verdict'] = _gap_verdict(derive_verdict, items)
    emit_event(db, type='approval_gap_objection_closed', entity='task', entity_id=t.id,
               payload={'kind': kind, 'qid': qid, 'by': actor,
                        'issue_no': obj.get('issue_no'), 'resolution': resolution})
    _persist(db, t, statuses, kind, entry, gr)
    return {'task_id': t.id, 'kind': kind, 'qid': qid, 'gap_review': gr,
            'remaining': _remaining(gr)}


@router.get('/{task_id}/approval-gap/{kind}/snapshot')
def gap_snapshot(task_id: str, kind: str, request: Request, history: bool = Query(False),
                 limit: int = Query(20, ge=1, le=100),
                 db: Session = Depends(get_session)):
    """当前快照（直接调 snapshot_payload）或历史快照表列表。"""
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    if history:
        try:
            from mio_taskhub.models import ApprovalGapSnapshot
            rows = db.exec(
                select(ApprovalGapSnapshot)
                .where(ApprovalGapSnapshot.task_id == task_id,
                       ApprovalGapSnapshot.kind == kind)
                .order_by(ApprovalGapSnapshot.created_at.desc())
                .limit(limit)
            ).all()
        except Exception as e:
            emit_event(db, type='approval_gap_snapshot_failed', entity='task', entity_id=t.id,
                       payload={'kind': kind, 'reason': f'{type(e).__name__}: {str(e)[:200]}'})
            db.commit()
            raise HTTPException(500, detail={
                'code': 'GAP_SNAPSHOT_UNAVAILABLE', 'message': '快照表不可用',
                'reason': str(e)[:200]})
        out = []
        for r in rows:
            row = {k: getattr(r, k, None) for k in (
                'id', 'task_id', 'kind', 'content_sha', 'verdict',
                'trigger', 'actor', 'forced', 'created_at', 'items')}
            if isinstance(row.get('items'), str):
                with contextlib.suppress(Exception):
                    row['items'] = json.loads(row['items'])
            out.append(row)
        return {'task_id': task_id, 'kind': kind, 'history': out, 'limit': limit}

    statuses, entry, gr, old_sha, sha = _load_gap(db, t, kind)
    entry['gap_review'] = gr
    statuses[kind] = entry
    t.doc_statuses = statuses
    items = gr.get('items') or {}
    if len(items) < 29:
        from mio_taskhub.approval_gap import run_checks, set_gap_actor
        set_gap_actor(_actor_of(request))
        docs = {}
        from mio_taskhub.doc_paths import DOC_KINDS
        for k in DOC_KINDS:
            c = _doc_content_of(t, k)
            if c is not None:
                docs[k] = c
        fresh = _gap_run_checks(run_checks, db, t, kind, docs, gr, sha) or {}
        _gap_merge_explicit(gr, fresh)
        gr['items'] = fresh
    sid = _gap_snapshot_write(db, t, kind, gr, gr['items'], 'manual',
                              _actor_of(request), False, gr.get('verdict') or 'UNCOVERED')
    _flag_doc_statuses(t)
    db.commit()
    payload = _snapshot_payload_safe(db, t, kind, gr, gr['items'],
                                     _actor_of(request), False, snapshot_id=sid)
    return payload


@router.get('/{task_id}/approval-gap/summary')
def gap_summary(task_id: str, db: Session = Depends(get_session)):
    """跨 kind 汇总（DocPanel 顶部红点）。"""
    from mio_taskhub.approval_gap import derive_verdict, gate_mode

    t = db.get(Task, task_id)

    if not t:
        raise HTTPException(404, 'task not found')
    statuses = dict(getattr(t, 'doc_statuses', None) or {})
    mode = _gap_gate_mode(gate_mode, t) or 'block'
    out = []
    for kind, entry0 in statuses.items():
        if not isinstance(entry0, dict):
            continue
        gr = entry0.get('gap_review')
        if not isinstance(gr, dict):
            continue
        items = gr.get('items') or {}
        verdict = gr.get('verdict')
        if verdict not in ('CLEARED', 'UNCOVERED', 'OBJECTED', 'HARD_FAIL'):
            verdict = _gap_verdict(derive_verdict, items) if items else 'UNCOVERED'
        out.append({
            'kind': kind,
            'verdict': verdict,
            'uncovered_count': sum(1 for it in items.values()
                                   if it.get('kind') == 'explicit'
                                   and it.get('state') == 'UNCOVERED'),
            'objected_count': sum(1 for it in items.values()
                                  if it.get('state') == 'OBJECTED'),
            'hard_failed': sum(1 for it in items.values()
                               if it.get('kind') == 'hard'
                               and it.get('machine_result') in ('FAIL', 'ERROR')),
            'content_sha': gr.get('content_sha'),
            'readonly_allowed': verdict == 'CLEARED' or mode in ('off', 'warn'),
        })
    out.sort(key=lambda x: x['kind'])
    return {'task_id': task_id, 'mode': mode, 'items': out}
