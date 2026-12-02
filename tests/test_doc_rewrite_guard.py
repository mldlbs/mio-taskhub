"""已批准文档改写保护（P0#1，2026-12-02）。

历史缺陷：PUT /doc 对处于 approved/accepted/released 等状态的文档照写不误，
状态还停在「已批准」——DB 说批准过，文件内容已是另一份，审计口径分叉。
修复：改写已流转文档时自动回退到初始态，前后 sha256 指纹与状态迁移写事件留痕；
内容未变（幂等 PUT）不回退，避免挡住 agent 正常写入。
"""
from hashlib import sha256

from fastapi.testclient import TestClient

from mio_taskhub.main import app

client = TestClient(app)

GOOD_SPEC = """# Spec
## 文档信息
| 项 | 值 |
|---|---|
| 文档版本 | v0.1 |
| 最后更新 | 2026-09-23 |
| 状态 | draft |
| 负责人 | 张三 |
| 适用范围 | 登录模块 |
## 1. 模块职责与边界
做登录。
## 2. 详细设计
用 JWT。
## 3. 待拍板决策
| 编号 | 待拍板事项 | 备选方案 | 建议 | 决策人 | 状态 |
|---|---|---|---|---|---|
| D-1 | token 有效期 | 2h / 8h | 2h | 张三 | 待定 |
## 4. 风险假设
| 编号 | 假设 / 风险 | 若不成立的后果 | 验证方式 | 状态 |
|---|---|---|---|---|
| R-1 | JWT 库兼容 | 选型返工 | 跑 smoke | 未验证 |
"""


def _mk_with_doc(tmp_path, kind, content):
    ws = tmp_path / 'ws'
    ws.mkdir(parents=True, exist_ok=True)
    tid = client.post('/api/v1/tasks',
                      json={'title': 'rewrite guard', 'workspace': str(ws)}).json()['id']
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': kind},
                   json={'content': content})
    assert r.status_code == 200, r.text
    return tid


def _state(tid, kind):
    return client.get(f'/api/v1/tasks/{tid}/doc/statuses').json()['statuses'][kind]['state']


def _doc_text(tmp_path, tid, kind='spec'):
    """读磁盘上的当前正文——注意 set_doc_status 会自动改写「文档信息」节，
    所以已批准文档的内容与原 PUT 进来的内容并不相同。"""
    return (tmp_path / 'ws' / 'docs' / 'taskhub' / tid / f'{kind}.md').read_text(
        encoding='utf-8')


def _rewrite_events():
    return [e for e in client.get('/api/v1/events', params={'after_seq': 0})
            .json()['events'] if e['type'] == 'task_doc_rewrite']


def test_approved_doc_rewrite_resets_state_and_logs_fingerprints(tmp_path):
    """已批准文档改写 → 状态回退 draft + 前后 sha256 事件留痕。"""
    tid = _mk_with_doc(tmp_path, 'spec', GOOD_SPEC)
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'review'}).status_code == 200
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'approved'}).status_code == 200
    assert _state(tid, 'spec') == 'approved'

    before = _doc_text(tmp_path, tid)   # 含状态推进自动写入的 approved/v0.2/时间戳
    assert '| 状态 | approved |' in before
    changed = before.replace('用 JWT。', '用 JWT + 刷新令牌。')
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
                   json={'content': changed, 'overwrite': True})
    assert r.status_code == 200, r.text
    reset = r.json()['state_reset']
    assert reset['from'] == 'approved' and reset['to'] == 'draft'
    assert reset['before_sha256'] == sha256(before.encode('utf-8')).hexdigest()
    assert reset['after_sha256'] == sha256(changed.encode('utf-8')).hexdigest()
    assert _state(tid, 'spec') == 'draft'

    evs = [e for e in _rewrite_events() if e['entity_id'] == tid]
    assert len(evs) == 1, evs
    assert evs[0]['payload']['from_state'] == 'approved'
    assert evs[0]['payload']['to_state'] == 'draft'
    assert evs[0]['payload']['before_sha256'] == reset['before_sha256']


def test_idempotent_rewrite_does_not_reset(tmp_path):
    """重复 PUT 相同内容不算改写，不把状态打回（agent 幂等重试场景）。"""
    tid = _mk_with_doc(tmp_path, 'spec', GOOD_SPEC)
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'review'}).status_code == 200
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'approved'}).status_code == 200
    # 用磁盘当前内容再 PUT 一次才是真幂等（原 GOOD_SPEC 已被状态推进改写过）
    current = _doc_text(tmp_path, tid)
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
                   json={'content': current, 'overwrite': True})
    assert r.status_code == 200, r.text
    assert r.json()['state_reset'] is None
    assert _state(tid, 'spec') == 'approved'
    assert not [e for e in _rewrite_events() if e['entity_id'] == tid]


def test_draft_doc_rewrite_keeps_state(tmp_path):
    """初始态文档改写不需要回退（本来就没批准过）。"""
    tid = _mk_with_doc(tmp_path, 'spec', GOOD_SPEC)
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
                   json={'content': GOOD_SPEC.replace('用 JWT。', '用 OAuth。'),
                         'overwrite': True})
    assert r.status_code == 200, r.text
    assert r.json()['state_reset'] is None
    assert _state(tid, 'spec') == 'draft'


def test_append_to_approved_doc_also_resets(tmp_path):
    """append 同样改变正文，也要回退状态。"""
    tid = _mk_with_doc(tmp_path, 'spec', GOOD_SPEC)
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'review'}).status_code == 200
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'approved'}).status_code == 200
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
                   json={'content': '\n补充：刷新令牌 30 分钟过期。', 'mode': 'append'})
    assert r.status_code == 200, r.text
    assert r.json()['state_reset']['from'] == 'approved'
    assert _state(tid, 'spec') == 'draft'


def test_rewrite_then_quality_gate_must_be_passed_again(tmp_path):
    """回退后不能直跳 approved：必须重新过 review 与质量门。"""
    tid = _mk_with_doc(tmp_path, 'spec', GOOD_SPEC)
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'approved', 'force': True}).status_code == 422  # 不能跳 review
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'review'}).status_code == 200
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'approved'}).status_code == 200

    client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'spec'},
               json={'content': '# Spec\n## 模块职责与边界\n<!-- 没写 -->',
                     'overwrite': True})
    assert _state(tid, 'spec') == 'draft'
    r = client.post(f'/api/v1/tasks/{tid}/doc/spec/status', json={'state': 'approved'})
    assert r.status_code == 422  # 跳 review + 空心文档，双重拦截
    r2 = client.post(f'/api/v1/tasks/{tid}/doc/spec/status', json={'state': 'review'})
    assert r2.status_code == 422, r2.text
    assert 'quality gate' in str(r2.json()['detail'])


def test_scaffold_overwrite_resets_approved_doc(tmp_path):
    """scaffold overwrite=true 重置已批准文档，同样回退状态并留痕。"""
    tid = _mk_with_doc(tmp_path, 'spec', GOOD_SPEC)
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'review'}).status_code == 200
    assert client.post(f'/api/v1/tasks/{tid}/doc/spec/status',
                       json={'state': 'approved'}).status_code == 200
    r = client.post(f'/api/v1/tasks/{tid}/docs/scaffold',
                    json={'kinds': ['spec'], 'overwrite': True})
    assert r.status_code == 200, r.text
    resets = r.json()['state_resets']
    assert any(x['kind'] == 'spec' and x['from'] == 'approved' and x['to'] == 'draft'
               for x in resets), resets
    assert _state(tid, 'spec') == 'draft'
    assert [e for e in _rewrite_events() if e['entity_id'] == tid]


def test_no_lifecycle_kind_has_no_state_reset(tmp_path):
    """无生命周期的 kind（architecture）改写不产生状态回退。"""
    tid = _mk_with_doc(tmp_path, 'architecture', '# Arch\n## 总体架构\n分层。')
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': 'architecture'},
                   json={'content': '# Arch\n## 总体架构\n微服务。', 'overwrite': True})
    assert r.status_code == 200, r.text
    assert r.json()['state_reset'] is None
