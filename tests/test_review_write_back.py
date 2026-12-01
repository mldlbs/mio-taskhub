# -*- coding: utf-8 -*-
"""研发评审会产品化重构：人话 brief / 不开会裁决 / 批注原话 / 写回决策章节。

契约见 api/review_meetings.py §18.9。测试库由 conftest 隔离。
"""
import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from mio_taskhub.db import engine
from mio_taskhub.main import app
from mio_taskhub.models import DiscussionMessage, Event, ReviewPoint, Task

client = TestClient(app)

DOC = '''## 1. 文档信息

| 项 | 值 |
|---|---|
| 文档版本 | v1.0 |
| 状态 | approved |

## 2. 模块职责与边界

- 负责四级阈值的定义与校准；不负责前端渲染。

## 3. 详细设计

### 3.1 阈值定义

- FR-1 / 四级阈值定义 / 进入阈值、退出门槛、最短持续 τ
- NFR-1 超时 8s

### 3.2 待确认项

| 项 | 值 |
|---|---|
| 依赖 | iServer 主数据 |
| 待确认 | 换算关系未定版 |

### 3.3 一致口径

- 跨文档共有评审点：阈值口径需与运营确认

## 4. 待拍板决策

| 编号 | 待拍板事项 | 备选方案 | 建议 | 决策人 | 状态 |
|---|---|---|---|---|---|
| D-1 | 阈值超界返 400 还是 422 | 400 / 422 | 422 | 产品 | 待定 |

## 5. 风险假设

| 编号 | 假设 / 风险 | 若不成立的后果 | 验证方式 | 状态 |
|---|---|---|---|---|
| R-1 | 悲观锁按 tunnelCode 无死锁 | 并发写冲突 | 压测 100 并发 | 未验证 |
'''


def _mk_task(tmp_path):
    (tmp_path / 'spec.md').write_text(DOC, encoding='utf-8')
    with Session(engine) as s:
        t = Task(title='写回测试任务', workspace=str(tmp_path),
                 doc_paths={'spec': 'spec.md'},
                 doc_statuses={'spec': {'state': 'approved'}})
        s.add(t)
        s.commit()
        tid = t.id
    return tid


def _extract(tmp_path):
    tid = _mk_task(tmp_path)
    r = client.post('/api/v1/reviews/extract', json={'task_id': tid, 'kinds': ['spec']})
    assert r.status_code == 200, r.text
    with Session(engine) as s:
        ids = [p.id for p in s.query(ReviewPoint).filter_by(task_id=tid)
               .order_by(ReviewPoint.seq).all()]
    return tid, ids


def _force_candidate(ids):
    """FR-6 会把部分点自动 shortlist；测试里统一回退到 candidate 验证直裁。"""
    with Session(engine) as s:
        for pid in ids:
            p = s.get(ReviewPoint, pid)
            p.status = 'candidate'
            p.meeting_id = None
            s.add(p)
        s.commit()


def _why_has_source_fragment(why, claim, quote):
    frags = set()
    for src in (claim or '', quote or ''):
        for s in (src, src.lstrip('|-* `'), src.strip('|-* `')):
            if s:
                frags.add(s[:6])
                frags.add(s[:10])
    return any(f and f in why for f in frags)


class TestBrief:
    def test_brief_field_structure_in_api(self, tmp_path):
        tid, ids = _extract(tmp_path)
        items = client.get('/api/v1/reviews/points', params={'task_id': tid}).json()['items']
        assert items
        detail = client.get('/api/v1/reviews/points/' + ids[0]).json()
        brief = detail['brief']
        assert {'ask', 'risk', 'options', 'why', 'source'} <= set(brief)
        assert isinstance(brief['ask'], str) and brief['ask']
        assert isinstance(brief['risk'], str) and brief['risk']
        assert isinstance(brief['options'], list) and 2 <= len(brief['options']) <= 3
        for opt in brief['options']:
            assert {'label', 'note'} <= set(opt)
            assert opt['label'] and opt['note']
        assert isinstance(brief['why'], str) and brief['why']
        assert _why_has_source_fragment(brief['why'], detail['claim'], detail['quote'])
        assert {'kind', 'path', 'anchor'} <= set(brief['source'])
        assert brief['source']['kind'] == detail['source_doc']['kind']
        assert brief['source']['path'] == detail['source_doc']['path']

    def test_build_brief_kind_specific_and_topic(self):
        from mio_taskhub.api.review_meetings import build_brief

        nfr = ReviewPoint(kind='nfr', claim='NFR-1 超时 8s', quote='超时 8s',
                          source_kind='spec', source_path='spec.md', anchor='3.1')
        b = build_brief(nfr)
        assert b['ask'] == 'NFR-1 超时 8s'  # 所有 kind 的事项列统一用原文命题
        assert '验收无依据' in b['risk']  # kind 语义仍在 risk/options，不丢
        assert '8s' in ' '.join(o['label'] + o['note'] for o in b['options'])
        assert '超时 8s' in b['why']
        assert b['source'] == {'kind': 'spec', 'path': 'spec.md', 'anchor': '3.1'}

        decision = ReviewPoint(kind='decision_point', claim='换算关系未定版',
                               quote='换算关系未定版')
        db = build_brief(decision)
        assert db['ask'] == '换算关系未定版'
        assert '延后' in ' '.join(o['label'] for o in db['options'])

        err = ReviewPoint(kind='error_contract', claim='错误码 422 口径', quote='错误码 422')
        eb = build_brief(err)
        assert eb['ask'] == '错误码 422 口径'
        assert '对齐' in eb['risk']
        assert '422' in ' '.join(o['label'] + o['note'] for o in eb['options'])

        gap_claim = '解析在 Java 侧生成点位清单时完成，结果固化缓存；运行时直接用海康码，不依赖国标码。'
        gap = ReviewPoint(kind='section_gap', claim=gap_claim, quote=gap_claim,
                          source_kind='spec', source_path='spec.md', anchor='需求修订 列L4')
        gb = build_brief(gap)
        assert gb['ask'] == gap_claim
        assert '章节缺口要不要' not in gb['ask']


class TestDecideWithoutMeeting:
    def test_candidate_can_decide_without_dirty_message(self, tmp_path):
        tid, ids = _extract(tmp_path)
        _force_candidate(ids)
        r = client.post('/api/v1/reviews/points/' + ids[0] + '/decide',
                        json={'action': 'confirm', 'rationale': '确认按当前口径定稿'})
        assert r.status_code == 200, r.text
        assert r.json()['status'] == 'resolved'
        assert r.json()['message_id'] is None
        with Session(engine) as s:
            assert s.query(DiscussionMessage).filter(
                DiscussionMessage.discussion_id == '').count() == 0

    def test_rationale_stored_as_note_verbatim(self, tmp_path):
        tid, ids = _extract(tmp_path)
        _force_candidate(ids)
        rationale = '这是评审人的批注原话不要改'
        r = client.post('/api/v1/reviews/points/' + ids[0] + '/decide', json={
            'action': 'confirm', 'reviewer': 'alice', 'rationale': rationale,
        })
        assert r.status_code == 200, r.text
        with Session(engine) as s:
            p = s.get(ReviewPoint, ids[0])
            notes = [a for a in (p.annotations or [])
                     if isinstance(a, dict) and a.get('type') == 'note']
            assert notes
            assert notes[-1]['text'] == rationale
            assert notes[-1]['author'] == 'alice'
            assert notes[-1]['at']

        # reject/defer 的 ≥8 字理由校验仍生效
        short = client.post('/api/v1/reviews/points/' + ids[1] + '/decide',
                            json={'action': 'reject', 'rationale': '短'})
        assert short.status_code == 422
        long = client.post('/api/v1/reviews/points/' + ids[1] + '/decide',
                           json={'action': 'reject', 'rationale': '该点已被认证层完整覆盖无需改动'})
        assert long.status_code == 200, long.text
        with Session(engine) as s:
            p = s.get(ReviewPoint, ids[1])
            assert p.reject_reason == '该点已被认证层完整覆盖无需改动'


    def test_terminal_point_can_backfill_decision_without_changing_verdict(self, tmp_path):
        tid, ids = _extract(tmp_path)
        _force_candidate(ids)
        confirm = client.post('/api/v1/reviews/points/' + ids[0] + '/decide',
                              json={'action': 'confirm', 'reviewer': 'alice',
                                    'rationale': '原始裁决理由保持不动'})
        assert confirm.status_code == 200, confirm.text
        with Session(engine) as s:
            p0 = s.get(ReviewPoint, ids[0])
            before = {'status': p0.status, 'reviewer': p0.reviewer,
                      'decided_at': p0.decided_at,
                      'notes': list(p0.annotations or [])}

        options = [{'label': '按用户拍板口径执行', 'note': '补建实体，不改结论'}]
        back = client.post('/api/v1/reviews/points/' + ids[0] + '/decide',
                           json={'action': 'decide', 'reviewer': 'alice',
                                 'options': options, 'rationale': '这条不应被追加进批注'})
        assert back.status_code == 200, back.text
        decision_id = back.json()['decision_id']
        assert decision_id

        with Session(engine) as s:
            p1 = s.get(ReviewPoint, ids[0])
            assert p1.decision_id == decision_id
            assert p1.status == before['status']
            assert p1.reviewer == before['reviewer']
            assert p1.decided_at == before['decided_at']
            assert p1.annotations == before['notes']  # 补建不追加批注
            ev = s.query(Event).filter(Event.type == 'review_decided',
                                       Event.entity_id == ids[0]).all()
            assert any(json.loads(e.payload or '{}').get('backfill') for e in ev)

        # 已有 Decision 的终态点重复补建 → 409
        again = client.post('/api/v1/reviews/points/' + ids[0] + '/decide',
                            json={'action': 'decide', 'reviewer': 'alice', 'options': options})
        assert again.status_code == 409


class TestWriteBack:
    def _prepare(self, tmp_path):
        tid, ids = _extract(tmp_path)
        _force_candidate(ids)
        r1 = '批注原话按四级阈值定稿'
        r2 = '驳回理由该点已被认证层完整覆盖无需改动'
        a = client.post('/api/v1/reviews/points/' + ids[0] + '/decide',
                        json={'action': 'confirm', 'rationale': r1})
        b = client.post('/api/v1/reviews/points/' + ids[1] + '/decide',
                        json={'action': 'reject', 'rationale': r2})
        assert a.status_code == 200 and b.status_code == 200
        return tid, ids, (r1, r2)

    def test_generate_and_replace_section(self, tmp_path):
        tid, ids, (r1, r2) = self._prepare(tmp_path)
        resp = client.post('/api/v1/reviews/' + tid + '/write-back',
                           json={'kinds': ['spec'], 'reviewer': 'user'})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body['task_id'] == tid
        assert body['written'] and body['written'][0]['kind'] == 'spec'
        assert body['written'][0]['point_count'] == 2
        assert body['written'][0]['path'] == 'spec.md'
        assert body['decision_record']
        assert body['skipped_kinds'] == []

        path = tmp_path / 'spec.md'
        text = path.read_text(encoding='utf-8')
        assert text.count('## 评审决策记录') == 1
        assert '由研发评审会自动生成，理由为评审人批注原话' in text
        assert '| 编号 | 待拍板事项 | 结论 | 理由 | Decision | 出处 |' in text
        assert '| — | spec ·' in text  # confirm/reject 无 Decision 实体，显示占位
        assert ids[0] in text and ids[1] in text
        assert '采纳' in text and '驳回' in text
        assert r1 in text and r2 in text
        assert 'spec ·' in text
        with Session(engine) as s:
            gap_claim = s.get(ReviewPoint, ids[0]).claim
        assert gap_claim in text  # section_gap 的事项列用原文命题，不是通用问句
        # 原文档正文仍在（追加而非覆盖全文）
        assert '## 1. 文档信息' in text

        # 二次写回：同章节被替换，不重复追加
        resp2 = client.post('/api/v1/reviews/' + tid + '/write-back',
                            json={'kinds': ['spec']})
        assert resp2.status_code == 200, resp2.text
        text2 = path.read_text(encoding='utf-8')
        assert text2.count('## 评审决策记录') == 1
        assert r1 in text2 and r2 in text2

    def test_write_back_shows_decision_id_for_decide_action(self, tmp_path):
        tid, ids = _extract(tmp_path)
        _force_candidate(ids)
        options = [{'label': '按当前口径定稿', 'note': '验证 Decision 关联'}]
        r = client.post('/api/v1/reviews/points/' + ids[0] + '/decide',
                        json={'action': 'decide', 'options': options,
                              'rationale': '转 Decision 验证写回关联'})
        assert r.status_code == 200, r.text
        decision_id = r.json()['decision_id']
        assert decision_id

        resp = client.post('/api/v1/reviews/' + tid + '/write-back',
                           json={'kinds': ['spec']})
        assert resp.status_code == 200, resp.text
        text = (tmp_path / 'spec.md').read_text(encoding='utf-8')
        assert decision_id in text  # action=decide 的 Decision id 进入写回表格

    def test_write_back_emits_event_and_skipped_kinds(self, tmp_path):
        tid, ids, (r1, r2) = self._prepare(tmp_path)
        resp = client.post('/api/v1/reviews/' + tid + '/write-back',
                           json={'kinds': ['spec', 'api']})
        assert resp.status_code == 200, resp.text
        assert resp.json()['skipped_kinds'] == ['api']
        with Session(engine) as s:
            ev = s.query(Event).filter(Event.type == 'review_write_back',
                                       Event.entity_id == tid).all()
            assert ev
            assert 'written' in (ev[-1].payload or '')

    def test_write_back_all_kinds_when_kinds_omitted(self, tmp_path):
        tid, ids, (r1, r2) = self._prepare(tmp_path)
        resp = client.post('/api/v1/reviews/' + tid + '/write-back', json={})
        assert resp.status_code == 200, resp.text
        assert [w['kind'] for w in resp.json()['written']] == ['spec']

    def test_no_terminal_points_returns_422(self, tmp_path):
        tid, ids = _extract(tmp_path)
        resp = client.post('/api/v1/reviews/' + tid + '/write-back',
                           json={'kinds': ['spec']})
        assert resp.status_code == 422
        assert '先逐条给出结论再写回' in resp.json()['detail']
