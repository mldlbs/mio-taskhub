"""跨文档「待拍板决策」D 编号一致性校验。

回归背景（2026-12-02）：requirement 定 D-1~D-5（流量口径/敏感目标/σ阈值/
T 分母/下河路径），次日写 spec 时未回读，独立重排成另一份 D-1~D-5——
同一 D-4 在两文档里分别是「T 分母」与「下河路径」，D-5 同理互换，
且 spec 缺 T 分母、requirement 缺填报 SLA。单文档质量门全绿漏掉了这个问题。
"""

from mio_taskhub.doc_quality import (
    check_decision_consistency,
    decision_table,
)


def _doc(rows):
    body = '\n'.join(f'| {did} | {matter} |' for did, matter in rows)
    return f'## 待拍板决策\n| 编号 | 待拍板事项 |\n|---|---|\n{body}\n'


REQ_ROWS = [('D-1', '流量口径'), ('D-2', '敏感目标'), ('D-3', 'σ 阈值'),
            ('D-4', 'T 分母'), ('D-5', '下河路径')]


def test_decision_table_parses_numbered_rows():
    """只取 D-n 编号行，表头/分隔行/无编号行不算。"""
    content = ('## 待拍板决策\n| 编号 | 事项 |\n|---|---|\n'
               '| D-1 | 流量口径 |\n| 说明 | 不是编号 |\n')
    assert decision_table(content) == {'D-1': '流量口径'}
    assert decision_table('## 其他\n- D-9 不在表格里') == {}


def test_spec_d_number_mismatch_is_detected():
    """用户实测场景：D-4/D-5 错位 + spec 塞入未登记编号。"""
    req = _doc(REQ_ROWS)
    spec = _doc([('D-1', '流量口径'), ('D-2', '敏感目标'), ('D-3', 'σ 阈值'),
                 ('D-4', '下河路径'), ('D-5', '填报 SLA')])
    out = check_decision_consistency({'requirement': req, 'spec': spec})
    assert out['checked'] is True
    assert len(out['errors']) == 2, out['errors']
    assert any('D-4' in e and 'T 分母' in e and '下河路径' in e for e in out['errors'])
    assert any('D-5' in e and '下河路径' in e and '填报 SLA' in e for e in out['errors'])


def test_aligned_documents_pass():
    """编号与事项一致 → 无错误。"""
    req = _doc(REQ_ROWS)
    spec = _doc(REQ_ROWS[:3])     # spec 只引用前三，也算对齐（不是擅自从 D-4 重排）
    out = check_decision_consistency({'requirement': req, 'spec': spec})
    assert out['checked'] is True and out['errors'] == []


def test_new_number_without_authoritative_source_fails():
    """spec 新增 D-6 但 requirement 没登记 → 编号空间漂移。"""
    req = _doc(REQ_ROWS)
    spec = _doc([*REQ_ROWS, ('D-6', '新增项')])
    out = check_decision_consistency({'requirement': req, 'spec': spec})
    assert len(out['errors']) == 1
    assert 'D-6' in out['errors'][0] and '未在 requirement 登记' in out['errors'][0]


def test_formatting_difference_is_not_a_mismatch():
    """空白、标点、markdown 修饰差异不算含义不一致。"""
    req = _doc([('D-1', 'σ 阈值')])
    spec = _doc([('D-1', '**σ阈值**')])
    out = check_decision_consistency({'requirement': req, 'spec': spec})
    assert out['errors'] == []


def test_no_authoritative_table_is_reported():
    """D10：requirement 文档存在但没有 D 表，spec 却另起 D-1 → error。

    requirement 文档完全不存在时放行（历史任务/只写 spec），但文档存在
    却没写权威表，就是「另起编号空间」的实锤，不能静默跳过。
    """
    out = check_decision_consistency({
        'requirement': '# 需求\n## 功能需求\n- FR-1 ...',
        'spec': _doc([('D-1', '某项')]),
    })
    assert out['checked'] is True
    assert any('requirement 没有权威 D 表' in e for e in out['errors'])
    # 文档完全不存在仍不误报
    out2 = check_decision_consistency({'spec': _doc([('D-1', '某项')])})
    assert out2['checked'] is False and out2['errors'] == []


def test_non_decision_documents_are_skipped():
    """api/test 等没有决策表的文档自动跳过，不会因为空表误报。"""
    req = _doc(REQ_ROWS)
    out = check_decision_consistency({
        'requirement': req,
        'api': '# 接口契约\n## 接口清单\n| ... |',
        'test': '# 测试\n## 用例清单\n| ... |',
    })
    assert out['errors'] == []
    assert set(out['per_doc']) == {'requirement'}


# ── 门控接入（端到端）─────────────────────────────────────────────────────
from fastapi.testclient import TestClient

from mio_taskhub.main import app

client = TestClient(app)


def _mk_task(tmp_path):
    ws = tmp_path / 'ws'
    ws.mkdir(exist_ok=True)
    tid = client.post('/api/v1/tasks',
                      json={'title': 'D-table case', 'workspace': str(ws)}).json()['id']
    return tid, ws


def _put(tid, kind, content):
    r = client.put(f'/api/v1/tasks/{tid}/doc', params={'kind': kind},
                   json={'content': content})
    assert r.status_code == 200, r.text
    return r


def _set(tid, kind, state, force=False):
    return client.post(f'/api/v1/tasks/{tid}/doc/{kind}/status',
                       json={'state': state, 'force': force})


def test_mismatched_d_table_blocks_review(tmp_path):
    """D-4/D-5 错位时推进 spec 到 review 被 422 拦下，错误里点名两个编号。"""
    tid, _ = _mk_task(tmp_path)
    _put(tid, 'requirement', _doc(REQ_ROWS))
    _put(tid, 'spec', _doc([('D-1', '流量口径'), ('D-4', '下河路径'),
                            ('D-5', '填报 SLA')]))
    r = _set(tid, 'spec', 'review', force=True)  # force 只绕质量门，一致性门照常
    assert r.status_code == 422, r.text
    detail = r.json()['detail']
    assert 'D-4' in detail['message'] or 'D-4' in str(detail)
    errs = detail['decision_consistency']['errors']
    assert len(errs) == 2 and any('D-4' in e for e in errs) and any('D-5' in e for e in errs)


def test_aligned_d_table_passes_review(tmp_path):
    """编号对齐时推进正常；响应带 decision_consistency 汇总。"""
    tid, _ = _mk_task(tmp_path)
    _put(tid, 'requirement', _doc(REQ_ROWS))
    _put(tid, 'spec', _doc(REQ_ROWS[:3]))
    r = _set(tid, 'spec', 'review', force=True)
    assert r.status_code == 200, r.text
    dc = r.json()['decision_consistency']
    assert dc['checked'] is True and dc['errors'] == []


def test_quality_report_exposes_d_consistency(tmp_path):
    """质量报告单列 decision_consistency，不混进单文档 score。"""
    tid, _ = _mk_task(tmp_path)
    _put(tid, 'requirement', _doc(REQ_ROWS))
    _put(tid, 'spec', _doc([('D-4', '下河路径'), ('D-5', '填报 SLA')]))
    r = client.get(f'/api/v1/tasks/{tid}/doc/quality')
    assert r.status_code == 200, r.text
    dc = r.json()['decision_consistency']
    assert dc['checked'] is True and len(dc['errors']) == 2
    # 一致性结论独立成一栏：单文档 errors 里不该混进 D 编号错位（那是跨文档的）
    for kind in ('requirement', 'spec'):
        assert all('D-4' not in e and 'D-5' not in e
                   for e in r.json()['docs'][kind].get('errors') or [])
