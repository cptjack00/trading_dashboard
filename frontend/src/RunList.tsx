import { useEffect, useState } from 'react'

export type RunStatus = 'live' | 'stopped' | 'crashed' | 'backtest' | 'unknown'

export type Run = {
  run_id: string
  // Display label, `<config> · MMDD-HHMM`; run_id stays the API key.
  name: string
  project: string
  run_type: string
  status: RunStatus
  started_at: number
  ended_at: number | null
  pnl: number
}

// Which runs exist barely changes minute to minute (a run starting/ending is
// a rare event, not a per-second one) - a live run's own PnL/equity updates
// via its Overview SSE stream instead, at a much faster cadence than this
// list needs. `refresh` lets the UI force an immediate rescan on demand.
const POLL_MS = 60_000
const PAGE_SIZE = 50

export type RunFilters = { project?: string; status?: RunStatus | ''; q?: string; date?: string }

export function useRuns(
  filters: RunFilters = {},
  // ponytail: 200 is the backend's own hard cap (`limit` maxes at 200) - a
  // caller that wants every run un-truncated (e.g. the topstrip totals)
  // passes that as pageSize instead of building a real "fetch everything"
  // path; revisit if a single operator's run count ever gets near it.
  pageSize: number = PAGE_SIZE,
): {
  runs: Run[]
  total: number
  loadMore: () => void
  refresh: () => void
} {
  const [runs, setRuns] = useState<Run[]>([])
  const [total, setTotal] = useState(0)
  const [limit, setLimit] = useState(pageSize)
  const [nonce, setNonce] = useState(0)
  const { project, status, q, date } = filters

  // A filter change starts back at page one instead of paging through a
  // stale, differently-scoped result set.
  useEffect(() => setLimit(pageSize), [project, status, q, date, pageSize])

  useEffect(() => {
    let cancelled = false
    async function load() {
      const params = new URLSearchParams({ limit: String(limit) })
      if (project) params.set('project', project)
      if (status) params.set('status', status)
      if (q) params.set('q', q)
      if (date) params.set('date', date)
      const res = await fetch(`/api/runs?${params}`)
      if (!res.ok || cancelled) return
      const data: Run[] = await res.json()
      const totalHeader = Number(res.headers.get('X-Total-Count'))
      if (!cancelled) {
        setRuns(data)
        setTotal(Number.isFinite(totalHeader) ? totalHeader : data.length)
      }
    }
    load()
    const poll = setInterval(load, POLL_MS)
    return () => {
      cancelled = true
      clearInterval(poll)
    }
  }, [nonce, limit, project, status, q, date])

  return { runs, total, loadMore: () => setLimit((n) => n + pageSize), refresh: () => setNonce((n) => n + 1) }
}

function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  return [h, m, s].map((n) => String(n).padStart(2, '0')).join(':')
}

function RunTicket({
  run,
  now,
  active,
  onSelect,
  selected,
  showCheckbox,
}: {
  run: Run
  now: number
  active?: boolean
  onSelect: (run: Run) => void
  selected?: boolean
  showCheckbox?: boolean
}) {
  const end = run.ended_at ?? now
  const duration = end - run.started_at

  function handleKeyDown(e: React.KeyboardEvent) {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      onSelect(run)
    }
  }

  return (
    <li
      className={`run-ticket channel-${run.project}${active ? ' active' : ''}${selected ? ' selected' : ''}`}
      onClick={() => onSelect(run)}
      onKeyDown={handleKeyDown}
      role="button"
      tabIndex={0}
    >
      {showCheckbox && (
        <span className={`ticket-check${selected ? ' checked' : ''}`} aria-hidden="true">
          {selected ? '✓' : ''}
        </span>
      )}
      <span className={`ticket-status ${run.status}`} aria-hidden="true" />
      <span className="ticket-main">
        <span className="ticket-name" title={run.run_id}>{run.name}</span>
        <span className="ticket-meta">
          <span className={`chip chip-project ${run.project}`}>{run.project}</span>
          {run.run_type === 'shadow' && <span className="chip chip-shadow">shadow</span>}
          <span className={`chip chip-status ${run.status}`}>{run.status}</span>
          {run.status !== 'backtest' && <span>{formatDuration(duration)}</span>}
        </span>
      </span>
      <span className={`ticket-pnl ${run.pnl > 0 ? 'pos' : run.pnl < 0 ? 'neg' : 'flat'}`}>
        {run.pnl >= 0 ? '+' : ''}
        {run.pnl.toFixed(2)}
      </span>
    </li>
  )
}

export default function RunList({
  runs,
  activeKey,
  onSelectRun,
  compareMode = false,
  selectedKeys,
  onToggleCompare,
}: {
  runs: Run[]
  activeKey?: string
  onSelectRun: (run: Run) => void
  compareMode?: boolean
  selectedKeys?: Set<string>
  onToggleCompare?: (run: Run) => void
}) {
  const [now, setNow] = useState(() => Date.now() / 1000)

  useEffect(() => {
    const tick = setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => clearInterval(tick)
  }, [])

  if (runs.length === 0) {
    return <p className="overview-empty">No runs yet.</p>
  }

  return (
    <ul className="run-list">
      {runs.map((run) => {
        const key = `${run.project}-${run.run_id}`
        return (
          <RunTicket
            key={key}
            run={run}
            now={now}
            active={activeKey === key}
            onSelect={compareMode ? onToggleCompare! : onSelectRun}
            selected={compareMode && (selectedKeys?.has(key) ?? false)}
            showCheckbox={compareMode}
          />
        )
      })}
    </ul>
  )
}
