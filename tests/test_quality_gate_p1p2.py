"""质量门 P1/P2 缺陷回归（2026-12-02，审计 D06~D17）。

每条对应审计清单里的一个「已确认缺陷 + 最小复现」，证明旧版能绕过、
新版被拦。覆盖：标题精确匹配（D06/D13）、D 一致性绕过（D10）、
分数底线（D12）、别名小节最小内容（D14）、代码块伪表格（D15）、
接口明细标题/清单比对（D16）、断链（D17）。
"""

from mio_taskhub.doc_quality import (
    QUALITY_SPEC,
    check_content,
    check_decision_consistency,
    decision_table,
    min_score_for,
)

INFO = """## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 11:00 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 测试 |
"""


# ── D06 表格标题子串碰撞 ────────────────────────────────────────────────
def test_d06_function_table_not_satisfied_by_non_function_table():
    """非功能需求表在前、功能需求表空 → 功能需求必须报行数不足。"""
    doc = INFO + """
## 背景与问题
现状描述。
## 目标与非目标
目标：完成登录。
## 功能需求
本版不涉及功能需求表。
## 非功能需求
| 项 | 要求 |
|---|---|
| 性能 | 1s |
## 待拍板决策
| 编号 | 待拍板事项 |
|---|---|
| D-1 | 事项 |
## 风险假设
| 编号 | 假设 |
|---|---|
| R-1 | 风险 |
"""
    q = check_content('requirement', doc)
    assert any('功能需求' in e and '表格数据行不足' in e for e in q['errors']), q['errors']


def test_d06_all_same_named_sections_checked():
    """同名章节出现两次，空的那个也要报错（旧版 next() 只取首个）。"""
    doc = INFO + """
## 背景与问题
背景。
## 目标与非目标
目标。
## 功能需求
| 编号 | 需求 |
|---|---|
| FR-1 | 登录 |
## 功能需求
空的第二处。
## 非功能需求
约束描述。
## 待拍板决策
| 编号 | 待拍板事项 |
|---|---|
| D-1 | 事项 |
## 风险假设
| 编号 | 假设 |
|---|---|
| R-1 | 风险 |
"""
    q = check_content('requirement', doc)
    assert any('表格数据行不足' in e for e in q['errors']), q['errors']


# ── D13 必需章节子串误命中 ──────────────────────────────────────────────
def test_d13_section_title_substring_no_longer_counts():
    """「测试范围外事项」标题不能满足必需章节「测试范围」。"""
    doc = INFO + """
## 验收标准
全部 FR 覆盖。
## 测试范围外事项
本任务不测试任何东西。
## 用例清单
| 用例 | 需求 |
|---|---|
| TC-1 | FR-1 |
"""
    q = check_content('test', doc)
    assert any('缺少必需章节「测试范围」' in e for e in q['errors']), q['errors']


# ── D10 D 编号一致性绕过 ─────────────────────────────────────────────────
def test_d10_renamed_section_still_extracted():
    """章节叫「决策清单」也要提取 D 表，不能靠改名绕过。"""
    doc = INFO + """
## 决策清单
| 编号 | 待拍板事项 |
|---|---|
| D-4 | 下河路径 |
"""
    assert decision_table(doc) == {'D-4': '下河路径'}


def test_d10_bold_id_and_empty_matter():
    """`**D-4**` 加粗编号要识别；空事项要报 error，不能靠两边都空判等。"""
    doc = INFO + """
## 决策清单
| 编号 | 待拍板事项 |
|---|---|
| **D-4** | 下河路径 |
| D-5 |  |
"""
    assert set(decision_table(doc)) == {'D-4', 'D-5'}
    out = check_decision_consistency({'requirement': doc, 'spec': doc})
    assert any('D-5' in e and '事项为空' in e for e in out['errors']), out['errors']


def test_d10_misaligned_id_still_detected_after_rename():
    """章节改名 + 编号加粗后，同一 D-4 含义不同仍要拦。"""
    req = INFO + """
## 待拍板决策
| 编号 | 待拍板事项 |
|---|---|
| D-4 | T 分母 |
"""
    spec = INFO + """
## 决策清单
| 编号 | 待拍板事项 |
|---|---|
| **D-4** | 下河路径 |
"""
    out = check_decision_consistency({'requirement': req, 'spec': spec})
    assert any('D-4' in e and '不一致' in e for e in out['errors']), out['errors']


# ── D12 分数底线 ────────────────────────────────────────────────────────
def test_d12_every_spec_kind_has_min_score():
    """所有有质量规格的 kind 都必须有分数底线，0 分不能放行。"""
    for kind in QUALITY_SPEC:
        assert min_score_for(kind) > 0, kind
    assert min_score_for('unknown-kind') == 0
    assert min_score_for('requirement') == 80


# ── D14 plan 别名小节最小内容 ────────────────────────────────────────────
def test_d14_plan_one_word_sections_rejected():
    """审计原复现：三节各写一词，实质内容不足必须报错。"""
    doc = INFO + """
## 阶段总览
阶段
## 测试范围
测试
## 风险控制
风险
"""
    q = check_content('plan', doc)
    assert len([e for e in q['errors'] if '实质内容不足' in e]) == 3, q['errors']


# ── D15 代码块内表格不算数据行 ───────────────────────────────────────────
def test_d15_fenced_code_table_not_counted():
    """代码块里贴一行 `| 假数据 |` 不能伪造必需表格。"""
    doc = INFO + """
## 背景与问题
背景。
## 目标与非目标
目标。
## 功能需求
示例：
```text
| 假数据 | 其实在代码块里 |
```
## 非功能需求
约束。
## 待拍板决策
| 编号 | 待拍板事项 |
|---|---|
| D-1 | 事项 |
## 风险假设
| 编号 | 假设 |
|---|---|
| R-1 | 风险 |
"""
    q = check_content('requirement', doc)
    assert any('功能需求' in e and '表格数据行不足' in e for e in q['errors']), q['errors']


# ── D16 接口明细标题与清单比对 ───────────────────────────────────────────
def test_d16_arbitrary_h3_not_counted_as_interface():
    """`### 随便写的标题` 不再算一个接口明细。"""
    doc = INFO + """
## 文档信息与范围
范围。
## 环境与基础地址
dev: http://localhost
## 认证与鉴权
Bearer。
## 通用响应结构
统一外壳。
## 统一错误码
| HTTP | 业务码 |
|---|---|
| 404 | NOT_FOUND |
## 字段命名与类型规范
camelCase。
## 幂等性与重试
不幂等。
## 接口清单
| Method | Path |
|---|---|
| GET | /api/v1/x |
## 接口明细
### 随便写的标题（不是 Method Path）
#### 请求参数
| 参数 |
|---|
| x |
#### 响应字段
| 字段 |
|---|
| y |
#### 错误码
| HTTP |
|---|
| 404 |
#### 示例
略。
## 变更记录
| 日期 | 说明 |
|---|---|
| 2026-12-02 | 初稿 |
"""
    q = check_content('api', doc)
    assert any('标题格式错误' in e for e in q['errors']), q['errors']
    assert any('接口明细缺少对应小节' in e for e in q['errors']), q['errors']


# ── D17 断链 ────────────────────────────────────────────────────────────
def test_d17_absolute_link_no_longer_skipped(tmp_path):
    """绝对路径 .md 链接按 workspace 根解析，断链记 error。"""
    doc = INFO + """
## 文档信息与范围
见 [规格](/docs/NOT_EXIST.md)。
## 环境与基础地址
dev。
## 认证与鉴权
无。
## 通用响应结构
外壳。
## 统一错误码
| HTTP |
|---|
| 404 |
## 字段命名与类型规范
camelCase。
## 幂等性与重试
否。
## 接口清单
| Method | Path |
|---|---|
| GET | /api/v1/x |
## 接口明细
### GET /api/v1/x
#### 请求参数
| 参数 |
|---|
| id |
#### 响应字段
| 字段 |
|---|
| id |
#### 错误码
| HTTP |
|---|
| 404 |
#### 示例
见上。
## 变更记录
| 日期 |
|---|
| 2026-12-02 |
"""
    q = check_content('api', doc, tmp_path)
    assert any('NOT_EXIST' in e and '链接目标不存在' in e for e in q['errors']), q['errors']


# ── 门控留痕（D07 / D11 / D19）─────────────────────────────────────────
from fastapi.testclient import TestClient

from mio_taskhub.main import app

client = TestClient(app)
EMPTY_SPEC = "# Spec\n## 文档信息\n占位 <!-- 未写 -->\n"


def _mk_task(tmp_path):
    ws = tmp_path / 'ws'
    ws.mkdir(parents=True, exist_ok=True)
    return client.post('/api/v1/tasks',
                       json={'title': 'p1p2 gate', 'workspace': str(ws)}).json()['id']


def _events(tid, ev_type):
    return [e for e in client.get('/api/v1/events', params={'after_seq': 0})
            .json()['events'] if e['type'] == ev_type and e['entity_id'] == tid]


def test_d07_env_bypass_logged(monkeypatch, tmp_path):
    """MIO_DOC_QUALITY_GATE=0 放行但必须留事件 + 响应标记。"""
    tid = _mk_task(tmp_path)
    client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
               json={'content': EMPTY_SPEC})
    monkeypatch.setenv('MIO_DOC_QUALITY_GATE', '0')
    r = client.post(f'/api/v1/tasks/{tid}/doc/spec/status', json={'state': 'review'})
    assert r.status_code == 200, r.text
    assert r.json()['gate_bypassed']['env_quality_gate_off'] is True
    evs = _events(tid, 'task_doc_gate_disabled')
    # 两个门各自留痕：质量门 env 全关一条 + 审批前查漏关卡（默认 warn/block）一条。
    # 绝不要求只有一条——那会让新增门控的留痕被回归测试误判为 bug。
    envs = [e['payload']['env'] for e in evs]
    assert 'MIO_DOC_QUALITY_GATE=0' in envs
    assert any(str(v).startswith('MIO_PREAPPROVAL_GAP_GATE=') for v in envs)


def test_d19_force_bypass_records_blockers(tmp_path):
    """force 绕过要能回答「绕过了哪几条」——响应 + 事件都带 blockers。"""
    tid = _mk_task(tmp_path)
    client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
               json={'content': EMPTY_SPEC})
    r = client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                    json={'state': 'review', 'force': True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['gate_bypassed']['forced'] is True
    assert body['gate_bypassed']['forced_blockers'], 'force 必须列出被绕过的阻断项'
    evs = _events(tid, 'task_doc_quality_forced')
    assert len(evs) == 1
    assert evs[0]['payload']['blockers'] == body['gate_bypassed']['forced_blockers']
    assert evs[0]['payload']['kind'] == 'spec'


def test_d11_decision_status_transition_checks_d_table(tmp_path):
    """decision→accepted 现在也跑 D 一致性门（此前只有 4 kind × review/approved/done）。"""
    tid = _mk_task(tmp_path)
    client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'requirement'},
               json={'content': '# Req\n## 待拍板决策\n| 编号 | 待拍板事项 |\n|---|---|\n'
                                '| D-4 | T 分母 |\n'})
    client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'decision'},
               json={'content': '# ADR\n## 背景\n解决统计口径问题。\n'
                                '## 备选方案\n方案 A 与方案 B。\n'
                                '## 决策清单\n| 编号 | 待拍板事项 |\n|---|---|\n'
                                '| **D-4** | 下河路径 |\n'
                                '## 后果\n统计口径调整。\n'})
    r = client.post(f'/api/v1/tasks/{tid}/doc/decision/status',
                    json={'state': 'accepted'})
    assert r.status_code == 422, r.text
    assert r.json()['detail']['decision_consistency']['errors']


def test_d11_rewrite_logs_drift(tmp_path):
    """写入错位 D 表写 task_doc_decision_drift 事件，响应回传漂移。"""
    tid = _mk_task(tmp_path)
    client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'requirement'},
               json={'content': '# Req\n## 待拍板决策\n| 编号 | 待拍板事项 |\n|---|---|\n'
                                '| D-4 | T 分母 |\n'})
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
                   json={'content': '# Spec\n## 决策清单\n| 编号 | 待拍板事项 |\n|---|---|\n'
                                   '| D-4 | 下河路径 |\n'})
    assert r.status_code == 200, r.text
    drift = r.json()['decision_drift']
    assert drift and drift['errors'], r.json()
    assert _events(tid, 'task_doc_decision_drift')
