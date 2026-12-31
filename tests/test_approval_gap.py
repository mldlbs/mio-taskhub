"""审批前查漏关卡回归测试（spec approval_gap_spec_v1_1.md §8）。

覆盖 AC-R1/R2/R3、AC-1~AC-21 与 29 条规则元数据不变量。
测试约定：
  · 只通过 REST 端点触发关卡，DB 直接写入仅用于构造前置事实（依赖、读证、指纹）；
  · 所有断言都落到 verdict / qid / machine_result / detail 字段 / 事件 type；
  · 不依赖执行顺序，临时 DB 由 conftest._clean_db 每条用例重建。
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from mio_taskhub.approval_gap import (
    EXPLICIT_QIDS,
    HARD_QIDS,
    HINT_QIDS,
    QIDS,
    compute_sha,
    derive_verdict,
)
from mio_taskhub.db import engine
from mio_taskhub.main import app
from mio_taskhub.models import ReadEvidence, Task, TaskStage, TaskState

# ── 文档夹具 ───────────────────────────────────────────────────────────────
REQUIREMENT = """# Req
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-03 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 背景与问题
登录态超时影响转化率。
## 目标与非目标
支持扫码登录；不做第三方免登。
## 功能需求
| 编号 | 需求描述 | 优先级 |
|---|---|---|
| FR-1 | 支持扫码登录 | P0 |
| FR-2 | 支持密码登录 | P1 |
| FR-3 | 退出登录即失效 | P1 |
## 非功能需求
密码至少 8 位，超时阈值 30 分钟。
## 待拍板决策
| 编号 | 待拍板事项 | 决策人 | 状态 |
|---|---|---|---|
| D-1 | 二维码有效期 | 张三 | 待定 |
## 风险假设
| 编号 | 假设 / 风险 | 状态 |
|---|---|---|
| R-1 | 库兼容 | 未验证 |
## 验收标准
Given 用户未登录 When 扫码成功 Then 建立登录态；密码与 FR-3 逐条可判定。
"""

REQUIREMENT_PLACEHOLDER_AC = REQUIREMENT.replace(
    '## 验收标准\nGiven 用户未登录 When 扫码成功 Then 建立登录态；密码与 FR-3 逐条可判定。\n',
    '## 验收标准\n暂无，需优化后补充。\n',
)

REQUIREMENT_NO_FR = """# Req
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-03 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 背景与问题
登录态超时影响转化率。
## 目标与非目标
支持扫码登录；不做第三方免登。
## 功能需求
本版仅描述边界，不拆功能条目。
## 非功能需求
密码至少 8 位，超时阈值 30 分钟。
## 待拍板决策
| 编号 | 待拍板事项 | 决策人 | 状态 |
|---|---|---|---|
| D-1 | 二维码有效期 | 张三 | 待定 |
## 风险假设
| 编号 | 假设 / 风险 | 状态 |
|---|---|---|
| R-1 | 库兼容 | 未验证 |
## 验收标准
逐条可判定。
"""

REQUIREMENT_NO_D = """# Req
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-03 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 背景与问题
登录态超时影响转化率。
## 目标与非目标
支持扫码登录；不做第三方免登。
## 功能需求
| 编号 | 需求描述 | 优先级 |
|---|---|---|
| FR-1 | 支持扫码登录 | P0 |
## 非功能需求
密码至少 8 位，超时阈值 30 分钟。
## 待拍板决策
本版暂未列出编号决策。
## 风险假设
| 编号 | 假设 / 风险 | 状态 |
|---|---|---|
| R-1 | 库兼容 | 未验证 |
## 验收标准
逐条可判定。
"""

TEST_FULL = """# Test
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-03 |
| 状态 | planned |
| 负责人 | 李四 |
| 适用范围 | 登录模块 |
## 验收标准
FR-1 / FR-2 / FR-3 均覆盖。
## 测试范围
单元与集成测试。
## 用例清单
| 用例 | 需求 | 步骤 | 预期 |
|---|---|---|---|
| TC-1 | FR-1 | 扫码 | 成功 |
| TC-2 | FR-2 | 密码 | 成功 |
| TC-3 | FR-3 | 退出 | 失效 |
"""

TEST_PARTIAL = TEST_FULL.replace(
    '| TC-3 | FR-3 | 退出 | 失效 |\n', '')

SPEC_WITH_D5 = """# Spec
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-03 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 1. 模块职责与边界
负责登录态。
## 2. 详细设计
使用 JWT。
## 3. 待拍板决策
| 编号 | 待拍板事项 | 备选方案 | 建议 | 决策人 | 状态 |
|---|---|---|---|---|---|
| D-5 | 二维码有效期 | 2h / 8h | 2h | 张三 | 待定 |
## 4. 风险假设
| 编号 | 假设 / 风险 | 若不成立的后果 | 验证方式 | 状态 |
|---|---|---|---|---|
| R-1 | JWT 库兼容 | 选型返工 | smoke | 未验证 |
"""

EXPLICIT_QID_SET = set(EXPLICIT_QIDS)


# ── fixture / helper ───────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _gap_default_env(monkeypatch):
    """固定开关基线；具体用例可再覆盖。"""
    monkeypatch.setenv('MIO_PREAPPROVAL_GAP_GATE', 'block')
    monkeypatch.delenv('MIO_PREAPPROVAL_GAP_LEGACY', raising=False)
    monkeypatch.setenv('MIO_GAP_SELF_REVIEW', 'allow')
    monkeypatch.setenv('MIO_DOC_QUALITY_GATE', '1')
    monkeypatch.delenv('MIO_DOC_GATE_ALLOW_NO_HUB', raising=False)
    monkeypatch.delenv('MIO_ALLOW_FORCED_DOC', raising=False)
    monkeypatch.delenv('MIO_READ_GATE_KINDS', raising=False)


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _stable_doc_sha(monkeypatch):
    """冻结元信息自动改写，避免 approve 时 sha 漂移掩盖被测关卡行为。"""
    from mio_taskhub.api import task_documents as td
    monkeypatch.setattr(td, '_stamp_doc_info', lambda *a, **k: (None, None))


def _mk_task(client, tmp_path, *, title='gap gate', **extra):
    ws = tmp_path / 'ws'
    ws.mkdir(parents=True, exist_ok=True)
    body = {'title': title, 'workspace': str(ws), 'stage': 'ready'}
    body.update(extra)
    r = client.post('/api/v1/tasks', json=body)
    assert r.status_code == 200, r.text
    return r.json()['id'], ws


def _put_doc(client, tid, kind, content):
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': kind},
                   json={'content': content, 'overwrite': True})
    assert r.status_code == 200, r.text
    return r


def _doc_path(ws, tid, kind):
    return ws / 'docs' / 'taskhub' / tid / f'{kind}.md'


def _patch_task(tid, **fields):
    with Session(engine) as db:
        t = db.get(Task, tid)
        assert t is not None
        for k, v in fields.items():
            setattr(t, k, v)
        db.add(t)
        db.commit()


def _bind_content_sha(tid, kind, sha):
    """Q6.4 服务端可判证据：doc_statuses[kind].content_sha = 裸 hex。"""
    with Session(engine) as db:
        t = db.get(Task, tid)
        statuses = dict(t.doc_statuses or {})
        entry = dict(statuses.get(kind) or {})
        entry['content_sha'] = sha
        statuses[kind] = entry
        t.doc_statuses = statuses
        db.add(t)
        db.commit()


def _seed_read_evidence(tid, kind, sha, *, ok=True):
    with Session(engine) as db:
        db.add(ReadEvidence(
            task_id=tid, run_id='gap-regression', agent_name='tester',
            document_kind=kind,
            document_version=f'sha256:{sha}' if ok else 'sha256:' + '0' * 64,
            requirement_ids=[], read_at=datetime.now(timezone.utc)))
        db.commit()


def _seed_clean(client, tmp_path, *, requirement=REQUIREMENT, test=TEST_FULL,
                discussion='closed', bind=True, **task_extra):
    """构造「硬门控全 PASS、9 条 explicit 全 UNCOVERED」的基线任务。"""
    tid, ws = _mk_task(client, tmp_path, **task_extra)
    _put_doc(client, tid, 'requirement', requirement)
    _put_doc(client, tid, 'test', test)
    if discussion:
        body = {'task_id': tid, 'topic': '登录方案方向确认',
                'summary': '已确认扫码与密码并行'}
        if discussion == 'closed':
            body['conclusions'] = '采用 JWT，扫码与密码并行'
        r = client.post('/api/v1/discussions', json=body)
        assert r.status_code == 200, r.text
    text = _doc_path(ws, tid, 'requirement').read_text(encoding='utf-8')
    sha = compute_sha(text)
    if bind:
        _bind_content_sha(tid, 'requirement', sha)
        _seed_read_evidence(tid, 'requirement', sha)
    return tid, ws, sha


def _approve(client, tid, *, kind='requirement', force=False, **extra):
    body = {'state': 'approved'}
    if force:
        body['force'] = True
    body.update(extra)
    return client.post(f'/api/v1/tasks/{tid}/doc/{kind}/status', json=body)


def _snapshot(client, tid, *, kind='requirement'):
    r = client.get(f'/api/v1/tasks/{tid}/approval-gap/{kind}/snapshot')
    assert r.status_code == 200, r.text
    return r.json()


def _snap_item(snap, qid):
    return next(i for i in snap['items'] if i['qid'] == qid)


def _events(client, tid, event_type):
    r = client.get('/api/v1/events', params={'after_seq': 0, 'limit': 1000})
    assert r.status_code == 200, r.text
    return [e for e in r.json()['events']
            if e['type'] == event_type and e['entity_id'] == tid]


def _detail_of(resp):
    assert resp.status_code == 422, resp.text
    return resp.json()['detail']


def _assert_gap_block(detail, *, verdict=None, qid=None, uncovered=None,
                      force_allowed=None):
    assert detail['code'] == 'GAP_GATE_BLOCKED'
    assert detail['gate'] == 'preapproval_gap'
    assert detail['target_state'] == 'approved'
    for key in ('verdict', 'blocking', 'uncovered', 'objected',
                'force_allowed', 'snapshot_id', 'content_sha'):
        assert key in detail, f'detail 缺字段 {key}'
    assert detail['snapshot_id']
    if verdict:
        assert detail['verdict'] == verdict
    if qid:
        assert any(b['qid'] == qid for b in detail['blocking']), detail['blocking']
    if uncovered is not None:
        assert set(uncovered) <= set(detail['uncovered'])
    if force_allowed is not None:
        assert detail['force_allowed'] is force_allowed


def _confirm(client, tid, qids, *, kind='requirement', scope='已逐条核对 §3 全部条目',
             verdict='CONFIRMED_CLEAN', **extra):
    items = []
    for qid in qids:
        item = {'qid': qid, 'verdict': verdict, 'scope': scope}
        item.update(extra)
        items.append(item)
    return client.post(f'/api/v1/tasks/{tid}/approval-gap/{kind}/confirm',
                       json={'items': items})


# ── 元数据不变量 ───────────────────────────────────────────────────────────
def test_metadata_invariants():
    assert len(QIDS) == 29
    assert len(HARD_QIDS) == 19
    assert len(EXPLICIT_QIDS) == 9
    assert len(HINT_QIDS) == 1
    assert HINT_QIDS == ('Q7.4',)
    assert set(HARD_QIDS) | set(EXPLICIT_QIDS) | set(HINT_QIDS) == set(QIDS)

    # Q7.4 即使被人为置成 FAIL/OBJECTED 也不参与 verdict
    items = {}
    for qid, meta in QIDS.items():
        if meta['type'] == 'hard':
            items[qid] = {'kind': 'hard', 'machine_result': 'PASS',
                          'state': 'CONFIRMED_CLEAN'}
        elif meta['type'] == 'explicit':
            items[qid] = {'kind': 'explicit', 'machine_result': 'N/A',
                          'state': 'CONFIRMED_CLEAN'}
        else:
            items[qid] = {'kind': 'hint', 'machine_result': 'ERROR',
                          'state': 'OBJECTED'}
    assert derive_verdict(items) == 'CLEARED'


# ── AC-R1 / AC-R2 / AC-R3 ─────────────────────────────────────────────────
def test_ac_r1_score_100_is_not_approval(client, tmp_path):
    """结构 100 分 + 验收标准占位 + 人未确认 → 422，且 uncovered 含 Q1.1/Q1.4/Q1.5。"""
    tid, _ws, sha = _seed_clean(client, tmp_path, requirement=REQUIREMENT_PLACEHOLDER_AC)
    q = client.get(f'/api/v1/tasks/{tid}/doc/quality').json()
    assert q['docs']['requirement']['score'] == 100
    assert q['docs']['requirement']['errors'] == []

    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='UNCOVERED',
                      uncovered=('Q1.1', 'Q1.4', 'Q1.5'))
    assert {'Q1.1', 'Q1.4', 'Q1.5'} <= set(d['uncovered'])
    assert d['content_sha'] == sha
    assert _events(client, tid, 'approval_gap_blocked')


def test_ac_r2_empty_doc_paths_and_required_reads_fail(client, tmp_path):
    """无 doc_paths / required_reads=[] → Q6.1 机器 FAIL，空集不再 passed=True。"""
    tid, _ws, _ = _seed_clean(client, tmp_path)
    _patch_task(tid, doc_paths={})
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, qid='Q6.1', force_allowed=False)
    q61 = next(b for b in d['blocking'] if b['qid'] == 'Q6.1')
    assert q61['machine_result'] == 'FAIL'
    assert 'required_reads' in q61['reason']


def test_ac_r3_readiness_checker_exception_fail_closed(client, tmp_path, monkeypatch):
    """build_readiness 抛异常 → Q7.1/Q7.2 ERROR、HARD_FAIL；readiness 面板 ready=False。"""
    import mio_taskhub.completion_gate as cg

    tid, _ws, _ = _seed_clean(client, tmp_path)

    def _boom(*args, **kwargs):
        raise RuntimeError('readiness checker exploded')

    monkeypatch.setattr(cg, 'build_readiness', _boom)
    try:
        import mio_taskhub.approval_gap as ag
        if hasattr(ag, 'build_readiness'):
            monkeypatch.setattr(ag, 'build_readiness', _boom)
    except ImportError:
        pass

    readiness = client.get(f'/api/v1/tasks/{tid}/readiness')
    assert readiness.status_code == 200, readiness.text
    assert readiness.json()['ready'] is False, 'readiness.py except 分支必须 ready=False'

    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q7.1', force_allowed=False)
    for qid in ('Q7.1', 'Q7.2'):
        block = next(b for b in d['blocking'] if b['qid'] == qid)
        assert block['machine_result'] == 'ERROR'


# ── AC-1 ~ AC-5 ───────────────────────────────────────────────────────────
def test_ac1_all_explicit_uncovered_blocks(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path)
    snap = _snapshot(client, tid)
    assert snap['verdict'] == 'UNCOVERED'
    assert {i['qid'] for i in snap['items']
            if i['kind'] == 'explicit' and i['state'] == 'UNCOVERED'} == EXPLICIT_QID_SET

    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='UNCOVERED', force_allowed=True)
    assert set(d['uncovered']) >= EXPLICIT_QID_SET


def test_ac2_sha_drift_resets_confirmation(client, tmp_path):
    tid, _ws, old_sha = _seed_clean(client, tmp_path)
    r = _confirm(client, tid, ['Q1.1'])
    assert r.status_code == 200, r.text
    item = r.json()['gap_review']['items']['Q1.1']
    assert item['state'] == 'CONFIRMED_CLEAN'
    assert item['bound_sha'] == old_sha

    new_text = REQUIREMENT + '\n补充：30 分钟后强制重新登录。\n'
    _put_doc(client, tid, 'requirement', new_text)

    blocked = _approve(client, tid)
    _assert_gap_block(_detail_of(blocked), verdict='UNCOVERED',
                      uncovered=('Q1.1',))
    snap = _snapshot(client, tid)
    item = _snap_item(snap, 'Q1.1')
    assert item['state'] == 'UNCOVERED'
    for field in ('by', 'at', 'bound_sha', 'scope'):
        assert item[field] is None, f'{field} 未清空'
    assert snap['content_sha'] == compute_sha(new_text)
    evs = _events(client, tid, 'approval_gap_sha_drift_reset')
    assert evs and evs[-1]['payload']['old_sha'] == old_sha


def test_ac3_confirm_without_scope_returns_400(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path)
    before = _snap_item(_snapshot(client, tid), 'Q1.1')['state']
    r = client.post(f'/api/v1/tasks/{tid}/approval-gap/requirement/confirm',
                    json={'items': [{'qid': 'Q1.1',
                                     'verdict': 'CONFIRMED_CLEAN'}]})
    assert r.status_code == 400, r.text
    assert _snap_item(_snapshot(client, tid), 'Q1.1')['state'] == before == 'UNCOVERED'


def test_ac4_server_injects_by_at_bound_sha(client, tmp_path):
    tid, _ws, sha = _seed_clean(client, tmp_path)
    forged_at = '1999-01-01T00:00:00Z'
    r = _confirm(client, tid, ['Q1.1'], by='attacker', at=forged_at,
                 bound_sha='f' * 64)
    assert r.status_code == 200, r.text
    item = r.json()['gap_review']['items']['Q1.1']
    assert item['by'] != 'attacker'
    assert item['at'] != forged_at
    assert item['bound_sha'] == sha
    assert r.json()['content_sha'] == sha


def test_ac5_objected_without_due_returns_422(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path)
    r = _confirm(client, tid, ['Q1.1'], verdict='OBJECTED',
                 evidence='ISS-2026-014',
                 objection={'issue_no': 'ISS-2026-014', 'owner': 'zhangsan',
                            'decision_ref': 'D-1'})
    assert r.status_code == 422, r.text
    d = r.json()['detail']
    assert d['code'] == 'GAP_OBJECTION_INCOMPLETE'
    assert 'due' in d['missing']
    assert _snap_item(_snapshot(client, tid), 'Q1.1')['state'] == 'UNCOVERED'


# ── AC-6 ~ AC-10 ──────────────────────────────────────────────────────────
def test_ac6_fr_uncovered_blocks(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path, test=TEST_PARTIAL)
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q1.3', force_allowed=False)
    q13 = next(b for b in d['blocking'] if b['qid'] == 'Q1.3')
    assert 'FR-3' in q13['reason'] or 'FR-3' in str(q13.get('evidence'))
    snap = _snapshot(client, tid)
    assert 'FR-3' in str(_snap_item(snap, 'Q1.3').get('evidence'))


def test_ac7_empty_fr_set_is_hard_fail(client, tmp_path, monkeypatch):
    monkeypatch.setenv('MIO_DOC_QUALITY_GATE', '0')
    tid, _ws, _ = _seed_clean(client, tmp_path, requirement=REQUIREMENT_NO_FR)
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q1.3', force_allowed=False)
    assert 'fr_total==0' in str(next(b for b in d['blocking'] if b['qid'] == 'Q1.3'))
    assert 'fr_total==0' in str(_snap_item(_snapshot(client, tid), 'Q7.3'))


def test_ac8_requirement_without_d_table_blocks(client, tmp_path, monkeypatch):
    monkeypatch.setenv('MIO_DOC_QUALITY_GATE', '0')
    tid, _ws, _ = _seed_clean(client, tmp_path, requirement=REQUIREMENT_NO_D)
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', force_allowed=False)
    assert {'Q2.1', 'Q2.4'} <= {b['qid'] for b in d['blocking']}


def test_ac9_decision_conflict_cannot_be_forced(client, tmp_path, monkeypatch):
    from mio_taskhub.api import task_documents as td

    # 隔离既有 decision gate，确保断言的是新关卡 Q2.4，而不是旧门先返回
    monkeypatch.setattr(td, '_decision_consistency_gate', lambda *a, **k: None)
    tid, _ws, _ = _seed_clean(client, tmp_path)
    _put_doc(client, tid, 'spec', SPEC_WITH_D5)

    r = _approve(client, tid, force=True, force_reason='尝试强推编号冲突')
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q2.4', force_allowed=False)
    q24 = next(b for b in d['blocking'] if b['qid'] == 'Q2.4')
    assert q24.get('fact_conflict') is True
    assert '事实冲突' in d['message']


def test_ac10_single_open_discussion_is_not_enough(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path, discussion='open')
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q3.1', force_allowed=False)
    assert '未闭环' in str(next(b for b in d['blocking'] if b['qid'] == 'Q3.1'))


# ── AC-11（阶段入口）───────────────────────────────────────────────────
def test_ac11_stage_advance_cannot_bypass_gate(client, tmp_path, monkeypatch):
    """两个阶段推进入口都必须经过查漏关卡（Q3.2 接入事实）。

    直接给关卡函数挂探针，避免为走到 design 阶段而构造完整 approved 文档链
    （那条路径会被 D 编号一致性等其它事实门先拦，测不到入口接入本身）。
    """
    import mio_taskhub.api.task_stages as ts

    calls = []
    real_gate = ts._preapproval_stage_gate

    def _spy(db, t, dst, force=False):
        calls.append(getattr(dst, 'value', dst))
        return real_gate(db, t, dst, force=force)

    monkeypatch.setattr(ts, '_preapproval_stage_gate', _spy)

    # 用最裸任务（不写文档），避免 STRICT_KINDS 在关卡之前把请求拦下。
    # 各走自身状态机允许的合法目标：move 允许 ready→design，advance 要求 ready→implementing。
    for path, target in (('/stage/move', 'design'), ('/stage', 'implementing')):
        ws = tmp_path / f'ws_{target}'
        ws.mkdir(parents=True, exist_ok=True)
        r = client.post('/api/v1/tasks',
                        json={'title': 'ac11', 'workspace': str(ws), 'stage': 'ready'})
        tid = r.json()['id']
        # advance 入口的 requires_discussion 门在关卡之前，补一条讨论让它走到关卡
        client.post('/api/v1/discussions',
                    json={'task_id': tid, 'topic': '方向确认',
                          'conclusions': '按方案执行'})
        if target == 'implementing':
            # advance 入口还要求 changelog 登记（关卡只查 requirement/spec/api/plan）
            client.patch(f'/api/v1/tasks/{tid}',
                         json={'doc_paths': {'changelog': 'docs/changelog.md'}})
        client.post(f'/api/v1/tasks/{tid}{path}', json={'target_stage': target})

    assert 'design' in calls and 'implementing' in calls, calls


def _set_doc_states_raw(tid, **states):
    """直接落文档状态，不预置 gap_review —— 让阶段关卡重新跑全部检查。"""
    with Session(engine) as db:
        t = db.get(Task, tid)
        all_statuses = dict(t.doc_statuses or {})
        for kind, state in states.items():
            entry = dict(all_statuses.get(kind) or {})
            entry['state'] = state
            all_statuses[kind] = entry
        t.doc_statuses = all_statuses
        db.add(t)
        db.commit()


def _gap_item(tid, kind, qid):
    with Session(engine) as db:
        t = db.get(Task, tid)
        return t.doc_statuses[kind]['gap_review']['items'][qid]


def test_stage_gate_feeds_test_doc_without_approved_state(client, tmp_path):
    """test 生命周期是 planned→passed/failed，没有 approved 态，仍须喂给 Q1.3。

    回归：阶段关卡曾按 approved 过滤 docs，test(passed) 永远缺席
    traceability 输入，全部 FR 被判无覆盖，阶段推进误报 HARD_FAIL。
    """
    tid, _ws, _ = _seed_clean(client, tmp_path)
    assert _confirm(client, tid, sorted(EXPLICIT_QID_SET)).status_code == 200
    approved = _approve(client, tid)
    assert approved.status_code == 200, approved.text
    # test 走自身生命周期到终态（planned→passed），不存在 approved 态
    st = client.post(f'/api/v1/tasks/{tid}/doc/test/status', json={'state': 'passed'})
    assert st.status_code == 200, st.text

    # 抹掉缓存 verdict（sha/确认证据不变），强制阶段关卡重新跑检查；
    # 否则 CLEARED + sha 命中会直接短路，测不到文档输入集合。
    from copy import deepcopy

    with Session(engine) as db:
        t = db.get(Task, tid)
        statuses = deepcopy(t.doc_statuses or {})
        statuses['requirement']['gap_review']['verdict'] = 'UNCOVERED'
        t.doc_statuses = statuses
        db.add(t)
        db.commit()

    r = client.post(f'/api/v1/tasks/{tid}/stage/move', json={'target_stage': 'design'})
    assert r.status_code == 200, r.text
    q13 = _gap_item(tid, 'requirement', 'Q1.3')
    assert q13['machine_result'] == 'PASS', q13
    assert _gap_item(tid, 'requirement', 'Q7.3')['machine_result'] == 'PASS'


def test_stage_gate_still_fails_on_uncovered_fr(client, tmp_path):
    """修正输入集合后，用例确实缺失 FR 时 Q1.3 仍须硬拦。"""
    tid, _ws, _ = _seed_clean(client, tmp_path, test=TEST_PARTIAL)
    _set_doc_states_raw(tid, requirement='approved', test='passed')

    r = client.post(f'/api/v1/tasks/{tid}/stage/move', json={'target_stage': 'design'})
    assert r.status_code == 422, r.text
    d = r.json()['detail']
    assert d['code'] == 'GAP_GATE_BLOCKED'
    q13 = next(b for b in d['blocking_by_kind'][0]['blocking']
               if b['qid'] == 'Q1.3')
    assert q13['machine_result'] == 'FAIL'
    assert 'FR-3' in str(q13['reason'])


def test_q32_runtime_check_survives_frozen_source_path(monkeypatch):
    """Q3.2 不得读源码文件：PyInstaller 打包后 __file__ 指向不存在的路径。

    回归 v32 线上事故：源码扫描硬失败 → 打包版任何文档都无法 approved，
    且 Q3.2 属事实冲突类 force=true 也不放行，等于审批功能整体不可用。
    """
    import mio_taskhub.api.task_stages as ts
    from mio_taskhub.approval_gap import _stage_gate_integration

    # 模拟打包环境：模块的 __file__ 指向一个根本不存在的路径
    monkeypatch.setattr(ts, '__file__', r'E:\nonexistent\_internal\mio_taskhub\api\task_stages.py')
    ok, reason = _stage_gate_integration()
    assert ok is True, reason
    assert '运行时校验' in reason


# ── AC-12 / AC-13 / AC-14 / AC-15 ────────────────────────────────────────
def test_ac12_broken_dependency_json_not_silently_emptied(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path)
    _patch_task(tid, depends_on='[not-json')
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q4.2', force_allowed=False)
    q42 = next(b for b in d['blocking'] if b['qid'] == 'Q4.2')
    assert q42['machine_result'] == 'ERROR'
    assert '解析' in q42['reason'] or 'JSON' in q42['reason']


def test_ac12b_ready_task_with_cancelled_prerequisite(client, tmp_path):
    tid, _ws, _sha = _seed_clean(client, tmp_path)
    dep_id, _ = _mk_task(client, tmp_path / 'dep', title='前置任务')
    _patch_task(dep_id, state=TaskState.CANCELLED, stage=TaskStage.CANCELLED)
    _patch_task(tid, depends_on=[dep_id])

    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q4.3', force_allowed=False)
    q43 = next(b for b in d['blocking'] if b['qid'] == 'Q4.3')
    assert dep_id in str(q43.get('evidence'))
    blockers = client.get(f'/api/v1/tasks/{tid}/blockers').json()
    assert any(i['kind'] == 'dependency_dead' for i in blockers['items']), blockers


def test_ac12c_blocked_subtask_blocks(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path)
    r = client.post(f'/api/v1/tasks/{tid}/subtasks',
                    json={'title': '等外部权限开通', 'status': 'blocked'})
    assert r.status_code == 200, r.text
    blocked = _approve(client, tid)
    d = _detail_of(blocked)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q4.4', force_allowed=False)
    q44 = next(b for b in d['blocking'] if b['qid'] == 'Q4.4')
    assert '等外部权限开通' in str(q44.get('evidence'))


def test_ac13_blocking_issue_overrides_warn_default(client, tmp_path, monkeypatch):
    monkeypatch.setenv('MIO_COMPLETION_GATE', 'warn')
    tid, _ws, _ = _seed_clean(client, tmp_path)
    _patch_task(tid, block_reason='生产凭据未轮换')
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q5.2', force_allowed=False)
    q52 = next(b for b in d['blocking'] if b['qid'] == 'Q5.2')
    assert 'runtime_block' in str(q52.get('evidence'))


def test_ac14_read_evidence_sha_mismatch(client, tmp_path):
    tid, _ws, sha = _seed_clean(client, tmp_path, bind=False)
    _bind_content_sha(tid, 'requirement', sha)
    _seed_read_evidence(tid, 'requirement', sha, ok=False)
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q6.3', force_allowed=False)
    q63 = next(b for b in d['blocking'] if b['qid'] == 'Q6.3')
    assert '指纹' in q63['reason'] or '指纹' in str(q63.get('evidence'))


def test_ac14b_prepush_escape_hatch_blocks(client, tmp_path, monkeypatch):
    tid, _ws, _ = _seed_clean(client, tmp_path)
    monkeypatch.setenv('MIO_DOC_GATE_ALLOW_NO_HUB', '1')
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q6.4', force_allowed=False)
    q64 = next(b for b in d['blocking'] if b['qid'] == 'Q6.4')
    assert '逃生舱' in str(q64.get('evidence')) or '逃生舱' in q64['reason']


def test_ac15_empty_read_set_and_empty_docs_are_independent_fails(client, tmp_path, monkeypatch):
    monkeypatch.setenv('MIO_DOC_QUALITY_GATE', '0')
    tid, _ws, _ = _seed_clean(client, tmp_path)
    _patch_task(tid, doc_paths={})
    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', force_allowed=False)
    qids = {b['qid'] for b in d['blocking']}
    assert {'Q6.1', 'Q7.3'} <= qids
    q73 = next(b for b in d['blocking'] if b['qid'] == 'Q7.3')
    evidence = str(q73.get('evidence'))
    assert 'required_reads==[]' in evidence and 'docs==[]' in evidence


def test_ac15b_hint_never_changes_verdict(client, tmp_path):
    tid, _ws, _sha = _seed_clean(client, tmp_path)
    snap = _snapshot(client, tid)
    hint = _snap_item(snap, 'Q7.4')
    assert hint['kind'] == 'hint'
    assert hint['machine_result'] == 'N/A'
    assert hint['state'] == 'N/A'
    assert snap['counts']['hint_only'] == 1
    verdict_before = snap['verdict']

    r = _confirm(client, tid, sorted(EXPLICIT_QID_SET))
    assert r.status_code == 200, r.text
    ok = _approve(client, tid)
    assert ok.status_code == 200, ok.text
    assert ok.json()['gap_gate']['verdict'] == 'CLEARED'
    after = _snapshot(client, tid)
    assert _snap_item(after, 'Q7.4')['kind'] == 'hint'
    assert verdict_before == 'UNCOVERED'  # 唯一变化来自显式确认，而非 hint


# ── AC-16 ~ AC-21 ─────────────────────────────────────────────────────────
def test_ac16_force_bypasses_only_uncovered(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path)
    r = _approve(client, tid, force=True, force_reason='紧急放行')
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['gap_gate']['verdict'] == 'UNCOVERED'
    assert body['gap_gate']['force_allowed'] is True
    assert body['gap_gate']['snapshot_id']
    gr = client.get(f'/api/v1/tasks/{tid}/doc/statuses').json()['statuses']['requirement']
    assert gr['gap_review']['forced'] is True
    assert gr['gap_review']['forced_reason'] == '紧急放行'
    evs = _events(client, tid, 'task_doc_gate_forced')
    assert evs and evs[-1]['payload']['reason'] == '紧急放行'


def test_ac17_hard_fail_cannot_be_forced(client, tmp_path):
    tid, _ws, _ = _seed_clean(client, tmp_path, test=TEST_PARTIAL)
    r = _approve(client, tid, force=True, force_reason='强推')
    d = _detail_of(r)
    _assert_gap_block(d, verdict='HARD_FAIL', qid='Q1.3', force_allowed=False)
    assert not _events(client, tid, 'task_doc_gate_forced')


def test_ac18_gate_off_still_snapshots_and_events(client, tmp_path, monkeypatch):
    monkeypatch.setenv('MIO_PREAPPROVAL_GAP_GATE', 'off')
    tid, _ws, _ = _seed_clean(client, tmp_path)
    r = _approve(client, tid)
    assert r.status_code == 200, r.text
    gate = r.json()['gap_gate']
    assert gate['verdict'] == 'UNCOVERED'
    assert gate['snapshot_id']
    assert gate['mode'] == 'off'
    evs = _events(client, tid, 'task_doc_gate_disabled')
    assert evs and evs[-1]['payload']['env'] == 'MIO_PREAPPROVAL_GAP_GATE=off'
    assert evs[-1]['payload']['snapshot_id'] == gate['snapshot_id']


def test_ac19_legacy_without_gap_review_is_not_exempt(client, tmp_path):
    tid, _ws, _sha = _seed_clean(client, tmp_path)
    with Session(engine) as db:
        t = db.get(Task, tid)
        statuses = dict(t.doc_statuses or {})
        entry = dict(statuses.get('requirement') or {})
        entry.pop('gap_review', None)
        statuses['requirement'] = entry
        t.doc_statuses = statuses
        db.add(t)
        db.commit()

    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='UNCOVERED', force_allowed=True)
    assert set(d['uncovered']) >= EXPLICIT_QID_SET


def test_ac20_all_clear_returns_200(client, tmp_path):
    tid, _ws, sha = _seed_clean(client, tmp_path)
    snap = _snapshot(client, tid)
    assert not [b for b in snap['items']
                if b['kind'] == 'hard' and b['machine_result'] in ('FAIL', 'ERROR')], snap['items']

    r = _confirm(client, tid, sorted(EXPLICIT_QID_SET))
    assert r.status_code == 200, r.text
    assert r.json()['remaining']['uncovered'] == []

    ok = _approve(client, tid)
    assert ok.status_code == 200, ok.text
    assert ok.json()['gap_gate']['verdict'] == 'CLEARED'
    assert ok.json()['status']['state'] == 'approved'
    assert ok.json()['status']['content_sha'] == sha
    assert _events(client, tid, 'approval_gap_cleared')


def test_ac21_self_review_deny_invalidates_confirmation(client, tmp_path, monkeypatch):
    monkeypatch.setenv('MIO_GAP_SELF_REVIEW', 'deny')
    tid, _ws, _ = _seed_clean(client, tmp_path)
    confirmed = _confirm(client, tid, sorted(EXPLICIT_QID_SET))
    assert confirmed.status_code == 200, confirmed.text

    r = _approve(client, tid)
    d = _detail_of(r)
    _assert_gap_block(d, verdict='UNCOVERED', force_allowed=True)
    assert set(d['uncovered']) >= EXPLICIT_QID_SET
    evs = _events(client, tid, 'approval_gap_self_review_denied')
    assert evs and set(evs[-1]['payload']['qids']) == EXPLICIT_QID_SET
    snap = _snapshot(client, tid)
    for qid in ('Q1.1', 'Q5.1'):
        item = _snap_item(snap, qid)
        assert item['state'] == 'UNCOVERED'
        assert 'SELF_REVIEW_DENIED' in str(item.get('evidence'))


def test_gate_mode_defaults_to_warn(monkeypatch):
    """未显式配置 MIO_PREAPPROVAL_GAP_GATE 时默认 warn：只标注，不拦。"""
    monkeypatch.delenv('MIO_PREAPPROVAL_GAP_GATE', raising=False)
    monkeypatch.delenv('MIO_APPROVAL_GAP_GATE', raising=False)
    from mio_taskhub.approval_gap import gate_mode
    assert gate_mode() == 'warn'
