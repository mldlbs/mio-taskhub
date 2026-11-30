import { useState, useEffect, useCallback, useMemo } from 'react'
import { createPortal } from 'react-dom'
import { api } from '../api'
import { useOverlayStack } from '../lib/overlayStack'

const KIND_LABEL = {
  section_gap: '章节缺口', fr_contract: 'FR 契约', api_contract: 'API 契约',
  data_rule: '数据规则', risk_assumption: '风险假设', decision_point: '决策点',
  premise: '前提', nfr: '非功能', acceptance: '验收', error_contract: '错误契约',
  idempotency: '幂等', compat: '兼容', scope_boundary: '边界', functional: '功能', risk: '风险',
}
const RISK_LABEL = { high: '高', medium: '中', low: '低' }
const RISK_RANK = { high: 0, medium: 1, low: 2 }
const STATUS_LABEL = {
  candidate: '候选', shortlisted: '待评', discussing: '评审中',
  resolved: '已采纳', rejected: '已驳回', deferred: '已暂缓',
}
const TERMINAL = ['resolved', 'rejected', 'deferred']
const LIST_LIMIT = 10

// 无 brief 时仍能把文档切片翻译成一句人话问句。
function askFor(p) {
  const c = (p.claim || '').trim()
  const tail = c.length > 72 ? c.slice(0, 72) + '…' : c
  switch (p.kind) {
    case 'nfr': return `这条指标能作为验收标准吗？「${tail}」`
    case 'risk_assumption': return `这个风险假设成立吗？「${tail}」`
    case 'error_contract': return `错误码契约与调用方对齐了吗？「${tail}」`
    case 'fr_contract': return `这条需求的验收口径写清楚了吗？「${tail}」`
    case 'decision_point': return `这件事需要现在拍板吗？「${tail}」`
    case 'premise': return `这个前提已经验证过吗？「${tail}」`
    case 'api_contract': return `接口契约需要调整吗？「${tail}」`
    case 'acceptance': return `验收标准可执行吗？「${tail}」`
    case 'idempotency': return `幂等与重试边界清楚吗？「${tail}」`
    case 'compat': return `兼容性影响评估过了吗？「${tail}」`
    case 'data_rule': return `数据规则定义清楚了吗？「${tail}」`
    case 'section_gap': return `这处内容需要补充还是删掉？「${tail}」`
    default: return `这条内容你认可吗？「${tail}」`
  }
}

// 决策记录里的理由一律取用户批注原话（annotations.note）。
function noteOf(p) {
  const notes = (Array.isArray(p.annotations) ? p.annotations : [])
    .filter(a => a && a.type === 'note' && a.text)
  if (!notes.length) return p.reject_reason || '—'
  notes.sort((a, b) => String(b.at || '').localeCompare(String(a.at || '')))
  return notes[0].text
}

function decidedAt(p) {
  const notes = (Array.isArray(p.annotations) ? p.annotations : [])
    .filter(a => a && a.type === 'note' && a.text)
  if (!notes.length) return ''
  return notes.reduce((latest, a) => {
    const at = String(a.at || '')
    return at > latest ? at : latest
  }, '')
}

export default function ReviewMeetingPanel({ task, onClose }) {
  useOverlayStack(onClose)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [done, setDone] = useState(null)
  const [written, setWritten] = useState(null)
  const [points, setPoints] = useState([])
  const [meeting, setMeeting] = useState(null)
  const [draft, setDraft] = useState({})
  const [noteErr, setNoteErr] = useState({})
  const [expanded, setExpanded] = useState({})
  const [picked, setPicked] = useState({})
  // 本次会话裁决过的点：始终置顶保留，让用户立刻看到结论，不因 307 点里未裁决太多而被挤出列表。
  const [touched, setTouched] = useState([])

  const load = useCallback(async () => {
    if (!task?.id) return
    setLoading(true)
    try {
      const all = []
      let page = 1
      for (;;) {
        const d = await api.reviewPoints(task.id, { page, size: 200, sort: 'risk_level', order: 'desc' })
        all.push(...(d.items || []))
        if (all.length >= (d.total || 0) || !(d.items || []).length || page >= 20) break
        page++
      }
      // brief 优先，其次风险高低，其余保持后端返回顺序。
      const ordered = all.map((p, i) => ({ p, i })).sort((a, b) => {
        const ab = a.p.brief ? 0 : 1
        const bb = b.p.brief ? 0 : 1
        if (ab !== bb) return ab - bb
        const ar = RISK_RANK[a.p.risk_level] ?? 3
        const br = RISK_RANK[b.p.risk_level] ?? 3
        if (ar !== br) return ar - br
        return a.i - b.i
      }).map(x => x.p)
      setPoints(ordered)
      if (all.length) setError(null)
    } catch (e) {
      console.error('[ReviewMeetingPanel] load failed:', e)
      setError(e.message || '加载待拍板清单失败')
    } finally { setLoading(false) }
  }, [task?.id])

  useEffect(() => { load() }, [load])

  // 默认清单：本次刚裁决的点置顶（始终可见），再补未裁决点，最后用最近裁决点补足，最多 10 条。
  const visible = useMemo(() => {
    const byId = new Map(points.map(p => [p.id, p]))
    const touchedSet = new Set(touched)
    const justDecided = touched.map(id => byId.get(id)).filter(p => p && TERMINAL.includes(p.status))
    const undecided = points.filter(p => !TERMINAL.includes(p.status) && !touchedSet.has(p.id))
    const recent = points.filter(p => TERMINAL.includes(p.status) && !touchedSet.has(p.id))
      .slice().sort((a, b) => decidedAt(b).localeCompare(decidedAt(a)))
    return [...justDecided, ...undecided, ...recent].slice(0, LIST_LIMIT)
  }, [points, touched])

  const decidedCount = visible.filter(p => TERMINAL.includes(p.status) && touched.includes(p.id)).length
  const noPoints = !loading && !points.length

  const extract = async () => {
    setBusy(true); setError(null)
    try {
      await api.reviewExtract(task.id, { include_llm: false })
      await load()
    } catch (e) {
      console.error('[ReviewMeetingPanel] extract failed:', e)
      setError(e.message || '提取失败')
    } finally { setBusy(false) }
  }

  const openMeeting = async () => {
    setBusy(true); setError(null)
    try {
      const d = await api.reviewMeetingOpen(task.id, ['product', 'tech'])
      setMeeting({ id: d.discussion_id, point_count: d.point_count })
      setDone(`多人会议已开启（${d.discussion_id}），仍在本页逐条圈定。`)
      await load()
    } catch (e) {
      console.error('[ReviewMeetingPanel] open meeting failed:', e)
      setError(e.message || '开会失败')
    } finally { setBusy(false) }
  }

  const decide = async (p, action, reasonOverride) => {
    const reason = (reasonOverride ?? (draft[p.id] || '')).trim()
    if ((action === 'reject' || action === 'defer') && reason.length < 8) {
      setNoteErr(x => ({ ...x, [p.id]: `${action === 'reject' ? '驳回' : '暂缓'}需至少 8 字理由` }))
      return
    }
    const body = { action, reviewer: 'user' }
    if (reason) body.rationale = reason
    setBusy(true); setError(null)
    setNoteErr(x => ({ ...x, [p.id]: '' }))
    try {
      await api.reviewDecide(p.id, body)
      setTouched(x => x.includes(p.id) ? x : [...x, p.id])
      setDraft(x => ({ ...x, [p.id]: '' }))
      setPicked(x => ({ ...x, [p.id]: null }))
      await load()
    } catch (e) {
      console.error('[ReviewMeetingPanel] decide failed:', e)
      setError(e.message || '裁决失败')
    } finally { setBusy(false) }
  }

  // 圈定方案即采纳：方案 label+note 原样进入决策记录的批注。
  const pickOption = (p, option) => {
    setPicked(x => ({ ...x, [p.id]: option.label }))
    decide(p, 'confirm', `${option.label}：${option.note || ''}`)
  }

  const writeBack = async () => {
    setBusy(true); setError(null); setDone(null)
    try {
      const data = await api.reviewWriteBack(task.id, { reviewer: 'user' })
      setWritten(data.written || [])
      const skipped = data.skipped_kinds || []
      if (skipped.length) setDone(`已跳过无变更类别：${skipped.join('、')}`)
    } catch (e) {
      console.error('[ReviewMeetingPanel] write-back failed:', e)
      setError(e.message || '写回失败')
      setWritten(null)
    } finally { setBusy(false) }
  }

  return createPortal(
    <div className="overlay rm-overlay" role="dialog" aria-modal="true" aria-label="研发评审会" onClick={e => e.stopPropagation()}>
      <div className="rm-panel">
        <header className="rm-head">
          <div className="rm-head__lead">
            <span className="rm-head__mark">评审</span>
            <div className="rm-head__titles">
              <h3>研发评审会</h3>
              <p className="rm-head__sub" title={task.title}>{task.title}</p>
            </div>
          </div>
          <div className="rm-head__stats">
            <span className="rm-progress">
              本轮已定 <b>{decidedCount}</b> 条
              <span className="rm-progress__bar">
                <i style={{ width: `${Math.min(100, decidedCount / LIST_LIMIT * 100)}%` }} />
              </span>
            </span>
          </div>
          <button className="rm-close" onClick={onClose} aria-label="关闭">×</button>
        </header>

        <p className="rm-intro">这些是从文档里挑出来需要你拍板的事项，逐条圈定即可</p>
        {done && <div className="rm-done" role="status">{done}</div>}
        {error && <div className="rm-error" role="alert">{error}</div>}

        {noPoints ? (
          <div className="rm-stage">
            <p className="rm-stage__title">先从文档提取待拍板清单</p>
            <p className="rm-stage__desc">提取后逐条圈定即可，不必先开会。</p>
            <button className="btn btn--primary" disabled={busy} onClick={extract}>
              {busy ? '提取中…' : '先从文档提取待拍板清单'}
            </button>
          </div>
        ) : (
          <div className="rm-list">
            {loading && <div className="rm-empty">加载中…</div>}
            {!loading && visible.map((p, idx) => {
              const terminal = TERMINAL.includes(p.status)
              const brief = p.brief || {}
              const ask = brief.ask || askFor(p)
              const risk = RISK_LABEL[p.risk_level] || p.risk_level || '未定'
              const options = Array.isArray(brief.options) ? brief.options : []
              const seq = String(idx + 1).padStart(2, '0')

              if (terminal) {
                return (
                  <div key={p.id} className="rm-card is-done">
                    <div className="rm-card__seq mono">{seq}</div>
                    <div className="rm-done-row">
                      <span className={`rm-verdict__badge is-${p.status}`}>{STATUS_LABEL[p.status] || p.status}</span>
                      <span className="rm-done-row__ask">{ask}</span>
                      <span className="rm-done-row__note" title={noteOf(p)}>{noteOf(p)}</span>
                    </div>
                  </div>
                )
              }

              return (
                <div key={p.id} className="rm-card">
                  <div className="rm-card__seq mono">{seq}</div>
                  <div className="rm-card__body">
                    <div className="rm-card__top">
                      <span className="rm-tag rm-tag--kind">{KIND_LABEL[p.kind] || p.kind}</span>
                      <span className="rm-card__src">{p.source_doc?.kind} · {p.anchor}</span>
                    </div>
                    <div className="rm-card__ask">{ask}</div>
                    <div className="rm-card__riskline">
                      <span className={`rm-risk-chip is-${p.risk_level || 'low'}`}>风险 {risk}</span>
                      {brief.risk && <span className="rm-risk-note">{brief.risk}</span>}
                    </div>
                    {brief.why && <div className="rm-card__why">依据 · {brief.why}</div>}

                    {options.length > 0 && (
                      <div className="rm-options">
                        {options.map((o, i) => (
                          <button
                            key={i}
                            className={`rm-option${picked[p.id] === o.label ? ' is-picked' : ''}`}
                            disabled={busy}
                            onClick={() => pickOption(p, o)}
                          >
                            <b>{o.label}</b>
                            {o.note && <span>{o.note}</span>}
                          </button>
                        ))}
                      </div>
                    )}

                    <button
                      className="rm-card__fold"
                      onClick={() => setExpanded(x => ({ ...x, [p.id]: !x[p.id] }))}
                      aria-expanded={!!expanded[p.id]}
                    >
                      {expanded[p.id] ? '收起原文' : '查看原文'}
                    </button>
                    {expanded[p.id] && <div className="rm-card__quote">{p.quote}</div>}

                    <div className="rm-card__note">
                      <input
                        className="rm-note"
                        placeholder="写你的判断/理由，会原样写进决策记录"
                        value={draft[p.id] || ''}
                        onChange={e => {
                          setDraft(x => ({ ...x, [p.id]: e.target.value }))
                          setNoteErr(x => ({ ...x, [p.id]: '' }))
                        }}
                      />
                      {noteErr[p.id] && <span className="rm-note__error" role="alert">{noteErr[p.id]}</span>}
                      <div className="rm-acts">
                        <button className="rm-act rm-act--ok" disabled={busy} onClick={() => decide(p, 'confirm')}>采纳</button>
                        <button className="rm-act rm-act--danger" disabled={busy} onClick={() => decide(p, 'reject')}>驳回</button>
                        <button className="rm-act rm-act--warn" disabled={busy} onClick={() => decide(p, 'defer')}>暂缓</button>
                      </div>
                    </div>
                  </div>
                </div>
              )
            })}
          </div>
        )}

        <div className="rm-footbar">
          <button className="btn btn--primary" disabled={busy} onClick={writeBack}>
            {busy ? '处理中…' : '一键写回决策记录'}
          </button>
          <button className="rm-meeting-entry" disabled={busy} onClick={openMeeting}>多人会议（可选）</button>
          {meeting && <span className="rm-footbar__hint">会议 {meeting.id} · 仍在本页逐条圈定</span>}
          {written && written.length > 0 && (
            <div className="rm-written" role="status">
              <b>已写回：</b>
              {written.map((w, i) => (
                <span className="rm-written__item" key={i}>{w.kind} · {w.path}（{w.point_count} 点）</span>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>,
    document.body
  )
}
