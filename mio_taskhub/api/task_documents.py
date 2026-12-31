import contextlib
import copy
import json
import mimetypes
import os
import pathlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlmodel import Session, col, select

from mio_taskhub import path_guard
from mio_taskhub.admin_guard import require_admin
from mio_taskhub.atomic import atomic_write_text
from mio_taskhub.db import get_session
from mio_taskhub.doc_paths import DOC_KINDS, doc_path_of, existing_doc_kinds, merge_doc_paths, sync_legacy_fields
from mio_taskhub.events import emit_event
from mio_taskhub.models import Task

router = APIRouter(prefix="/tasks", tags=["tasks"])


# ── Helpers ─────────────────────────────────────────────────────────────────

def _resolve_doc_path(task, rel, kind, extra_roots=()):
    p = pathlib.Path(rel)
    if not p.is_absolute():
        base = (task.workspace or '').strip()
        if not base:
            return None, (f'任务未设置 workspace，且 {kind} 文档路径为相对路径「{rel}」，无法确定基准目录。'
                          f'请改用绝对路径，或在任务中填写 workspace 后重试。')
        p = pathlib.Path(base) / p
    target = p.resolve()
    # 2026-11-07 安全修复（P0-2）：绝对路径此前无任何收敛，可读任意文件（如含明文 apiKey 的
    # ~/.mio-intelligence/config.json）。现在要求落在 workspace 内，跨目录读取须是库里已知的
    # 任务 workspace（extra_roots）或显式登记的 MIO_TASKHUB_DOC_ROOTS。
    err = path_guard.doc_read_error(task.workspace, target, extra_roots=extra_roots)
    if err:
        return None, err
    return target, None


_WS_ROOTS_CACHE: dict[str, Any] = {"at": 0.0, "roots": []}
_WS_ROOTS_TTL = 60.0


def _known_workspace_roots(db) -> list:
    """库里所有任务登记过的 workspace（60s 缓存）。

    用途：老任务的文档常放在自己的工作区之外的兄弟项目目录，读取时把已知项目根
    加入放行集合，避免「一刀切」把正常文档面板打死。这些根来自数据库，不是请求方
    现填的路径，攻击面可控。
    """
    import time
    now = time.time()
    if now - _WS_ROOTS_CACHE["at"] < _WS_ROOTS_TTL:
        return _WS_ROOTS_CACHE["roots"]
    roots = []
    try:
        rows = db.exec(select(Task.workspace).where(col(Task.workspace).is_not(None))).all()
        seen = set()
        for raw_w in rows:
            w = (raw_w or "").strip()
            if not w or w in seen:
                continue
            seen.add(w)
            try:
                p = pathlib.Path(w).expanduser().resolve()
            except OSError:
                continue
            if path_guard.workspace_error(str(p)) is None:
                roots.append(p)
    except Exception:
        roots = []
    _WS_ROOTS_CACHE.update(at=now, roots=roots)
    return roots


def _read_content(p):
    if not p.exists():
        return None, False
    try:
        text = p.read_text(encoding='utf-8', errors='replace')
    except Exception as e:
        return f'读取失败：{p}\n{e}', False
    MAX = 200_000
    truncated = len(text) > MAX
    if truncated:
        text = text[:MAX]
    return text, truncated


def _is_binary(p, probe: int = 4096) -> bool:
    """粗略判定二进制：读取头部探测 NUL 字节。"""
    try:
        with open(p, 'rb') as f:
            return b'\x00' in f.read(probe)
    except OSError:
        return False


def _rel_dir(task, rel):
    """文档所在目录相对 workspace 的路径（根目录为 ''）。不在 workspace 内返回 None。

    供前端把 markdown 里的相对图片地址解析成 workspace 相对路径。
    """
    ws = (task.workspace or '').strip()
    if not ws:
        return None
    try:
        base = pathlib.Path(ws).resolve()
        p = pathlib.Path(rel)
        if not p.is_absolute():
            p = base / p
        rel_parent = p.resolve().parent.relative_to(base)
    except (ValueError, OSError):
        return None
    text = str(rel_parent).replace(os.sep, '/')
    return '' if text in ('.', '') else text


def discover_task_docs(workspace: str):
    if not workspace or not os.path.isdir(workspace):
        return []
    SKIP = {'node_modules', 'dist', 'build', '.venv', '.git', '.workbuddy',
            '.memory-backup', '__pycache__', '.idea', '.vscode'}
    # 工作区/临时目录后缀：arch-worktree、srm-web-udsp-arch-worktree 等一律跳过，
    # 否则同一份文档在多个 worktree 里同名重复，污染清单（2026-09-23 实测）。
    SKIP_SUFFIXES = ('-worktree', '.worktree', '-worktrees')
    DOC_PATTERNS = {
        'spec':    ['spec'],
        'plan':    ['plan'],
        'review':  ['review', '审查', '评审'],
        'requirement': ['requirement', 'req', '需求'],
        'test':    ['test-plan', 'test_plan', 'testing'],
        # research 须先于 architecture：'research' 含 'arch'，否则 'research-*.md' 会被 arch- 误判为 architecture
        'research':      ['research', 'spike', '预研', '调研'],
        'architecture': ['architecture', 'arch-', 'design-doc'],
        'readme':  ['readme'],
        'changelog': ['changelog', 'changes', 'release-notes'],
        'api':     ['api-doc', 'api_spec', 'openapi'],
        # ── 扩展文档类型（与 DOC_KINDS 保持一致，2026-09-17）──
        'decision':      ['decision', 'adr', '决策'],
        'risk':          ['risk', '风险', '隐患'],
        'setup':         ['setup', 'onboarding', '环境', '上手', 'quickstart'],
        'runbook':       ['runbook', 'ops', '运维', '部署', 'deploy'],
        'glossary':      ['glossary', '术语', '词表'],
        'userguide':     ['user-guide', 'userguide', '用户手册', '手册'],
        'retro':         ['retro', 'retrospective', '复盘', '回顾'],
        'milestone':     ['milestone', '里程碑', '发布计划', 'release-plan'],
        'data-model':    ['data-model', 'datamodel', '数据模型', 'schema', '表结构'],
        'security':      ['security', '安全'],
        'incident':      ['incident', '事故'],
        'troubleshooting': ['troubleshooting', 'troubleshoot', '故障', '排查', 'faq'],
    }
    out = []
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs
                   if d not in SKIP and not d.endswith(SKIP_SUFFIXES)]
        for f in files:
            low = f.lower()
            if not low.endswith('.md'):
                continue
            kind = None
            for k, keywords in DOC_PATTERNS.items():
                if any(kw in low for kw in keywords):
                    kind = k
                    break
            if kind is None:
                continue
            full = os.path.join(root, f)
            rel = os.path.relpath(full, workspace).replace(os.sep, '/')
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            out.append({'name': f, 'rel_path': rel, 'kind': kind, 'size': size,
                        'source': 'discovered', 'exists': True,
                        'dir': rel.rsplit('/', 1)[0] if '/' in rel else ''})
    out.sort(key=lambda x: (x['kind'], x['rel_path']))
    return out


# 清单排序优先级：doc_paths → deliverables → files → 自动发现
SOURCE_RANK = {'field': 0, 'deliverable': 1, 'file': 2, 'discovered': 3}


def _doc_fs_path(t, rel):
    """按 /doc、/file 的同一规则解析路径（不强制 workspace 约束）。返回 Path 或 None。

    相对路径按 workspace 解析；绝对路径原样使用；缺 workspace 且路径为相对时返回 None。
    """
    p = pathlib.Path(rel)
    if not p.is_absolute():
        ws = (t.workspace or '').strip()
        if not ws:
            return None
        p = pathlib.Path(ws) / p
    return p.resolve()


def _category_of(kind: str, source: str) -> str:
    """文档清单分区：doc=链内登记文档；deliverable=交付物；reference=其它参考文件。"""
    if source == 'deliverable':
        return 'deliverable'
    if source == 'field' and kind in DOC_KINDS:
        return 'doc'
    return 'reference'


def _rel_entry(t, rel, kind, source, dir_=None):
    """构造一条文档清单条目（doc_paths / deliverables / files 共用）。

    `exists` 与读取端规则一致；无法判定（缺 workspace 且路径为相对）时为 None。
    `status` 为该 kind 的生命周期状态（doc_statuses[kind]，形如 {state, at, note}）；
    无生命周期的 kind（如 deliverable/file）或未落状态时为 None。
    """
    p = _doc_fs_path(t, rel)
    exists = p.is_file() if p is not None else None
    size = 0
    if exists:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
    return {'name': os.path.basename(rel), 'rel_path': rel, 'kind': kind,
            'size': size, 'source': source, 'dir': dir_ or '', 'exists': exists,
            'category': _category_of(kind, source),
            'status': (getattr(t, 'doc_statuses', None) or {}).get(kind)}


def _slug(name):
    n = name.lower()
    if n.startswith('spec-') or n.startswith('plan-'):
        n = n[5:]
    if n.endswith('.md'):
        n = n[:-3]
    return n


def _tokens(s):
    return {tok for tok in re.split(r'[^a-z0-9]+', s.lower()) if len(tok) >= 2}


def _task_keys(t):
    keys = set()
    for kind in DOC_KINDS:
        p = doc_path_of(t, kind)
        if not p:
            continue
        keys |= _tokens(_slug(os.path.basename(p)))
    if t.title:
        keys |= _tokens(t.title)
    return keys


def _is_related(d, keys):
    return bool(_tokens(_slug(d['name'])) & keys)


# ── Endpoints ───────────────────────────────────────────────────────────────

@router.get('/{task_id}/doc')
def get_task_doc(task_id: str, kind: str = Query(...), run_id: str = Query(None),
                 agent: str = Query(None), db: Session = Depends(get_session)):
    """按 kind 读取任务文档正文。

    kind 支持全部 DOC_KINDS（spec/plan/requirement/test/architecture/api/readme/changelog）；
    spec/plan 走旧列或 doc_paths，其余走 doc_paths。

    传 `run_id`（来自 claim）时，本次读取会落一条 **Read Evidence**（绑定该 run，
    含内容指纹）；submit_result 成功路径会校验 required reads 是否齐备。详见
    mio_taskhub/read_evidence.py。
    """
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    if kind not in DOC_KINDS:
        raise HTTPException(400, f'kind must be one of: {", ".join(DOC_KINDS)}')
    rel = doc_path_of(t, kind)
    if not rel:
        raise HTTPException(404, f'task has no {kind} document')
    p, err = _resolve_doc_path(t, rel, kind, extra_roots=_known_workspace_roots(db))
    if err:
        # 越界属策略拒绝（400）；其余（未设 workspace 等）保持软提示行为，前端原样展示。
        if err.startswith(path_guard.OUT_OF_SCOPE_PREFIX):
            raise HTTPException(400, detail={"code": "doc.path_out_of_scope", "message": err})
        return {'kind': kind, 'path': rel, 'content': err, 'truncated': False, 'missing': True,
                'status': (getattr(t, 'doc_statuses', None) or {}).get(kind)}
    text, truncated = _read_content(p)
    resp = {'kind': kind, 'path': rel,
            'content': (text if text is not None else f'文件不存在：{p}'),
            'truncated': truncated, 'missing': text is None,
            'status': (getattr(t, 'doc_statuses', None) or {}).get(kind)}
    if run_id and text is not None:
        from mio_taskhub.read_evidence import record_read
        resp['read_evidence'] = record_read(db, t, kind, run_id, agent or "")
    return resp


@router.get('/{task_id}/documents')
def list_task_documents(task_id: str, db: Session = Depends(get_session)):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    ws = (t.workspace or '').strip()
    docs = []
    seen = set()

    for kind in existing_doc_kinds(t):
        rel = doc_path_of(t, kind)
        if not rel or rel in seen:
            continue
        seen.add(rel)
        docs.append(_rel_entry(t, rel, kind, 'field', _rel_dir(t, rel)))

    # 交付物与相关文件也纳入清单（此前游离在文档体系外）
    for source, paths in (('deliverable', t.deliverables), ('file', t.files)):
        for raw_rel in (paths or []):
            rel = (raw_rel or '').strip()
            if not rel or rel in seen:
                continue
            seen.add(rel)
            docs.append(_rel_entry(t, rel, source, source, _rel_dir(t, rel)))

    keys = _task_keys(t)
    for d in discover_task_docs(ws):
        if d['rel_path'] in seen:
            continue
        if not keys or not _is_related(d, keys):
            continue
        d['related'] = True
        # 注意：扫描发现的文档**不挂生命周期状态**。doc_statuses 是「该 kind 登记
        # 的那一份文档」的状态，而扫描结果的 kind 只是文件名的启发式归类，同一
        # 任务里常有十几份文件都被判成 requirement —— 给它们套同一状态会显示成
        # 一排假「草稿」徽标（2026-09-18 实测 14/14 误标）。
        docs.append(d)

    # 统一响应形状：发现的文档没有 status/category 键，补齐（而不是缺字段），
    # 让 /documents 的每条条目 schema 一致。
    for d in docs:
        d.setdefault('status', None)
        d.setdefault('category', _category_of(d.get('kind', ''), d.get('source', '')))

    docs.sort(key=lambda x: (SOURCE_RANK.get(x['source'], 9), x['kind'], x.get('rel_path', '')))
    counts = {'doc': 0, 'deliverable': 0, 'reference': 0}
    for d in docs:
        counts[d['category']] = counts.get(d['category'], 0) + 1
    return {'workspace': ws, 'documents': docs, 'counts': counts}


def _workspace_base(t):
    """返回 workspace 的绝对基准目录。返回 (base, error)。"""
    ws = (t.workspace or '').strip()
    if not ws:
        return None, 'task has no workspace'
    return pathlib.Path(ws).resolve(), None


def _resolve_within_workspace(base, path):
    """把路径解析为 base 内的目标（**不要求文件已存在**）。返回 (target, rel, error)。

    rel 是相对 workspace 的 POSIX 路径，用于写回 doc_paths。
    """
    p = pathlib.Path(path)
    target = (p if p.is_absolute() else base / p).resolve()
    try:
        rel = target.relative_to(base)
    except ValueError:
        return None, None, 'invalid path: escape workspace'
    rel_posix = str(rel).replace(os.sep, '/')
    # 2026-11-07：workspace 是调用方可声明的，仅「在 workspace 内」不足以约束。
    # /file、/raw、/doc 三条通道都必须挡点目录/点文件（.env、.git/config、.npmrc）。
    for part in pathlib.Path(rel_posix).parts:
        if part.startswith('.') and part not in ('.', '..'):
            return None, None, f'invalid path: 禁止访问点目录/点文件（{part}）'
    return target, rel_posix, None


def _resolve_workspace_file(t, path):
    """把请求路径解析为 workspace 内**已存在**的文件。返回 (target, error)。"""
    base, err = _workspace_base(t)
    if err:
        return None, err
    target, _rel, err = _resolve_within_workspace(base, path)
    if err:
        return None, err
    if not target.is_file():
        return None, f'file not found: {target}'
    return target, None


def _file_error_status(err: str) -> int:
    return 404 if err.startswith('file not found') else 400


@router.get('/{task_id}/file')
def get_task_file(task_id: str, path: str = Query(...), db: Session = Depends(get_session)):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    target, err = _resolve_workspace_file(t, path)
    if err:
        raise HTTPException(_file_error_status(err), err)
    try:
        size = target.stat().st_size
    except OSError:
        size = 0
    if _is_binary(target):
        return {'path': path, 'content': None, 'binary': True, 'size': size,
                'hint': '二进制文件，无法按文本读取；请改用 /tasks/{id}/raw?path=... 取原始内容'}
    text, truncated = _read_content(target)
    return {'path': path, 'content': text, 'truncated': truncated, 'size': size}


@router.get('/{task_id}/raw')
def get_task_raw_file(task_id: str, path: str = Query(...), db: Session = Depends(get_session)):
    """原样返回 workspace 内的文件（二进制安全）。

    供文档内嵌资源（图片等）引用；同样受 workspace 逃逸防护约束。
    """
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    target, err = _resolve_workspace_file(t, path)
    if err:
        raise HTTPException(_file_error_status(err), err)
    media, _ = mimetypes.guess_type(str(target))
    return FileResponse(target, media_type=media or 'application/octet-stream')


# 单次写入的正文长度上限（字符）
MAX_WRITE_CHARS = 1_000_000


@router.put('/{task_id}/doc')
def write_task_doc(task_id: str, body: dict, kind: str = Query(...),  # noqa: C901
                   db: Session = Depends(get_session)):
    """写入（或追加）任务文档内容，并登记到 doc_paths。

    body 字段：

    - `content`（str，必填）文档正文
    - `path`（str，可选）相对 workspace 的路径；缺省沿用该 kind 已登记路径，
      再缺省则写到 `docs/<kind>.md`
    - `mode`（str，可选）`overwrite`（默认，整篇替换）或 `append`（追加到末尾）
    - `overwrite`（bool，可选）仅 `overwrite` 模式下生效：传 `false` 且文件已存在时返回 409

    `append` 语义：文件不存在则新建；已存在则读回后拼接（原文不以换行结尾会补一个换行）。
    只能写 workspace 内的路径（逃逸返回 400）；长度为**最终**正文长度，超上限 413。
    """
    if kind not in DOC_KINDS:
        raise HTTPException(400, f'kind must be one of: {", ".join(DOC_KINDS)}')
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    base, err = _workspace_base(t)
    if err:
        raise HTTPException(400, err)

    payload = body or {}
    mode = str(payload.get('mode') or 'overwrite').strip().lower()
    if mode not in ('overwrite', 'append'):
        raise HTTPException(422, "mode must be 'overwrite' or 'append'")

    content = payload.get('content')
    if not isinstance(content, str):
        raise HTTPException(422, 'content is required' if content is None else 'content must be a string')

    rel = (payload.get('path') or '').strip() or doc_path_of(t, kind)
    if not rel:
        from mio_taskhub.doc_chain import task_doc_path
        rel = task_doc_path(t.id or "", kind)
    target, rel_norm, err = _resolve_within_workspace(base, rel)
    if err:
        raise HTTPException(400, err)

    # 2026-11-07 安全修复（P0-3）：workspace 可被 PATCH 成任意目录，配合任意路径写 = 任意文件
    # 写入（曾可写 ~/.ssh/authorized_keys 做持久化）。限制为文档类后缀且禁止点目录。
    err = path_guard.doc_write_error(target, rel_norm)
    if err:
        raise HTTPException(400, err)

    existed = target.is_file()
    if existed and mode == 'overwrite' and payload.get('overwrite') is False:
        raise HTTPException(409, f'file already exists: {rel_norm}')

    # P0#1：改写前读回原文，用于「已批准文档被改写」的指纹对比与状态回退留痕。
    before_text = None
    if existed:
        try:
            before_text = target.read_text(encoding='utf-8', errors='replace')
        except OSError as e:
            raise HTTPException(500, f'read failed: {e}') from e

    final = content
    if mode == 'append' and existed:
        if _is_binary(target):
            raise HTTPException(422, f'cannot append to a binary file: {rel_norm}')
        prev = before_text
        # 原文不以换行结尾时补一个，避免与追加内容粘在一行
        sep = '' if (not prev or prev.endswith('\n')) else '\n'
        final = prev + sep + content

    if len(final) > MAX_WRITE_CHARS:
        raise HTTPException(413, f'content too large: {len(final)} > {MAX_WRITE_CHARS} chars')

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, final)
    except OSError as e:
        raise HTTPException(500, f'write failed: {e}') from e

    # P0#1：已批准/已流转文档改写后状态自动回退，避免「内容变了仍是 approved」。
    state_reset = _reset_status_on_rewrite(t, kind, before_text, final, rel_norm)

    t.doc_paths = merge_doc_paths(t.doc_paths, {kind: rel_norm})
    sync_legacy_fields(t, kind, doc_path_of(t, kind))
    _auto_init_doc_status(t, kind)
    db.add(t)
    size = len(final.encode('utf-8'))
    emit_event(db, type='task_doc_written', entity='task', entity_id=t.id,
               payload={'kind': kind, 'path': rel_norm, 'created': not existed,
                        'size': size, 'mode': mode})
    if state_reset:
        emit_event(db, type='task_doc_rewrite', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'path': rel_norm,
                            'from_state': state_reset['from'],
                            'to_state': state_reset['to'],
                            'before_sha256': state_reset['before_sha256'],
                            'after_sha256': state_reset['after_sha256']})

    # D11：写入时级联重查跨文档 D 编号。写入不阻断（改文档是修订过程），
    # 但漂移要留痕；下一轮任何状态推进都会强制拦住错位（见 set_doc_status）。
    decision_drift = None
    if kind in ('requirement', 'spec', 'api', 'decision'):
        from mio_taskhub.doc_quality import check_decision_consistency
        _cmp = {}
        for _k in ('requirement', 'spec', 'api', 'decision'):
            _c = _doc_content_of(t, _k)
            if _c is not None:
                _cmp[_k] = _c
        decision_drift = check_decision_consistency(_cmp)
        if decision_drift['errors']:
            emit_event(db, type='task_doc_decision_drift', entity='task', entity_id=t.id,
                       payload={'kind': kind, 'path': rel_norm,
                                'errors': decision_drift['errors']})
    db.commit()
    return {'kind': kind, 'path': rel_norm, 'created': not existed,
            'mode': mode, 'size': size,
            'status': (getattr(t, 'doc_statuses', None) or {}).get(kind),
            'state_reset': state_reset,
            'decision_drift': decision_drift,
            'quality': _quality_for(t, kind)}


def _scaffold_one_kind(t: Task, kind: str, base, overwrite: bool):
    """生成一份文档骨架，返回 ('skipped'|'created', detail_dict)。"""
    from mio_taskhub.doc_chain import chain_path_of, render_chain
    rel = chain_path_of(kind, dict(t.doc_paths or {}), task_id=t.id)
    target, rel_norm, rerr = _resolve_within_workspace(base, rel)
    if rerr:
        raise HTTPException(400, rerr)
    if target.is_file() and not overwrite:
        return 'skipped', {'kind': kind, 'path': rel_norm, 'reason': 'exists'}
    # P0#1：overwrite=true 重置已批准文档时同样要回退状态并留痕。
    before_text = None
    if target.is_file():
        try:
            before_text = target.read_text(encoding='utf-8', errors='replace')
        except OSError:
            before_text = None
    content = render_chain(kind, dict(t.doc_paths or {}), task_id=t.id)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, content)
    except OSError as e:
        raise HTTPException(500, f'write failed ({kind}): {e}') from e
    reset = _reset_status_on_rewrite(t, kind, before_text, content, rel_norm)
    t.doc_paths = merge_doc_paths(t.doc_paths, {kind: rel_norm})
    sync_legacy_fields(t, kind, doc_path_of(t, kind))
    return 'created', {'kind': kind, 'path': rel_norm, 'reset': reset}


@router.post('/{task_id}/docs/scaffold')
def scaffold_doc_chain(task_id: str, body: dict | None = None, db: Session = Depends(get_session)):
    """按「软件项目文档链（七件套）」一次性生成文档骨架。

    需求规格→架构设计→模块 Spec→状态模型→接口契约→测试验收→部署运维，
    每份带章节骨架与上下游追溯链接（mio_taskhub/doc_chain.py）。

    body 字段（均可省）：
    - `kinds`（list[str]，可选）只生成链内子集，默认全部 7 份
    - `overwrite`（bool，可选，默认 false）：已存在的文件**永不覆盖**；
      仅登记路径。传 true 时才重置为模板（慎用）。

    返回 `created` / `skipped`（含 reason）与登记后的 `doc_paths`。
    需要任务已设置 workspace。
    """
    from mio_taskhub.doc_chain import DOC_CHAIN
    payload = body or {}
    kinds = payload.get('kinds') or list(DOC_CHAIN)
    if not isinstance(kinds, list) or not kinds:
        raise HTTPException(422, 'kinds must be a non-empty list')
    bad = [k for k in kinds if k not in DOC_CHAIN]
    if bad:
        raise HTTPException(422, f'kinds outside doc chain {list(DOC_CHAIN)}: {bad}')
    overwrite = bool(payload.get('overwrite'))

    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    base, err = _workspace_base(t)
    if err:
        raise HTTPException(400, err)

    created, skipped, state_resets = [], [], []
    for kind in kinds:  # 按链路顺序生成，保证上下游链接路径稳定
        status, detail = _scaffold_one_kind(t, kind, base, overwrite)
        if status == 'skipped':
            skipped.append(detail)
        else:
            created.append(detail)
            if detail.get('reset'):
                state_resets.append({'kind': kind, **detail['reset']})

    if created or overwrite:
        db.add(t)
        for c in created:
            _auto_init_doc_status(t, c['kind'])
        emit_event(db, type='task_doc_scaffolded', entity='task', entity_id=t.id,
                   payload={'created': [c['kind'] for c in created],
                            'skipped': [s['kind'] for s in skipped]})
        for sr in state_resets:
            emit_event(db, type='task_doc_rewrite', entity='task', entity_id=t.id,
                       payload={'kind': sr['kind'], 'path': sr['path'],
                                'from_state': sr['from'], 'to_state': sr['to'],
                                'before_sha256': sr['before_sha256'],
                                'after_sha256': sr['after_sha256']})
    db.commit()
    return {'chain': list(DOC_CHAIN),
            'created': [{k: v for k, v in c.items() if k != 'reset'} for c in created],
            'skipped': skipped, 'state_resets': state_resets,
            'doc_paths': dict(t.doc_paths or {})}


def _auto_init_doc_status(t: Task, kind: str):
    """文档首次落位时自动置初始状态（有生命周期的 kind）。"""
    from mio_taskhub.doc_lifecycle import initial_state_of
    init = initial_state_of(kind)
    if init is None:
        return
    statuses = dict(getattr(t, 'doc_statuses', None) or {})
    if kind not in statuses:
        statuses[kind] = {'state': init, 'at': datetime.now(timezone.utc).isoformat(), 'note': 'auto'}
        t.doc_statuses = statuses


def _reset_status_on_rewrite(t: Task, kind: str, before_text, after_text,
                             rel_norm: str):
    """已流转（非初始态）文档被改写时把状态打回初始态（P0#1，2026-12-02）。

    缺陷：approved / accepted / released 等状态的文档，过去任何人都能直接 PUT
    覆写正文，状态却仍停在「已批准」——DB 说批准过，文件内容已是另一份，审计口径
    分叉。这里自动回退到初始态，逼调用方重新走质量门与审批链；不额外要求 admin，
    以免挡住 agent 正常修订文档。

    内容指纹相同视为幂等写入（重复 PUT 不该把状态打回），不回退。
    返回 {'from','to','before_sha256','after_sha256','path'} 或 None。
    """
    from hashlib import sha256

    from mio_taskhub.doc_lifecycle import INITIAL_STATE

    init = INITIAL_STATE.get(kind)
    if init is None or before_text is None:
        return None
    statuses = dict(getattr(t, 'doc_statuses', None) or {})
    cur = (statuses.get(kind) or {}).get('state')
    if not cur or cur == init:
        return None
    before_sha = sha256(before_text.encode('utf-8', errors='replace')).hexdigest()
    after_sha = sha256(after_text.encode('utf-8', errors='replace')).hexdigest()
    if before_sha == after_sha:
        return None
    statuses[kind] = {
        'state': init,
        'at': datetime.now(timezone.utc).isoformat(),
        'note': f'正文改写自动回退（原状态 {cur}）',
    }
    t.doc_statuses = statuses
    return {'from': cur, 'to': init, 'before_sha256': before_sha,
            'after_sha256': after_sha, 'path': rel_norm}


def _doc_target(t: Task, kind: str):
    """返回 (workspace_base, target_path 或 None)。供自动维护文档元信息复用。"""
    base, err = _workspace_base(t)
    if err:
        return base, None
    rel = doc_path_of(t, kind)
    if not rel:
        return base, None
    target, _, rerr = _resolve_within_workspace(base, rel)
    if rerr:
        return base, None
    return base, target


def _quality_for(t: Task, kind: str):
    """某 kind 的质量报告（无质量规格的 kind 返回 None）。"""
    from mio_taskhub.doc_quality import QUALITY_SPEC, check_content
    if kind not in QUALITY_SPEC:
        return None
    base, err = _workspace_base(t)
    if err:
        return check_content(kind, None)
    rel = doc_path_of(t, kind)
    if not rel:
        return None
    target, _, rerr = _resolve_within_workspace(base, rel)
    if rerr:
        return check_content(kind, None)
    return check_content(kind,
                         target.read_text(encoding='utf-8', errors='replace') if target.is_file() else None,
                         base)


def _doc_content_of(t: Task, kind: str):
    """读某 kind 的文档正文；未登记 / 文件不存在 / 读失败都返回 None。"""
    _, target = _doc_target(t, kind)
    if target is None or not target.is_file():
        return None
    with contextlib.suppress(OSError):
        return target.read_text(encoding='utf-8', errors='replace')
    return None


def _validate_status_transition(t: Task, kind: str, state: str, task_id: str):
    """校验 doc 状态转移；返回 (statuses, cur)，错误信息保持人话化。"""
    from mio_taskhub.doc_lifecycle import allowed_next, validate_transition
    statuses = dict(getattr(t, 'doc_statuses', None) or {})
    cur = (statuses.get(kind) or {}).get('state')
    if cur is None and not doc_path_of(t, kind):
        raise HTTPException(422, f"task has no '{kind}' document; write it first (PUT /doc or scaffold)")
    err = validate_transition(kind, cur, state)
    if err:
        legal = allowed_next(kind, cur) if cur else []
        raise HTTPException(422, f"{err}. 你要做的是：从当前状态 "
                                 f"「{cur or '未设置'}」走合法转移"
                                 f"（下一步可选：{', '.join(legal) or '无，已是终态'}），"
                                 f"调 POST /api/v1/tasks/{task_id}/doc/{kind}/status")
    return statuses, cur


def _stamp_doc_info(t: Task, kind: str, state: str):
    """给文档「信息」段补最后更新/状态；返回 (原文, 原路径) 供失败回滚。"""
    try:
        from mio_taskhub.doc_chain import update_info_section
        _, target = _doc_target(t, kind)
        if target is None or not target.is_file():
            return None, None
        text = target.read_text(encoding='utf-8', errors='replace')
        new = update_info_section(text, state=state,
                                  bump_version=(state == 'approved'))
        if new == text:
            return None, None
        atomic_write_text(target, new)
        return text, target
    except OSError:
        return None, None


def _restore_doc_info(saved):
    """回滚 _stamp_doc_info 写回的元信息；文件已不在则忽略。"""
    orig_text, orig_target = saved
    if orig_text is not None and orig_target is not None:
        with contextlib.suppress(OSError):
            atomic_write_text(orig_target, orig_text)


def _quality_gate_check(db, t, kind, state, task_id, forced, qgate_off, restore):
    """质量门：非初始态 errors 必须为 0，且分数不低于 min_score_for。"""
    from mio_taskhub.doc_quality import GATED_TARGETS, min_score_for
    if state not in GATED_TARGETS or qgate_off:
        return None
    quality = _quality_for(t, kind)
    if not quality or forced:
        return quality
    blockers = list(quality['errors'])
    floor = min_score_for(kind)
    if floor and quality['score'] < floor:
        blockers.append(
            f"quality score {quality['score']} below required {floor} "
            f"for '{kind}' (fix warns or pass force=true)")
    if blockers:
        restore()
        raise HTTPException(422, detail={
            'message': f"quality gate: {kind} 结构未达标（{len(blockers)} 个阻断项）。"
                       "当前评分只检查结构合规（章节 / 表格行 / 模板残留 / 占位词），"
                       "不代表内容已验证。"
                       f"你要做的是：GET /api/v1/tasks/{task_id}/doc/quality?kind={kind} "
                       f"看问题清单，用 taskhub_write_document 修复（该 kind 结构分需≥{floor}）；"
                       "确要跳过带 force=true（会留痕）",
            'quality': quality})
    return quality


def _quality_force_audit(db, t, kind, state, cur, forced, quality):
    """force 绕过质量分必须留痕：谁在什么时候绕过了哪几条。"""
    from mio_taskhub.doc_quality import GATED_TARGETS, min_score_for
    if not forced or state not in GATED_TARGETS:
        return quality, []
    if quality is None:
        quality = _quality_for(t, kind)
    blockers = []
    if quality:
        blockers = list(quality['errors'])
        floor = min_score_for(kind)
        if floor and quality['score'] < floor:
            blockers.append(
                f"quality score {quality['score']} below required {floor} for '{kind}'")
    emit_event(db, type='task_doc_quality_forced', entity='task', entity_id=t.id,
               payload={'kind': kind, 'from': cur, 'to': state,
                        'blockers': blockers,
                        'score': quality and quality['score']})
    return quality, blockers


def _ratchet_gate(db, t, kind, state, forced, restore):
    """文档质量分 / 用例数等历史最好值只升不降（force 可绕过留痕）。"""
    from mio_taskhub.ratchet import applies as ratchet_applies
    if not ratchet_applies(state):
        return
    from mio_taskhub.ratchet import check_ratchet
    _, target = _doc_target(t, kind)
    content = (target.read_text(encoding='utf-8', errors='replace')
               if target is not None and target.is_file() else None)
    blocked, bumps = check_ratchet(db, t.id, kind, content)
    for bump in bumps:
        emit_event(db, type='task_ratchet_baseline', entity='task', entity_id=t.id,
                   payload=bump)
    db.commit()          # 先落库：部分指标抬高也应生效
    if blocked and not forced:
        restore()
        raise HTTPException(422, detail={
            'message': f"棘轮基线门控：{kind} 指标低于历史最好值，禁止推进"
                       f"（force=true 可绕过）",
            'ratchet': blocked,
            'hint': '把质量分/用例数补回基线以上；若确为有意下调，用 force=true 并留痕'})


def _decision_consistency_gate(t, kind, state, restore):
    """D-n 是任务内共享编号空间；事实冲突不受 force 影响。"""
    from mio_taskhub.doc_quality import GATED_TARGETS, check_decision_consistency
    if state not in GATED_TARGETS:
        return None
    docs = {}
    for k in ('requirement', 'spec', 'api', 'decision'):
        _, target = _doc_target(t, k)
        if target is not None and target.is_file():
            with contextlib.suppress(OSError):
                docs[k] = target.read_text(encoding='utf-8', errors='replace')
    check = check_decision_consistency(docs)
    if check['errors']:
        restore()
        raise HTTPException(422, detail={
            'message': '跨文档「待拍板决策」编号不一致：D-n 是任务内共享编号空间，'
                       'requirement 为权威源，其他文档不得重排或另起清单',
            'decision_consistency': check,
            'hint': '回读 requirement 的待拍板决策表，按同一编号与事项改写本任务其他文档；'
                    '确需新增决策先在 requirement 登记编号再回读。'
                    '此项为事实冲突，force=true 也不放行',
        })
    return check


def _traceability_gate(t, kind, state, qgate_off, forced, restore):
    """requirement 声明的 FR 必须在 test 文档有对应 TC。"""
    from mio_taskhub.doc_quality import GATED_TARGETS, traceability
    if kind != 'test' or state not in GATED_TARGETS or qgate_off or forced:
        return None
    check = traceability(_doc_content_of(t, 'requirement'), _doc_content_of(t, 'test'))
    if check['fr_total'] and check['fr_uncovered']:
        restore()
        missing = check['fr_uncovered']
        raise HTTPException(422, detail={
            'message': f"FR↔TC 追溯门：requirement 声明 {check['fr_total']} 个 FR，"
                       f"用例矩阵漏了 {len(missing)} 个（{', '.join(missing)}）。"
                       "单份文档结构达标不代表需求被测到",
            'traceability': check,
            'hint': '在 test 文档的「用例清单」表格补上覆盖这些 FR 的 TC-n；'
                    '确要跳过带 force=true（会留痕）',
        })
    return check


def _actor_of(request: Request) -> str:
    """服务端注入的留痕身份：管理面凭据存在 → admin，降级态 → user。

    不读 body：confirm/status 请求体里的 by/at/bound_sha 一律忽略（AC-4）。
    凭据值本身不入库，只记身份类别，避免 token 泄漏到事件表。
    """
    if request is None:
        return 'admin'
    hdr = request.headers
    if (hdr.get('x-taskhub-admin-token') or '').strip() or hdr.get('x-taskhub-admin') == '1':
        return 'admin'
    return 'user'


def _gap_sig_names(fn) -> list[str]:
    """核心引擎函数的位置参数名（用于兼容并行开发期间的两套调用契约）。"""
    import inspect
    try:
        return [p.name for p in inspect.signature(fn).parameters.values()
                if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return []


def _gap_ensure_review(fn, statuses, kind, sha, raw):
    names = _gap_sig_names(fn)
    if names and names[0] in ('statuses', 'doc_statuses', 'task', 't'):
        return fn(statuses, kind, sha)
    return fn(raw, sha)


def _gap_run_checks(fn, db, t, kind, docs, gr, sha):
    names = _gap_sig_names(fn)
    if len(names) >= 4 and 'sha' in names[3].lower():
        return fn(db, t, kind, sha, docs)
    if len(names) >= 4 and 'doc' in names[3].lower():
        return fn(db, t, kind, docs, gr)
    return fn(db, t, kind, docs, gr)


def _gap_verdict(fn, items):
    names = _gap_sig_names(fn)
    if names and 'review' in names[0].lower() and 'item' not in names[0].lower():
        return fn({'items': items})
    return fn(items)


def _gap_force_allowed(fn, items, verdict):
    return fn(verdict, items) if len(_gap_sig_names(fn)) >= 2 else fn(items)


def _gap_gate_mode(fn, t=None):
    return fn(t) if _gap_sig_names(fn) else fn()


def _flag_doc_statuses(t) -> None:
    """嵌套 JSON 原地改写必须显式打脏标记，否则 SQLAlchemy 会漏掉 UPDATE。"""
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(t, 'doc_statuses')


def _gap_merge_explicit(gr: dict, items: dict) -> dict:
    """核心 run_checks 只回 state/机器判定；显式确认的四项证据从载体回填。

    不回填会在下一轮把 CONFIRMED_CLEAN 误判成「证据不齐」而回落，导致确认永远失效。
    """
    stored = (gr or {}).get('items') or {}
    for qid, it in (items or {}).items():
        if it.get('kind') != 'explicit':
            continue
        prev = stored.get(qid) or {}
        for f in ('by', 'at', 'bound_sha', 'scope', 'objection'):
            if not it.get(f) and prev.get(f):
                it[f] = prev[f]
    return items


def _gap_snapshot_write(db, t, kind, gr, items, trigger, actor, forced, verdict):
    """落一条审批前查漏快照（§2.7）。返回 snapshot_id；模型缺失只留事件，不静默。"""
    sid = str(uuid.uuid4())
    try:
        from mio_taskhub.models import ApprovalGapSnapshot
        data = {
            'id': sid, 'task_id': t.id, 'kind': kind,
            'content_sha': gr.get('content_sha'), 'verdict': verdict,
            'items': items, 'trigger': trigger, 'actor': actor or '',
            'forced': bool(forced),
            'created_at': datetime.now(timezone.utc).isoformat(),
        }
        col = getattr(getattr(ApprovalGapSnapshot, '__table__', None), 'c', {}).get('items')
        if col is not None and 'JSON' not in str(getattr(col, 'type', '')).upper():
            data['items'] = json.dumps(items, ensure_ascii=False)
        row = ApprovalGapSnapshot()
        for k, v in data.items():
            if hasattr(ApprovalGapSnapshot, k):
                setattr(row, k, v)
        db.add(row)
    except Exception as e:
        emit_event(db, type='approval_gap_snapshot_failed', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'snapshot_id': sid,
                            'reason': f'{type(e).__name__}: {str(e)[:200]}'})
    return sid


def _classify_gap_items(items, qids, hard_qids, explicit_qids):
    """把 29 条机器判定拆成阻断/未覆盖/异议三组；硬 FAIL 不重复计入人的异议。"""
    blocking, uncovered, objected, objection_details = [], [], [], []
    for qid in qids:
        it = items.get(qid) or {}
        typ = it.get('kind') or ('hard' if qid in hard_qids
                                 else 'explicit' if qid in explicit_qids else 'hint')
        state_v = it.get('state') or 'UNCOVERED'
        machine = it.get('machine_result') or 'N/A'
        if typ == 'hard' and machine in ('FAIL', 'ERROR'):
            blocking.append({
                'qid': qid, 'type': 'hard', 'state': machine,
                'machine_result': machine,
                'g_ref': it.get('g_ref') or '', 'code_pos': it.get('code_pos') or '',
                'reason': it.get('reason') or '', 'hint': it.get('hint') or '',
                'evidence': it.get('evidence'),
                'fact_conflict': bool(it.get('fact_conflict') or qid in ('Q2.1', 'Q2.4')),
            })
        if typ == 'explicit' and state_v == 'UNCOVERED':
            uncovered.append(qid)
        if typ == 'explicit' and state_v == 'OBJECTED':
            objected.append(qid)
            objection_details.append({'qid': qid, **(it.get('objection') or {})})
    return blocking, uncovered, objected, objection_details


def _gap_disabled_env(mode: str, legacy: bool, legacy_env: bool) -> str | None:
    """关卡关闭/告警/存量豁免的环境变量标识；None 表示实际阻断。"""
    if mode == 'off':
        return 'MIO_PREAPPROVAL_GAP_GATE=off'
    if legacy and legacy_env:
        return 'MIO_PREAPPROVAL_GAP_LEGACY=1'
    if mode == 'warn':
        return 'MIO_PREAPPROVAL_GAP_GATE=warn'
    return None


def _preapproval_gap_gate(db, t, kind, state, forced, restore, body,
                          current_sha=None, *, trigger='status_advance', actor='admin') -> dict | None:
    """审批前查漏关卡（§3.1 第 9 步）：review 只快照，approved 才硬拦。

    所有 verdict != CLEARED 都落快照 + 事件；gate_mode()=off/warn、存量 legacy
    只告警不拦。绕过一律写 forced_by/at/reason 并发事件，绝不静默。
    """
    from mio_taskhub.approval_gap import (
        EXPLICIT_QIDS,
        HARD_QIDS,
        QIDS,
        compute_sha,
        derive_verdict,
        ensure_gap_review,
        force_allowed,
        gate_mode,
        run_checks,
        set_gap_actor,
    )
    if state not in ('review', 'approved'):
        return None

    payload = body or {}
    # 必须深拷贝：ensure_gap_review 会就地改嵌套 gap_review，若直接改 ORM 已加载的
    # 嵌套 dict，SQLAlchemy 的 JSON 列会误判「值没变」而不发 UPDATE（实测确认丢失）。
    statuses = copy.deepcopy(getattr(t, 'doc_statuses', None) or {})
    entry = statuses.get(kind) or {}
    raw_gap = entry.get('gap_review')
    legacy = not isinstance(raw_gap, dict) or not raw_gap
    # gate_mode 会按「是否已有 gap_review」判存量；必须在写入载体之前取值。
    mode = _gap_gate_mode(gate_mode, t) or 'block'
    sha = current_sha if current_sha is not None else compute_sha(_doc_content_of(t, kind))
    old_sha = (raw_gap or {}).get('content_sha') if isinstance(raw_gap, dict) else None

    gr = _gap_ensure_review(ensure_gap_review, statuses, kind, sha,
                            raw_gap if isinstance(raw_gap, dict) else None) or {}
    drifted = bool(old_sha and sha and old_sha != sha)
    if drifted:
        emit_event(db, type='approval_gap_sha_drift_reset', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'old_sha': old_sha, 'new_sha': sha,
                            'reset_items': [q for q, it in (gr.get('items') or {}).items()
                                            if (it.get('state') or '') == 'UNCOVERED']})
    # run_checks 从 t.doc_statuses 读已存确认；先把载体挂回去，首次/漂移后的初始化才可见。
    entry['gap_review'] = gr
    statuses[kind] = entry
    t.doc_statuses = statuses

    docs = {}
    for k in DOC_KINDS:
        c = _doc_content_of(t, k)
        if c is not None:
            docs[k] = c
    # 自审自批判定在核心 run_checks 内完成（读此处注入的当前推进人），留痕在 item.evidence。
    set_gap_actor(actor)
    items = _gap_run_checks(run_checks, db, t, kind, docs, gr, sha) or {}
    _gap_merge_explicit(gr, items)      # 核心只回机器判定，显式四项证据需从载体回填
    denied = [q for q, it in items.items() if it.get('self_review_denied')]
    if denied:
        emit_event(db, type='approval_gap_self_review_denied', entity='task',
                   entity_id=t.id, payload={'kind': kind, 'qids': denied, 'by': actor,
                                            'hint': 'MIO_GAP_SELF_REVIEW=deny，该确认不计入有效证据'})
    gr['items'] = items

    verdict = _gap_verdict(derive_verdict, items)
    allowed = _gap_force_allowed(force_allowed, items, verdict)
    gr['verdict'] = verdict
    gr['content_sha'] = sha
    gr['checked_at'] = datetime.now(timezone.utc).isoformat()

    # hard 项机器 FAIL 时 core 也标 OBJECTED，那是「硬门控失败」不是人的异议；
    # 只把显式异议列入 objected，避免计数重复与文案误导。
    blocking, uncovered, objected, objection_details = _classify_gap_items(
        items, QIDS, HARD_QIDS, EXPLICIT_QIDS)

    entry['gap_review'] = gr
    statuses[kind] = entry
    t.doc_statuses = statuses

    snapshot_id = _gap_snapshot_write(db, t, kind, gr, items, trigger, actor, forced, verdict)
    result = {
        'verdict': verdict, 'blocking': blocking, 'uncovered': uncovered,
        'objected': objected, 'snapshot_id': snapshot_id,
        'force_allowed': allowed, 'mode': mode,
    }

    legacy_env = (os.environ.get('MIO_PREAPPROVAL_GAP_LEGACY') or '').strip().lower() in (
        '1', 'true', 'yes', 'on')
    disabled_env = _gap_disabled_env(mode, legacy, legacy_env)
    if disabled_env:
        # 关闭/告警也落快照 + 事件（§6.2），响应带醒目告警，绝不静默。
        emit_event(db, type='task_doc_gate_disabled', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'env': disabled_env,
                            'verdict': verdict, 'snapshot_id': snapshot_id})
        _flag_doc_statuses(t)
        db.commit()
        return {**result, 'warning': f'审批前查漏关卡未阻断（{disabled_env}），verdict={verdict}'}

    if verdict != 'CLEARED':
        emit_event(db, type='approval_gap_blocked', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'verdict': verdict, 'uncovered': uncovered,
                            'objected': objected, 'blocking': blocking,
                            'snapshot_id': snapshot_id})
        hard_block = state == 'approved' and mode == 'block' and (not allowed or not forced)
        if hard_block:
            restore()
            _flag_doc_statuses(t)
            db.commit()          # 事件与快照必须与业务同事务落库后再抛 422
            reason = str(payload.get('force_reason') or payload.get('note') or '')
            message = (f"审批前查漏未通过：{len(uncovered)} 项未覆盖 / "
                       f"{len(objected)} 项有异议 / {len(blocking)} 项硬门控失败")
            if any(b.get('fact_conflict') for b in blocking):
                message += '；此项为事实冲突，force=true 也不放行'
            raise HTTPException(422, detail={
                'code': 'GAP_GATE_BLOCKED',
                'message': message,
                'gate': 'preapproval_gap', 'task_id': t.id, 'kind': kind,
                'target_state': state, 'content_sha': sha, 'verdict': verdict,
                'blocking': blocking, 'uncovered': uncovered, 'objected': objected,
                'objection_details': objection_details,
                'force_allowed': allowed, 'snapshot_id': snapshot_id,
                'hint': (reason or '逐条确认未覆盖项（POST /approval-gap/{kind}/confirm），'
                         '或确需跳过带 force=true 并写 force_reason（事实冲突不可绕）'),
            })
        if forced and allowed:
            reason = str(payload.get('force_reason') or payload.get('note') or 'force=true')
            gr['forced'] = True
            gr['forced_by'] = actor
            gr['forced_at'] = datetime.now(timezone.utc).isoformat()
            gr['forced_reason'] = reason
            entry['gap_review'] = gr
            statuses[kind] = entry
            t.doc_statuses = statuses
            result['forced'] = {'by': actor, 'reason': reason}
            emit_event(db, type='task_doc_gate_forced', entity='task', entity_id=t.id,
                       payload={'kind': kind,
                                'qids': uncovered + objected + [b['qid'] for b in blocking],
                                'by': actor, 'reason': reason})
        _flag_doc_statuses(t)
        db.commit()
        return result

    emit_event(db, type='approval_gap_cleared', entity='task', entity_id=t.id,
               payload={'kind': kind, 'content_sha': sha,
                        'items_confirmed': [q for q, it in items.items()
                                            if it.get('state') == 'CONFIRMED_CLEAN']})
    _flag_doc_statuses(t)
    db.commit()
    return result


def _commit_status(db, t, statuses, kind, state, cur, body, forced, quality):
    """落状态 + 内容指纹 + 审计事件；D18 的 pre-push 读证依赖此处指纹。"""
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    from hashlib import sha256 as _sha256
    text = _doc_content_of(t, kind)
    content_sha = (_sha256(text.encode('utf-8')).hexdigest()
                   if text is not None else None)
    note = (body or {}).get('note') or ''
    # 关卡可能已把 gap_review 写进 t.doc_statuses 的新字典；调用方持有的 statuses
    # 是旧引用，必须先同步，否则这一步会把三态载体整体覆盖掉（AC-16）。
    live = getattr(t, 'doc_statuses', None)
    if isinstance(live, dict) and live is not statuses:
        statuses.clear()
        statuses.update(copy.deepcopy(live))
    entry = {'state': state, 'at': _dt.now(_tz.utc).isoformat(),
             'note': note, 'forced': forced or None,
             'quality_score': quality and quality['score'],
             'content_sha': content_sha}
    # 审批前查漏的三态载体必须随状态一起落库（不能在这一步被整体覆盖丢掉）
    prev = statuses.get(kind) or {}
    if isinstance(prev.get('gap_review'), dict):
        entry['gap_review'] = prev['gap_review']
    statuses[kind] = entry
    t.doc_statuses = statuses
    db.add(t)
    emit_event(db, type='task_doc_status', entity='task', entity_id=t.id,
               payload={'kind': kind, 'from': cur, 'to': state,
                        'note': note, 'forced': forced or None,
                        'quality_score': quality and quality['score']})
    _flag_doc_statuses(t)
    db.commit()


def _auto_extract_review_points(db, t, kind, state):
    """推进到 review 时自动铺评审点；提取失败只留事件，不拖垮状态推进。"""
    if state != 'review' or kind not in ('requirement', 'spec', 'api', 'decision'):
        return None
    try:
        from mio_taskhub.api.review_meetings import extract_points
        result = extract_points(
            {'task_id': t.id, 'kinds': [kind], 'include_llm': False}, db)
        return {'points': len(result.get('points') or []),
                'skipped': result.get('skipped', 0)}
    except Exception as e:
        db.rollback()
        err_text = f'{type(e).__name__}: {str(e)[:200]}'
        with contextlib.suppress(Exception):
            emit_event(db, type='review_auto_extract_failed', entity='task',
                       entity_id=t.id, payload={'kind': kind, 'error': err_text})
            db.commit()
        return {'error': err_text}


@router.post('/{task_id}/doc/{kind}/status', dependencies=[Depends(require_admin)])
def set_doc_status(task_id: str, kind: str, body: dict, request: Request,
                   db: Session = Depends(get_session)):
    """推进文档生命周期状态（doc_lifecycle.py 状态机，严格向前，不允许回退）。

    body：`state`（必填）+ `note`（可选，如 ADR superseded 的替代编号）。
    未落初始状态时自动先落初始状态再校验转移。

    F-004：文档生命周期推进到 review/approved 是验收动作，不是执行动作；
    执行任务的 agent 不得自助完成。该端点在 MCP 侧已列为 destructive 默认拒绝，
    REST 直连此前没有门，现挂整体端点级 `require_admin`。
    """
    from mio_taskhub.doc_lifecycle import lifecycle_of
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    lc = lifecycle_of(kind)
    if not lc:
        raise HTTPException(400, f"kind '{kind}' has no document lifecycle")
    state = (body or {}).get('state')
    if not state:
        raise HTTPException(422, 'state is required')
    statuses, cur = _validate_status_transition(t, kind, state, task_id)

    # 元信息由机器兜底；门控拒绝时必须回滚，否则 DB 与文件状态分叉。
    _saved_info = _stamp_doc_info(t, kind, state)

    def _restore_info():
        _restore_doc_info(_saved_info)

    forced = bool((body or {}).get('force'))
    qgate_off = (os.environ.get('MIO_DOC_QUALITY_GATE') or '').strip().lower() == '0'
    if qgate_off:
        emit_event(db, type='task_doc_gate_disabled', entity='task', entity_id=t.id,
                   payload={'kind': kind, 'from': cur, 'to': state,
                            'env': 'MIO_DOC_QUALITY_GATE=0'})
    quality = _quality_gate_check(db, t, kind, state, task_id, forced, qgate_off, _restore_info)
    quality, forced_blockers = _quality_force_audit(db, t, kind, state, cur, forced, quality)

    _ratchet_gate(db, t, kind, state, forced, _restore_info)

    decision_check = _decision_consistency_gate(t, kind, state, _restore_info)

    trace_check = _traceability_gate(t, kind, state, qgate_off, forced, _restore_info)

    # 审批前查漏关卡（§3.1 第 9 步）：review 只落快照，approved 才可能硬拦。
    gap_gate = _preapproval_gap_gate(db, t, kind, state, forced, _restore_info, body,
                                     trigger='status_advance', actor=_actor_of(request))

    _commit_status(db, t, statuses, kind, state, cur, body, forced, quality)

    review_extract = _auto_extract_review_points(db, t, kind, state)

    return {'kind': kind, 'status': statuses[kind], 'doc_paths': dict(t.doc_paths or {}),
            'quality': quality, 'review_extract': review_extract,
            'decision_consistency': decision_check,
            'traceability': trace_check,
            'gap_gate': gap_gate,
            'gate_bypassed': {
                'env_quality_gate_off': qgate_off,
                'forced': forced,
                'forced_blockers': forced_blockers,
            }}


@router.get('/{task_id}/ratchet')
def get_ratchet(task_id: str, db: Session = Depends(get_session)):
    """任务级棘轮基线：各 kind/指标的**历史最好值**（只升不降）。"""
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    from mio_taskhub.ratchet import enabled, list_baselines
    return {'task_id': task_id, 'enabled': enabled(),
            'baselines': list_baselines(db, task_id)}


@router.get('/{task_id}/doc/statuses')
def list_doc_statuses(task_id: str, db: Session = Depends(get_session)):
    """文档生命周期状态总览：各 kind 当前状态 + 合法后继。"""
    from mio_taskhub.doc_lifecycle import DOC_LIFECYCLE, allowed_next, lifecycle_of
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    statuses = dict(getattr(t, 'doc_statuses', None) or {})
    out = {}
    for kind in DOC_KINDS:
        lc = lifecycle_of(kind)
        if not lc:
            continue
        entry = statuses.get(kind) or {}
        cur = entry.get('state')
        out[kind] = {
            # 审批前查漏载体随状态总览一起返回（面板红点/force 留痕都要能读到）
            'gap_review': entry.get('gap_review'),
            'state': cur,
            'content_sha': entry.get('content_sha'),
            'at': (statuses.get(kind) or {}).get('at'),
            'note': (statuses.get(kind) or {}).get('note') or '',
            'states': list(lc['states']),
            'allowed_next': allowed_next(kind, cur) if cur else [lc['states'][0]],
            'has_doc': bool(doc_path_of(t, kind)),
        }
    return {'statuses': out, 'lifecycles': {k: v['states'] for k, v in DOC_LIFECYCLE.items()}}


@router.get('/{task_id}/doc/{kind}/revision')
def doc_revision_prompt(task_id: str, kind: str, db: Session = Depends(get_session)):
    """把质量结果反哺成修订指令——写的人（agent/人）拿去直接照做重写。

    无质量问题的文档返回 revision_prompt=null（无需修订）。
    """
    from mio_taskhub.doc_quality import QUALITY_SPEC, check_content, revision_prompt
    if kind not in QUALITY_SPEC:
        raise HTTPException(400, f"kind '{kind}' has no quality spec")
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    q = _quality_for(t, kind)
    if q is None:
        q = check_content(kind, None)
    return {'kind': kind, 'quality': q,
            'revision_prompt': revision_prompt(kind, None, q)}


@router.get('/{task_id}/doc/quality')
def doc_quality_report(task_id: str, db: Session = Depends(get_session)):
    """全链文档质量报告：各文档质量分 + FR↔测试追溯缺口。

    仅覆盖有质量规格的 kind（doc_quality.QUALITY_SPEC，即文档链 7 件套）。
    """
    from mio_taskhub.doc_quality import QUALITY_SPEC, SCORE_SCOPE, check_content, quality_of_file, traceability
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, 'task not found')
    base, err = _workspace_base(t)
    if err:
        raise HTTPException(400, err)

    docs: dict[str, Any] = {}
    for kind in QUALITY_SPEC:
        rel = doc_path_of(t, kind)
        if not rel:
            docs[kind] = {'registered': False}
            continue
        target, rel_norm, rerr = _resolve_within_workspace(base, rel)
        q = check_content(kind, None) if rerr else quality_of_file(kind, target, base)
        docs[kind] = {'registered': True, 'path': rel_norm, **q}

    # FR-n ↔ 测试矩阵追溯
    def _content(kind):
        rel = doc_path_of(t, kind)
        if not rel:
            return None
        target, _, rerr = _resolve_within_workspace(base, rel)
        if rerr or not target.is_file():
            return None
        return target.read_text(encoding='utf-8', errors='replace')

    req_c, test_c = _content('requirement'), _content('test')
    tra = (traceability(req_c, test_c)
           if (req_c or test_c) else {'fr_total': 0, 'fr_covered': 0, 'fr_uncovered': []})

    # 跨文档 D 编号一致性：单文档分数全 100 也查不出编号错位，报告层单列一项。
    from mio_taskhub.doc_quality import check_decision_consistency
    _cmp_docs = {k: _content(k) or '' for k in ('requirement', 'spec', 'api', 'decision')}
    decision_consistency = check_decision_consistency(_cmp_docs)

    scored = [d['score'] for d in docs.values() if d.get('registered')]
    return {'docs': docs,
            'traceability': tra,
            'decision_consistency': decision_consistency,
            # 100 分只说明结构达标，不代表内容已验证——把这个边界放到报告顶层，
            # 调用方（前端 / MCP / 人）不用自己去猜分数意味着什么。
            'score_semantics': {
                'meaning': '结构达标度，不是内容质量评分；100 分 = 结构达标（内容未验证）',
                'scope': list(SCORE_SCOPE),
                'not_covered': ['内容正确性', '论证充分性', '指标合理性', '示例真实性', '前后逻辑一致性'],
            },
            'summary': {'scored_docs': len(scored),
                        'avg_score': round(sum(scored) / len(scored)) if scored else None,
                        'total_errors': sum(len(d.get('errors') or []) for d in docs.values()
                                            if d.get('registered'))}}
