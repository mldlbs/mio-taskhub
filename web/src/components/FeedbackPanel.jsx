/** 反馈面板：直连公网反馈端点，不经过 taskhub 后端，也不需要鉴权头。 */
import { useState } from 'react'

const FEEDBACK_URL = 'https://crlkcloud.cyou/feedback/api/feedback'
const FEEDBACK_SITE_ID = 'mio-taskhub'

export default function FeedbackPanel() {
  const [fbType, setFbType] = useState('bug')
  const [fbMsg, setFbMsg] = useState('')
  const [fbState, setFbState] = useState('') // '' | 'sending' | 'ok' | 'err'
  const [fbHint, setFbHint] = useState('')

  async function submitFeedback(e) {
    e.preventDefault()
    const message = fbMsg.trim()
    if (!message) { setFbState('err'); setFbHint('请先填写反馈内容'); return }
    setFbState('sending'); setFbHint('')
    const ctrl = new AbortController()
    const timer = setTimeout(() => ctrl.abort(), 10000)
    try {
      const r = await fetch(FEEDBACK_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ site_id: FEEDBACK_SITE_ID, type: fbType, message }),
        signal: ctrl.signal,
      })
      const data = await r.json().catch(() => ({}))
      if (!r.ok || data.success !== true) throw new Error(data.message || `提交失败 (${r.status})`)
      setFbState('ok'); setFbHint(data.message || '已收到，感谢反馈'); setFbMsg('')
    } catch (err) {
      setFbState('err')
      setFbHint(err?.name === 'AbortError' ? '请求超时，请检查网络后重试' : (err?.message || String(err)))
    } finally {
      clearTimeout(timer)
    }
  }

  return (
    <>
      <h3 className="mio-sec">反馈</h3>
      <form onSubmit={submitFeedback}>
        <div className="field">
          <label className="field__label" htmlFor="fb-type">类型</label>
          <select id="fb-type" value={fbType} onChange={e => setFbType(e.target.value)}>
            <option value="bug">问题反馈</option>
            <option value="feature">功能建议</option>
            <option value="other">其他</option>
          </select>
        </div>
        <div className="field">
          <label className="field__label" htmlFor="fb-msg">内容</label>
          <textarea
            id="fb-msg"
            rows={4}
            maxLength={2000}
            placeholder="描述问题或建议，尽量说明复现步骤与期望结果"
            value={fbMsg}
            onChange={e => setFbMsg(e.target.value)}
          />
        </div>
        <div className="settings-actions">
          <button className="btn btn--primary" type="submit" disabled={fbState === 'sending' || !fbMsg.trim()}>
            {fbState === 'sending' ? '提交中…' : '提交反馈'}
          </button>
        </div>
        {fbHint && (
          <p className={fbState === 'err' ? 'update-banner__err' : 'detail-muted'} role="status">
            {fbHint}
          </p>
        )}
      </form>
    </>
  )
}
