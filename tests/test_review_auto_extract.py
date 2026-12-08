"""FR-1：文档推进到 review 时自动铺评审点。

之前只有手动 POST /reviews/extract（前端按钮 / MCP 工具），
requirement 的验收标准「文档由 draft 推进 review 且质量门通过时触发提取」
没有实现。本文件锁定新契约：

1. 推进到 review → 自动提取，响应带 review_extract 汇总
2. 同版本重跑不新增重复点（提取本身幂等）
3. 提取失败不阻塞状态推进（best-effort，失败写事件）
4. 没有 review 状态的 kind / 非 review 状态不触发
5. 自动提取走决策焦点口径（DECISION_FOCUS=True）：只留带开放语义的待拍板项，
   纯章节陈述（section_gap）不进池
"""
from fastapi.testclient import TestClient

from mio_taskhub.main import app

client = TestClient(app)

# 合格 spec 夹具：既过 doc_quality 的必需章节门，又带 H3 + 表格行供提取器铺点。
# 提取端点自带质量门（§18.1），骨架文档会被它 409 拦下——那时自动提取走
# best-effort 错误分支，测不到「真的铺出点」，所以这里必须用合格文档。
# 决策焦点口径要求夹具中的待拍板项既带开放语义（待确认/待定/未验证），
# 又要能推断出 DECISION_FOCUS_KINDS 内的类型（NFR-1 → nfr），
# 否则会被 _decision_focus_keep 过滤，自动提取拿不到可断言的点。
SPEC_DOC = """# 技术方案
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-09-23 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 1. 模块职责与边界
做登录，提供 JWT 签发与校验。
## 2. 详细设计
### 2.1 接口契约
- NFR-1 超时阈值 tauMin 为派生只读字段，默认 300 秒，是否随租户配置待确认
- 状态码 409 表示版本冲突，客户端需重新拉取后重试
| 项 | 值 |
|---|---|
| token 有效期 | 默认 2 小时 |
## 3. 待拍板决策
| 编号 | 待拍板事项 | 备选方案 | 建议 | 决策人 | 状态 |
|---|---|---|---|---|---|
| D-1 | token 有效期 | 2h / 8h | 2h | 张三 | 待定 |
## 4. 风险假设
| 编号 | 假设 / 风险 | 若不成立的后果 | 验证方式 | 状态 |
|---|---|---|---|---|
| R-1 | JWT 库兼容 | 选型返工 | 跑 smoke | 未验证 |
"""


def _mk(tmp_path, kind='spec', content=SPEC_DOC):
    ws = tmp_path / 'ws'
    ws.mkdir(exist_ok=True)
    tid = client.post('/api/v1/tasks',
                      json={'title': 'auto-extract case', 'workspace': str(ws)}).json()['id']
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': kind},
                   json={'content': content})
    assert r.status_code == 200, r.text
    return tid


def _set(tid, kind, state, force=False):
    return client.post(f'/api/v1/tasks/{tid}/doc/{kind}/status',
                       json={'state': state, 'force': force})


def test_auto_extract_on_review_transition(tmp_path):
    """推进到 review 自动提取：响应带汇总，评审点落到库里。"""
    tid = _mk(tmp_path)
    r = _set(tid, 'spec', 'review', force=True)
    assert r.status_code == 200, r.text
    info = r.json().get('review_extract')
    assert info and info.get('points', 0) > 0, info
    assert 'error' not in info, info

    pts = client.get('/api/v1/reviews/points', params={'task_id': tid}).json()
    assert pts['total'] >= info['points']
    # 决策焦点口径：带开放语义的项要留下，纯章节陈述不能进池。
    claims = [p.get('claim') or '' for p in pts['items']]
    assert any('tauMin' in c and '待确认' in c for c in claims), claims
    assert any('D-1' in c and '待定' in c for c in claims), claims
    assert all(p.get('kind') != 'section_gap' for p in pts['items'])


def test_auto_extract_is_idempotent(tmp_path):
    """自动提取后再手动 extract，点数不增长（dedup_key 判重）。"""
    tid = _mk(tmp_path)
    r = _set(tid, 'spec', 'review', force=True)
    n1 = r.json()['review_extract']['points']
    assert n1 > 0

    r2 = client.post('/api/v1/reviews/extract',
                     json={'task_id': tid, 'kinds': ['spec']})
    assert r2.status_code == 200, r2.text
    assert len(r2.json()['points']) == 0       # 全部命中 dedup_key，skipped
    assert r2.json()['skipped'] >= n1


def test_auto_extract_failure_does_not_block_status(tmp_path, monkeypatch):
    """提取抛异常时状态推进仍成功，失败原因进响应与事件。"""
    import mio_taskhub.api.review_meetings as rm

    def _boom(body, db):
        raise RuntimeError('extract probe boom')

    monkeypatch.setattr(rm, 'extract_points', _boom)
    tid = _mk(tmp_path)
    r = _set(tid, 'spec', 'review', force=True)
    assert r.status_code == 200, r.text
    info = r.json()['review_extract']
    assert info and 'extract probe boom' in info.get('error', ''), info
    # 文档状态确实推进了
    assert client.get(f'/api/v1/tasks/{tid}/doc/statuses').json()['statuses']['spec']['state'] == 'review'


def test_no_auto_extract_for_other_states(tmp_path):
    """requirement 直通 approved（无 review 态），不应触发评审提取。"""
    tid = _mk(tmp_path, kind='requirement')
    r = _set(tid, 'requirement', 'approved', force=True)
    assert r.status_code == 200, r.text
    assert r.json().get('review_extract') is None
