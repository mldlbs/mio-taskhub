"""质量分语义标注 + FR↔TC 门控（2026-12-02）。

1) score 只衡量结构合规，对外必须明确标注「结构达标（内容未验证）」，
   避免把 100 分读成内容质量完美。
2) requirement 声明的 FR 必须被 test 用例矩阵覆盖，否则 test 推进受控状态被拦；
   此前只在报告层呈现，结构满分的 test 照样能过门。
"""
import pytest
from fastapi.testclient import TestClient

from mio_taskhub.doc_quality import check_content, score_semantic, traceability
from mio_taskhub.main import app

client = TestClient(app)

GOOD_REQ = """# Req
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 |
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
## 非功能需求
密码至少 8 位。
## 待拍板决策
| 编号 | 待拍板事项 | 决策人 | 状态 |
|---|---|---|---|
| D-1 | 二维码有效期 | 张三 | 待定 |
## 风险假设
| 编号 | 假设 / 风险 | 状态 |
|---|---|---|
| R-1 | 库兼容 | 未验证 |
"""

TEST_PARTIAL = """# Test
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 |
| 状态 | planned |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 验收标准
FR-1 / FR-2 均覆盖。
## 测试范围
单元与集成测试。
## 用例清单
| 用例 | 需求 | 步骤 | 预期 |
|---|---|---|---|
| TC-1 | FR-1 | 扫码 | 成功 |
"""

TEST_FULL = TEST_PARTIAL.replace(
    '| TC-1 | FR-1 | 扫码 | 成功 |',
    '| TC-1 | FR-1 | 扫码 | 成功 |\n| TC-2 | FR-2 | 密码 | 成功 |')


def _mk_task(tmp_path):
    ws = tmp_path / 'ws'
    ws.mkdir(parents=True, exist_ok=True)
    return client.post('/api/v1/tasks',
                       json={'title': 'trace gate', 'workspace': str(ws)}).json()['id']


def _put(tid, kind, content):
    return client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': kind},
                      json={'content': content, 'overwrite': True})


# ── 1) 评分语义 ─────────────────────────────────────────────────────────

def test_score_carries_structure_semantics():
    """check_content 每条报告都带 label，100 分明确写「内容未验证」。"""
    q = check_content('requirement', GOOD_REQ)
    assert q['score'] == 100
    assert q['label'] == '结构达标（内容未验证）'

    bad = check_content('requirement', '# Req\n## 背景与问题\nTBD\n')
    assert bad['label'] == '结构未达标'

    assert score_semantic(100, [], ['缺建议章节']) == '结构达标（有提示项）'
    assert check_content('requirement', None)['label'] == '结构未达标'


def test_quality_report_exposes_score_semantics(tmp_path):
    """GET /doc/quality 顶层写明评分范围与未覆盖项。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', GOOD_REQ)
    r = client.get(f'/api/v1/tasks/{tid}/doc/quality')
    assert r.status_code == 200, r.text
    sem = r.json()['score_semantics']
    assert '结构达标度' in sem['meaning'] and '内容未验证' in sem['meaning']
    assert '章节完整性' in sem['scope']
    assert '内容正确性' in sem['not_covered']
    assert r.json()['docs']['requirement']['label'] == '结构达标（内容未验证）'


def test_quality_gate_message_says_structure_only(tmp_path):
    """422 文案也带语义，前端 DocPanel 直接显示这条 message。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', '# Req\n## 背景与问题\nTBD\n')
    r = client.post(f'/api/v1/tasks/{tid}/doc/requirement/status',
                    json={'state': 'approved'})
    assert r.status_code == 422
    assert '结构未达标' in r.json()['detail']['message']
    assert '不代表内容已验证' in r.json()['detail']['message']


# ── 2) traceability 精确匹配 ────────────────────────────────────────────

def test_traceability_exact_id_match():
    """FR-1 不被 FR-10 误判为已覆盖（原子串匹配缺陷）。"""
    test_doc = ('# Test\n## 用例清单\n| 用例 | 需求 |\n|---|---|\n'
                '| TC-1 | FR-10 |\n| TC-2 | FR-2 |\n')
    t = traceability('FR-1 FR-2', test_doc)
    assert t['fr_total'] == 2
    assert t['fr_covered'] == 1
    assert t['fr_uncovered'] == ['FR-1']


# ── 3) FR↔TC 门控 ──────────────────────────────────────────────────────

def test_trace_gate_blocks_uncovered_fr(tmp_path):
    """requirement 两个 FR、test 只覆盖一个 → test 推进 passed 被 422。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', GOOD_REQ)
    _put(tid, 'test', TEST_PARTIAL)
    r = client.post(f'/api/v1/tasks/{tid}/doc/test/status', json={'state': 'passed'})
    assert r.status_code == 422, r.text
    d = r.json()['detail']
    assert 'FR↔TC' in d['message']
    assert d['traceability']['fr_uncovered'] == ['FR-2']
    # 状态未被推进
    st = client.get(f'/api/v1/tasks/{tid}/doc/statuses').json()['statuses']['test']
    assert st['state'] == 'planned'


def test_trace_gate_passes_when_covered(tmp_path):
    """补齐 FR-2 的用例后放行；响应带 traceability 摘要。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', GOOD_REQ)
    _put(tid, 'test', TEST_FULL)
    r = client.post(f'/api/v1/tasks/{tid}/doc/test/status', json={'state': 'passed'})
    assert r.status_code == 200, r.text
    assert r.json()['traceability']['fr_covered'] == 2
    assert r.json()['traceability']['fr_uncovered'] == []


def test_trace_gate_force_bypass(tmp_path):
    """force 可绕过并留痕（与主观质量门同策略）。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', GOOD_REQ)
    _put(tid, 'test', TEST_PARTIAL)
    r = client.post(f'/api/v1/tasks/{tid}/doc/test/status',
                    json={'state': 'passed', 'force': True})
    assert r.status_code == 200, r.text


def test_trace_gate_no_fr_in_requirement_does_not_block(tmp_path):
    """requirement 没声明 FR 时不误报（无权威源不检查）。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', '# Req\n## 背景与问题\n无 FR 的早期草稿。\n')
    _put(tid, 'test', TEST_PARTIAL)
    r = client.post(f'/api/v1/tasks/{tid}/doc/test/status', json={'state': 'passed'})
    assert r.status_code == 200, r.text


def test_trace_gate_env_bypass(tmp_path, monkeypatch):
    """MIO_DOC_QUALITY_GATE=0 时追溯门与质量门一并旁路。"""
    monkeypatch.setenv('MIO_DOC_QUALITY_GATE', '0')
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', GOOD_REQ)
    _put(tid, 'test', TEST_PARTIAL)
    r = client.post(f'/api/v1/tasks/{tid}/doc/test/status', json={'state': 'passed'})
    assert r.status_code == 200, r.text


def test_trace_gate_only_on_test_kind(tmp_path):
    """追溯门只在 test 文档推进时触发，推进 requirement 不受影响。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', GOOD_REQ)
    r = client.post(f'/api/v1/tasks/{tid}/doc/requirement/status',
                    json={'state': 'approved'})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize('target', ['passed', 'failed'])
def test_trace_gate_on_both_terminal_states(tmp_path, target):
    """test 的两个终态分支都过门。"""
    tid = _mk_task(tmp_path)
    _put(tid, 'requirement', GOOD_REQ)
    _put(tid, 'test', TEST_PARTIAL)
    r = client.post(f'/api/v1/tasks/{tid}/doc/test/status', json={'state': target})
    assert r.status_code == 422, r.text
