"""plan 文档质量规格（2026-12-02）。

背景：plan 此前不在 QUALITY_SPEC 中，check_content 返回 None → 零校验；
pre-push 却要求 plan approved，导致「写一行也能过」。本文件锁住：
1. 计划必须回答三件事：做什么（批次/步骤）、怎么验（验收/测试）、出错怎么办（风险/回退）
2. 章节命名不统一，用 section_any 容忍历史别名
3. 质量门在 set_doc_status 推进到 review/approved 时真正拦截空心 plan
"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mio_taskhub.doc_quality import QUALITY_SPEC, check_content
from mio_taskhub.main import app

client = TestClient(app)
REPO = Path(__file__).resolve().parent.parent

INFO = """## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-12-02 11:00 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 测试 |
"""

GOOD_PLAN = INFO + """
## 1. 批次划分
| 批次 | 内容 | 产出 |
|---|---|---|
| S1 | 建数据模型 + 提取规则 | rule-only 提取 |
| S2 | Web 面板 + 逐条裁决 | 端到端可走 |
## 2. 验收标准
跑全量 pytest 与 TC-1~5，通过标准见 test.md。
## 3. 风险与回退
LLM 超时降级到规则提取；失败则回滚到上一批产物。
## 4. 完成定义（DoD）
FR 全实现、测试绿、打包验证完成。
"""

GOOD_PLAN_WITH_RECOMMENDED = GOOD_PLAN + """
## 5. 改动清单
| 文件 | 改动 | 批次 |
|---|---|---|
| api/x.py | 新增端点 | S1 |
## 6. 涉及文件清单
见上表。
## 7. 交付清单
- 可运行服务
## 8. 变更记录
| 版本 | 日期 | 说明 |
|---|---|---|
| v0.1 | 2026-12-02 | 初稿 |
"""


# ── 单元 ──────────────────────────────────────────────────────────────────

def test_plan_has_quality_spec():
    assert 'plan' in QUALITY_SPEC
    assert QUALITY_SPEC['plan'].get('section_any')


def test_empty_plan_is_rejected():
    q = check_content('plan', '# 计划\n随便写写')
    assert q is not None
    assert any('批次' in e or '实施步骤' in e for e in q['errors'])
    assert any('验收' in e for e in q['errors'])
    assert any('风险' in e for e in q['errors'])


def test_good_plan_scores_100():
    q = check_content('plan', GOOD_PLAN_WITH_RECOMMENDED)
    assert q['errors'] == [], q['errors']
    assert q['score'] == 100, q


def test_good_plan_without_recommended_scores_80():
    """三件必填齐备但没有建议章节 → 80 分（旧 MIN_SCORE 线），可推进但提示补全。"""
    q = check_content('plan', GOOD_PLAN)
    assert q['errors'] == [], q['errors']
    assert q['score'] == 80, q


def test_section_any_accepts_historical_naming():
    """历史 plan 用「实施步骤/验证清单/风险与回滚」等别名，应通过。"""
    alt = INFO + """
## 实施步骤
| 步骤 | 内容 |
|---|---|
| 1 | 改造后端 |
## 验证清单
跑 TC-1~TC-5，全绿且覆盖全部 FR 才算通过。
## 风险与回滚
下游超时则降级到规则提取；仍失败则回滚到上一批产物。
"""
    assert check_content('plan', alt)['errors'] == []


def test_section_any_missing_one_still_blocks():
    """三件事缺一件就拦截——这是 plan 从「空话」变「可执行」的底线。"""
    no_validation = INFO + """
## 实施步骤
| 步骤 | 内容 |
|---|---|
| 1 | 改造后端 |
## 风险与回滚
失败回滚。
"""
    q = check_content('plan', no_validation)
    assert any('验收' in e or '验证' in e for e in q['errors'])


def test_unfilled_section_blocked():
    filled = GOOD_PLAN.replace('跑全量 pytest 与 TC-1~5，通过标准见 test.md。',
                               '<!-- TODO 验收标准 -->')
    q = check_content('plan', filled)
    assert any('未填写' in e for e in q['errors'])


@pytest.mark.parametrize('rel', [
    'docs/taskhub/review-meeting/plan.md',
    'docs/taskhub/d1a14902/plan.md',
    'docs/taskhub/materials/plan.md',
])
def test_real_historical_plans_pass(rel):
    """写了验收+风险的历史 plan 不应被新规格误伤（别名匹配 + 已有内容）。"""
    p = REPO / rel
    if not p.exists():
        pytest.skip(f'{rel} 不存在（轻量 checkout）')
    q = check_content('plan', p.read_text(encoding='utf-8'))
    assert q['errors'] == [], (rel, q['errors'])


def test_sketchy_historical_plan_is_now_caught():
    """28f8fceb 只有步骤/改动/风险，没有验收——正是新规格要拦的「空话式计划」。"""
    p = REPO / 'docs/taskhub/28f8fceb/plan.md'
    if not p.exists():
        pytest.skip('历史文档不存在')
    q = check_content('plan', p.read_text(encoding='utf-8'))
    assert any('验收' in e for e in q['errors']), q['errors']


# ── 端到端：状态门 ────────────────────────────────────────────────────────

def _mk(tmp_path):
    ws = tmp_path / 'ws'
    ws.mkdir(exist_ok=True)
    return client.post('/api/v1/tasks', json={
        'title': 'plan quality', 'workspace': str(ws),
    }).json()['id']


def test_status_gate_blocks_empty_plan(tmp_path):
    tid = _mk(tmp_path)
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'plan'},
                   json={'content': '# 计划\n空话'})
    assert r.status_code == 200, r.text
    # plan 生命周期：draft → approved → done（无 review 态）
    r2 = client.post(f'/api/v1/tasks/{tid}/doc/plan/status', json={'state': 'approved'})
    assert r2.status_code == 422, r2.text
    assert 'quality' in str(r2.json()['detail']).lower()


def test_status_gate_passes_good_plan(tmp_path):
    tid = _mk(tmp_path)
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'plan'},
                   json={'content': GOOD_PLAN_WITH_RECOMMENDED})
    assert r.status_code == 200, r.text
    assert r.json()['quality']['score'] == 100, r.json()['quality']
    r2 = client.post(f'/api/v1/tasks/{tid}/doc/plan/status', json={'state': 'approved'})
    assert r2.status_code == 200, r2.text
