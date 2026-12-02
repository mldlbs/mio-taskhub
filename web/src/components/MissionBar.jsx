import { useEffect, useState } from 'react'
import { api } from '../api'
import { fmtTime } from '../constants'

function useClock() {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 1000)
    return () => clearInterval(t)
  }, [])
  return now
}

function MissionSelect({ value, options, onChange, onClear, label, ariaLabel }) {
  return (
    <div className={`mission__select${value ? ' is-active' : ''}`}>
      <span className="mission__select-field">
        <select
          className="fsel"
          value={value || ''}
          onChange={onChange}
          aria-label={ariaLabel}
          title={value ? `${label}：${value}` : `全部${label}`}
        >
          <option value="">全部{label}</option>
          {options.map(o => <option key={o} value={o}>{o}</option>)}
        </select>
        <span className="mission__select-caret" aria-hidden="true">▾</span>
      </span>
      {value && (
        <button className="filter-clear" onClick={onClear} aria-label={`清除${label}筛选`} title={`清除${label}筛选`}>✕</button>
      )}
    </div>
  )
}

function CountToggle({ count, label, active, onToggle, title }) {
  return (
    <button
      className={`btn btn--ghost btn--sm mission__count${active ? ' is-on' : ''}`}
      onClick={onToggle}
      aria-pressed={active}
      aria-label={`${active ? '隐藏' : '显示'}${label}，共 ${count} 个`}
      title={title}
    >
      <span className="mission__count-flag" aria-hidden="true">{active ? '▾' : '▸'}</span>
      <span className="mission__count-num">{count}</span>
      <span className="mission__count-label">{label}</span>
    </button>
  )
}

function QueuePopover({ q, running, alerts }) {
  return (
    <div className="queue-capsule__pop" id="mission-queue-pop" role="dialog" aria-label="调度详情">
      <div className="queue-capsule__sec">
        <div className="queue-capsule__title">调度队列 · {q.length}（按优先级）</div>
        {q.length ? (
          <ol className="queue-capsule__list">
            {q.slice(0, 8).map(it => (
              <li key={it.id} className="queue-capsule__item"><span className="queue-capsule__p">P{it.priority}</span>{it.title}</li>
            ))}
          </ol>
        ) : <div className="queue-capsule__empty">暂无排队</div>}
        {q.length > 8 && <div className="queue-capsule__more">…还有 {q.length - 8} 个</div>}
      </div>
      {running.length > 0 && (
        <div className="queue-capsule__sec">
          <div className="queue-capsule__title">执行中 · {running.length}</div>
          <ul className="queue-capsule__list">
            {running.slice(0, 5).map(r => <li key={r.id} className="queue-capsule__item is-running"><span className="queue-capsule__dot" />{r.title}</li>)}
          </ul>
        </div>
      )}
      {alerts.length > 0 && (
        <div className="queue-capsule__sec is-alert">
          <div className="queue-capsule__title">告警 · {alerts.length}</div>
          {alerts.slice(0, 3).map((a, i) => <div key={i} className="queue-capsule__alert-row">⚠ {a.message}</div>)}
        </div>
      )}
    </div>
  )
}

// eslint-disable-next-line complexity
export default function MissionBar({ tasks, ws, lastSync, refreshing, onRefresh, onOpenModal,
                                     filter, onFilterChange, projectOptions, workspaceOptions,
                                     showCancelled, cancelledCount, onToggleCancelled,
                                     showNoise, noiseCount, onToggleNoise }) {
  const now = useClock()
  const total = tasks.length
  // 与 fmtTime 统一为 HH:MM；秒级刷新只影响当前时间显示，不引入第二套格式。
  const time = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`
  const [summary, setSummary] = useState(null)
  const [open, setOpen] = useState(false)
  useEffect(() => {
    let cancelled = false
    const fetch = () => api.boardSummary().then(d => { if (!cancelled) setSummary(d) }).catch(() => {})
    fetch()
    // 看板汇总改 30s（任务 613bc0ca · FR-5）：8s 一次在多标签页下把服务端
    // board/summary 端点打满（改前单次 1008ms），而汇总本身无秒级诉求。
    const t = setInterval(fetch, 30000)
    return () => { cancelled = true; clearInterval(t) }
  }, [])
  const q = summary?.ready_queue || []
  const running = summary?.running || []
  const alerts = summary?.alerts || []
  return (
    <header className="mission">
      <div className="mission__brand">
        <div>
          <h1 className="mission__name">MIO<em>·</em>HUB</h1>
          <span className="mission__sub">cross-agent task bus</span>
        </div>
      </div>

      {/* CROPS / AGENTS / TASK BUS 导航在父级 layout（App / Rail）渲染，不在本组件内；
          本组件只保证品牌区自身不换行、不挤压父级导航宽度。 */}
      <div className="mission__filters" role="group" aria-label="按项目/工作区筛选">
        <MissionSelect
          value={filter?.project}
          options={projectOptions}
          onChange={e => onFilterChange({ ...filter, project: e.target.value })}
          onClear={() => onFilterChange({ ...filter, project: '' })}
          label="项目"
          ariaLabel="按项目筛选"
        />
        <MissionSelect
          value={filter?.workspace}
          options={workspaceOptions}
          onChange={e => onFilterChange({ ...filter, workspace: e.target.value })}
          onClear={() => onFilterChange({ ...filter, workspace: '' })}
          label="工作区"
          ariaLabel="按工作区筛选"
        />
        {noiseCount > 0 && (
          <CountToggle
            count={noiseCount}
            label="机器任务"
            active={showNoise}
            onToggle={onToggleNoise}
            title="机器生成任务（创意引擎的想法评审 / 变更 / 溯因、洞察消费、自测任务）——默认隐藏，避免稀释真实决策"
          />
        )}
        {cancelledCount > 0 && (
          <CountToggle
            count={cancelledCount}
            label="已取消"
            active={showCancelled}
            onToggle={onToggleCancelled}
            title="显示/隐藏已取消任务"
          />
        )}
      </div>

      <div className="mission__right">
        <div className="clock" role="group" aria-label="工作区时间与任务总数">
          <span className="ws-tag" title={ws ? '工作区实时连接正常' : '工作区连接已断开'}>
            <span className={`ws-dot${ws ? ' is-live' : ' is-dead'}`} aria-hidden="true" />
            <span className={`ws-txt${ws ? ' is-live' : ' is-dead'}`}>{ws ? 'LIVE' : 'OFFLINE'}</span>
          </span>
          <span className="clock__time-wrap" title={`当前时间 ${time}`}>
            <time className="clock__time" dateTime={now.toISOString()}>{time}</time>
            <svg className="clock__icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
              <circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" />
            </svg>
          </span>
          <span className="clock__total" title="任务总数" aria-label={`任务总数 ${total}`}>×{total}</span>
        </div>

        <div className="queue-capsule">
          <button
            className={`queue-capsule__pill${alerts.length ? ' has-alert' : ''}`}
            onClick={() => setOpen(v => !v)}
            aria-expanded={open}
            aria-controls="mission-queue-pop"
            aria-label={`调度详情：队列 ${q.length}，运行 ${running.length}，告警 ${alerts.length}`}
          >
            <span className="queue-capsule__icon" aria-hidden="true">▤</span>
            <span className="queue-capsule__caption">调度</span>
            {q.length > 0 && (
              <span className="queue-capsule__metric">
                <span className="queue-capsule__num">{q.length}</span>
                <span className="queue-capsule__label">队列</span>
              </span>
            )}
            {running.length > 0 && (
              <span className="queue-capsule__metric">
                <span className="queue-capsule__num">{running.length}</span>
                <span className="queue-capsule__label">运行</span>
              </span>
            )}
            {alerts.length > 0 && (
              <span className="queue-capsule__alert" role="alert" title={`${alerts.length} 条告警`}>
                <span aria-hidden="true">⚠</span>
                <span className="queue-capsule__num">{alerts.length}</span>
              </span>
            )}
            <span className="queue-capsule__chev" aria-hidden="true">{open ? '▴' : '▾'}</span>
          </button>
          {open && <QueuePopover q={q} running={running} alerts={alerts} />}
        </div>

        <div className="sync" role="group" aria-label="数据同步">
          <span
            className="sync__txt"
            title="最近一次数据同步时间"
            aria-label={`最近同步 ${lastSync ? fmtTime(lastSync.toISOString()) : '未知'}`}
          >
            {lastSync ? `⟳ ${fmtTime(lastSync.toISOString())}` : '⟳ --:--'}
          </span>
          <button
            className="sync__btn"
            onClick={onRefresh}
            disabled={refreshing}
            aria-label={refreshing ? '正在刷新' : '手动刷新'}
            aria-busy={refreshing}
            title={refreshing ? '正在刷新' : '手动刷新'}
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" className={refreshing ? 'spin' : ''}>
              <path d="M21 12a9 9 0 11-2.64-6.36M21 3v6h-6" />
            </svg>
          </button>
        </div>

        <button
          className="btn btn--accent mag mission__create"
          onClick={onOpenModal}
          aria-label="新建任务"
          title="新建任务 (N)"
          onMouseMove={e => {
            const r = e.currentTarget.getBoundingClientRect()
            e.currentTarget.style.setProperty('--mx', ((e.clientX - r.left) / r.width - 0.5) * 2)
            e.currentTarget.style.setProperty('--my', ((e.clientY - r.top) / r.height - 0.5) * 2)
          }}
          onMouseLeave={e => {
            e.currentTarget.style.removeProperty('--mx')
            e.currentTarget.style.removeProperty('--my')
          }}
        >＋ 新建任务</button>
      </div>

    </header>
  )
}
