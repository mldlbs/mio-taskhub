"""质量门覆盖完整性（P0#2，2026-12-02）。

两个历史缺口：
1. decision / milestone / incident 有生命周期，但没有 QUALITY_SPEC →
   check_content 返回 None，写入响应与报告里都不校验；
2. GATED_TARGETS 手写 ('review','approved','done')，漏掉 accepted / superseded /
   passed / failed / released / resolved / closed → 这些状态推进完全绕开质量门。

修复后：所有有生命周期的 kind 都有规格；门控目标从状态机派生所有非初始态；
新增 kind / 状态时自动覆盖，不需要回头改清单。
"""
import pytest
from fastapi.testclient import TestClient

from mio_taskhub.main import app

client = TestClient(app)

GOOD_DECISION = """# 决策记录
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 |
| 状态 | proposed |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 背景
登录态超时后用户被迫重新登录，影响转化率。
## 备选方案
| 方案 | 优点 | 代价 |
|---|---|---|
| 滑动续期 | 无感 | 需改网关 |
| 固定 8h | 简单 | 安全性下降 |
## 裁定
采用滑动续期，有效期 2h，每次请求续期。
## 后果
- 网关需增加续期逻辑
- 半年后重新评估有效期
"""

GOOD_MILESTONE = """# 发布记录
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 |
| 状态 | planned |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 发布内容
| FR | 改动 | 文档 |
|---|---|---|
| FR-1 | 支持扫码登录 | spec.md |
## 发布范围
包含登录模块 v1；明确不含网关改造。
## 验收
按 TC-1 ~ TC-3 回归，全绿后发布。
## 回滚
失败时回滚至 v0.9，按 runbook 执行。
"""

GOOD_INCIDENT = """# 故障复盘
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 |
| 状态 | open |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 事件经过
10:00 告警触发；10:05 定位到配置错误；10:12 止血完成。
## 影响范围
| 对象 | 时长 | 影响面 | 恢复情况 |
|---|---|---|---|
| 登录接口 | 12min | 5% 用户 | 已恢复 |
## 根因
配置发布流程缺少预校验，导致错误配置上线。
## 改进措施
| 措施 | 责任人 | 截止日期 | 验证方式 |
|---|---|---|---|
| 加预校验 | 张三 | 2026-12-10 | 回归发布流程 |
"""

GOOD_TEST = """# 测试验收
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 |
| 状态 | planned |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 验收标准
FR-1 全部覆盖并可回归通过。
## 测试范围
单元与集成测试；E2E 由 CI 覆盖。
## 用例清单
| 用例 | 需求 | 步骤 | 预期 |
|---|---|---|---|
| TC-1 | FR-1 | 发起登录 | 成功 |
"""


def _mk_with_doc(tmp_path, kind, content):
    ws = tmp_path / 'ws'
    ws.mkdir(parents=True, exist_ok=True)
    tid = client.post('/api/v1/tasks',
                      json={'title': 'coverage case', 'workspace': str(ws)}).json()['id']
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': kind},
                   json={'content': content})
    assert r.status_code == 200, r.text
    return tid


def test_every_lifecycle_kind_has_quality_spec():
    """有生命周期的 kind 不能零校验——check_content 必须返回报告。"""
    from mio_taskhub.doc_lifecycle import DOC_LIFECYCLE
    from mio_taskhub.doc_quality import QUALITY_SPEC, check_content

    missing = [k for k in DOC_LIFECYCLE if k not in QUALITY_SPEC]
    assert not missing, f'有生命周期但无质量规格：{missing}'
    for kind in DOC_LIFECYCLE:
        assert check_content(kind, f'# {kind}') is not None, kind


def test_gated_targets_cover_all_non_initial_states():
    """门控目标 = 状态机所有非初始态；旧手写清单漏掉的状态必须在其中。"""
    from mio_taskhub.doc_lifecycle import DOC_LIFECYCLE, INITIAL_STATE
    from mio_taskhub.doc_quality import GATED_TARGETS

    expected = {s for k, lc in DOC_LIFECYCLE.items()
                for s in lc['states'] if s != INITIAL_STATE[k]}
    assert set(GATED_TARGETS) == expected
    assert {'accepted', 'superseded', 'passed', 'failed',
            'released', 'resolved', 'closed'} <= set(GATED_TARGETS)
    # 初始态不该被误当成门控目标
    assert not (set(INITIAL_STATE.values()) & set(GATED_TARGETS))


def test_gated_targets_derive_dynamically(monkeypatch):
    """新增 kind/状态自动纳入门控——不需要回头改 GATED_TARGETS 清单。"""
    from mio_taskhub import doc_lifecycle, doc_quality

    lc = dict(doc_lifecycle.DOC_LIFECYCLE)
    lc['future_kind'] = {'states': ('new', 'signed'),
                         'transitions': {'new': ('signed',)}}
    monkeypatch.setattr(doc_lifecycle, 'DOC_LIFECYCLE', lc)
    monkeypatch.setattr(doc_lifecycle, 'INITIAL_STATE',
                        {**doc_lifecycle.INITIAL_STATE, 'future_kind': 'new'})
    targets = doc_quality._derive_gated_targets()
    assert 'signed' in targets and 'new' not in targets


@pytest.mark.parametrize('kind,good,target', [
    ('decision', GOOD_DECISION, 'accepted'),
    ('milestone', GOOD_MILESTONE, 'released'),
    ('incident', GOOD_INCIDENT, 'resolved'),
    ('test', GOOD_TEST, 'passed'),
])
def test_newly_gated_states_enforced(tmp_path, kind, good, target):
    """这些状态以前完全绕过质量门：合规文档放行，空心文档必须 422。"""
    from mio_taskhub.doc_quality import check_content

    assert check_content(kind, good)['errors'] == [], (kind, check_content(kind, good))
    assert check_content(kind, f'# {kind} doc')['errors'], kind

    tid = _mk_with_doc(tmp_path / 'good', kind, good)
    r = client.post(f'/api/v1/tasks/{tid}/doc/{kind}/status', json={'state': target})
    assert r.status_code == 200, (kind, r.text)

    tid2 = _mk_with_doc(tmp_path / 'bad', kind, f'# {kind} doc')
    r2 = client.post(f'/api/v1/tasks/{tid2}/doc/{kind}/status', json={'state': target})
    assert r2.status_code == 422, (kind, r2.text)
    assert 'quality gate' in str(r2.json()['detail'])


def test_decision_superseded_is_gated_too(tmp_path):
    """改写已 accepted 文档会回退状态（P0#1）；重新推进须再过质量门。"""
    tid = _mk_with_doc(tmp_path, 'decision', GOOD_DECISION)
    assert client.post(f'/api/v1/tasks/{tid}/doc/decision/status',
                       json={'state': 'accepted'}).status_code == 200
    # 用空内容覆写——P0#1 起 approved/accepted 类状态自动回退
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'decision'},
                   json={'content': '# decision doc', 'overwrite': True})
    assert r.status_code == 200, r.text
    assert r.json()['state_reset']['from'] == 'accepted'
    st = client.get(f'/api/v1/tasks/{tid}/doc/statuses').json()['statuses']['decision']
    assert st['state'] == 'proposed'
    # 空内容重新推进 → 质量门拦（不再"内容变了仍是 accepted"）
    r2 = client.post(f'/api/v1/tasks/{tid}/doc/decision/status',
                     json={'state': 'accepted'})
    assert r2.status_code == 422, r2.text
    assert 'quality gate' in str(r2.json()['detail'])
    # 回退后终态仍不可跳
    assert client.post(f'/api/v1/tasks/{tid}/doc/decision/status',
                       json={'state': 'superseded'}).status_code == 422
