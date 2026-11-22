import { useCallback, useEffect, useState } from 'react'
import ConfigRoots from './ConfigRoots'
import NewRun from './NewRun'
import { PnLReportsPanel, PnLReportView, type PnLReport } from './PnLReports'
import RunComparison from './RunComparison'
import RunList, { useRuns, type Run, type RunStatus } from './RunList'
import RunOverview from './RunOverview'
import Topstrip from './Topstrip'

function runKey(run: Run): string {
  return `${run.project}-${run.run_id}`
}

// Debounces the value fed to the backend query, not the input's own display -
// the input always shows exactly what was typed; only the (network-triggering)
// value it feeds downstream lags behind by `delayMs`.
function useDebounced<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value)
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs)
    return () => clearTimeout(timer)
  }, [value, delayMs])
  return debounced
}

type AuthState = 'checking' | 'authenticated' | 'anonymous'

async function checkSession(): Promise<boolean> {
  const res = await fetch('/api/session')
  return res.ok
}

function Login({ onLoggedIn }: { onLoggedIn: () => void }) {
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    setSubmitting(true)
    setError(null)
    const res = await fetch('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password }),
    })
    setSubmitting(false)
    if (res.ok) {
      onLoggedIn()
    } else {
      setError('Incorrect password')
    }
  }

  return (
    <main className="login">
      <form onSubmit={handleSubmit}>
        <h1>Signal Deck</h1>
        <label htmlFor="password">Shared secret</label>
        <input
          id="password"
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          autoFocus
        />
        {error && <p role="alert">{error}</p>}
        <button type="submit" disabled={submitting || !password}>
          Log in
        </button>
      </form>
    </main>
  )
}

const RUN_PROJECTS = ['rustle', 'ticktrader'] as const
const RAIL_WIDTH_STORAGE_KEY = 'signal_deck_rail_width'
const RAIL_DEFAULT_WIDTH = 340
const RAIL_MIN_WIDTH = 240
const RAIL_MAX_WIDTH = 720

function clampRailWidth(w: number): number {
  return Math.min(RAIL_MAX_WIDTH, Math.max(RAIL_MIN_WIDTH, Math.round(w)))
}

function loadInitialRailWidth(): number {
  try {
    const raw = localStorage.getItem(RAIL_WIDTH_STORAGE_KEY)
    if (raw) {
      const parsed = Number(raw)
      if (Number.isFinite(parsed)) return clampRailWidth(parsed)
    }
  } catch {
    // ignore storage errors
  }
  return RAIL_DEFAULT_WIDTH
}

function toLocalIsoDate(d: Date): string {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function shiftDate(isoDate: string, deltaDays: number): string {
  const base = isoDate ? new Date(`${isoDate}T12:00:00`) : new Date()
  base.setDate(base.getDate() + deltaDays)
  return toLocalIsoDate(base)
}

function lastFridayIsoDate(): string {
  const d = new Date()
  const dow = d.getDay() // 0 = Sun, 6 = Sat
  const diff = dow === 0 ? -2 : dow === 6 ? -1 : dow === 5 ? 0 : -(dow + 2)
  d.setDate(d.getDate() + diff)
  return toLocalIsoDate(d)
}

function DashboardShell({ onLoggedOut }: { onLoggedOut: () => void }) {
  const [runDate, setRunDate] = useState('')
  // Unscoped by the rail's own project/status/query filters, so the topstrip
  // totals and an already-open run selection stay correct (and don't vanish)
  // while still honoring `runDate` when the operator filters the dashboard to
  // a historical trading day (e.g. testing Friday's runs on Sunday).
  const { runs: allRuns, refresh: refreshAllRuns } = useRuns({ date: runDate }, 200)
  const [runProject, setRunProject] = useState<'' | (typeof RUN_PROJECTS)[number]>('')
  const [runQuery, setRunQuery] = useState('')
  const debouncedRunQuery = useDebounced(runQuery, 300)
  const [runStatus, setRunStatus] = useState<RunStatus | ''>('')
  const {
    runs: railRuns,
    total: railTotal,
    loadMore,
    refresh: refreshRailRuns,
  } = useRuns({ project: runProject, status: runStatus, q: debouncedRunQuery, date: runDate })
  const [selectedKey, setSelectedKey] = useState<string | null>(null)
  // Total pnl for whichever run's Overview is currently open, pushed live off
  // its SSE stream - overrides that one run's poll-derived `pnl` so the rail
  // doesn't sit on a stale number for up to 60s while its own tab is live.
  const [livePnl, setLivePnl] = useState<{ key: string; pnl: number } | null>(null)
  const [compareMode, setCompareMode] = useState(false)
  const [compareSelection, setCompareSelection] = useState<Run[]>([])
  const [comparing, setComparing] = useState<Run[] | null>(null)
  const [railMode, setRailMode] = useState<'runs' | 'reports'>('runs')
  const [activeReport, setActiveReport] = useState<PnLReport | null>(null)
  const [showConfigRoots, setShowConfigRoots] = useState(false)
  const [showNewRun, setShowNewRun] = useState(false)
  const [railCollapsed, setRailCollapsed] = useState(false)
  const [railWidth, setRailWidth] = useState<number>(loadInitialRailWidth)
  const [isResizingRail, setIsResizingRail] = useState(false)

  useEffect(() => {
    try {
      localStorage.setItem(RAIL_WIDTH_STORAGE_KEY, String(railWidth))
    } catch {
      // ignore storage errors
    }
  }, [railWidth])

  const startRailResize = useCallback((e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    const startX = e.clientX
    const startWidth = railWidth
    setIsResizingRail(true)
    document.body.classList.add('is-resizing-rail')

    function onPointerMove(moveEvent: PointerEvent) {
      const nextWidth = clampRailWidth(startWidth + (moveEvent.clientX - startX))
      setRailWidth(nextWidth)
    }

    function onPointerUp() {
      setIsResizingRail(false)
      document.body.classList.remove('is-resizing-rail')
      window.removeEventListener('pointermove', onPointerMove)
      window.removeEventListener('pointerup', onPointerUp)
      window.removeEventListener('pointercancel', onPointerUp)
    }

    window.addEventListener('pointermove', onPointerMove)
    window.addEventListener('pointerup', onPointerUp)
    window.addEventListener('pointercancel', onPointerUp)
  }, [railWidth])

  const selectedRun = selectedKey ? allRuns.find((r) => runKey(r) === selectedKey) ?? null : null
  const onLivePnl = useCallback(
    (pnl: number | null) => setLivePnl(pnl === null || !selectedKey ? null : { key: selectedKey, pnl }),
    [selectedKey],
  )
  const applyLivePnl = (list: Run[]) =>
    livePnl ? list.map((r) => (runKey(r) === livePnl.key ? { ...r, pnl: livePnl.pnl } : r)) : list
  const runsForDisplay = applyLivePnl(allRuns)
  const railRunsForDisplay = applyLivePnl(railRuns)

  function refreshRuns() {
    refreshAllRuns()
    refreshRailRuns()
  }

  function selectRun(run: Run) {
    setComparing(null)
    setActiveReport(null)
    setSelectedKey(runKey(run))
  }

  function openReport(report: PnLReport) {
    setComparing(null)
    setActiveReport(report)
  }

  async function handleDeleteReport(reportId: string) {
    await fetch(`/api/pnl-reports/${reportId}`, { method: 'DELETE' })
    setActiveReport(null)
  }

  function toggleCompareSelection(run: Run) {
    setCompareSelection((prev) => {
      if (prev.some((r) => runKey(r) === runKey(run))) return prev.filter((r) => runKey(r) !== runKey(run))
      if (prev.length >= 4) return prev
      return [...prev, run]
    })
  }

  function exitCompareMode() {
    setCompareMode(false)
    setCompareSelection([])
  }

  async function handleLogout() {
    await fetch('/api/logout', { method: 'POST' })
    onLoggedOut()
  }

  return (
    <div className="shell">
      <Topstrip runs={runsForDisplay} />
      <div className="workspace">
        {!railCollapsed && (
          <aside className="rail" style={{ width: `${railWidth}px` }}>
            <div
              className={`rail-resizer${isResizingRail ? ' active' : ''}`}
              onPointerDown={startRailResize}
              onDoubleClick={() => setRailWidth(RAIL_DEFAULT_WIDTH)}
              role="separator"
              aria-orientation="vertical"
              aria-label="Resize sidebar"
              title="Drag to resize sidebar (double-click to reset)"
            />
            <div className="rail-head">
              <button className="rail-collapse" onClick={() => setRailCollapsed(true)} title="Collapse panel">
                ⟨⟨
              </button>
              <div className="rail-mode-switch">
                <button
                  className={`rail-mode-btn${railMode === 'runs' ? ' on' : ''}`}
                  onClick={() => setRailMode('runs')}
                >
                  Runs
                </button>
                <button
                  className={`rail-mode-btn${railMode === 'reports' ? ' on' : ''}`}
                  onClick={() => setRailMode('reports')}
                >
                  PnL Reports
                </button>
              </div>
              <div className="rail-actions">
                <button className="new-run-btn" onClick={refreshRuns} title="Rescan runs now">
                  ⟳ Rescan
                </button>
                {railMode === 'runs' && (
                  <button
                    className={`new-run-btn${compareMode ? ' on' : ''}`}
                    onClick={() => (compareMode ? exitCompareMode() : setCompareMode(true))}
                  >
                    ⇄ Compare
                  </button>
                )}
                <button className="new-run-btn" onClick={() => setShowNewRun(true)}>
                  + New run
                </button>
              </div>
            </div>
            {railMode === 'runs' && (
              <div className="rail-tabs">
                <button className={`rail-tab${runProject === '' ? ' on' : ''}`} onClick={() => setRunProject('')}>
                  All
                </button>
                {RUN_PROJECTS.map((project) => (
                  <button
                    key={project}
                    className={`rail-tab ${project}${runProject === project ? ' on' : ''}`}
                    onClick={() => setRunProject(project)}
                  >
                    {project}
                  </button>
                ))}
              </div>
            )}
            <div className="rail-filters">
              <div className="date-filter-row">
                <button
                  type="button"
                  className="date-step-btn"
                  onClick={() => setRunDate((d) => shiftDate(d, -1))}
                  title="Previous day"
                >
                  ‹
                </button>
                <input
                  type="date"
                  aria-label="Filter by date"
                  value={runDate}
                  onChange={(e) => setRunDate(e.target.value)}
                />
                <button
                  type="button"
                  className="date-step-btn"
                  onClick={() => setRunDate((d) => shiftDate(d, 1))}
                  title="Next day"
                >
                  ›
                </button>
              </div>
              <div className="date-quick-pills">
                <button
                  type="button"
                  className={`pill-btn${runDate === '' ? ' on' : ''}`}
                  onClick={() => setRunDate('')}
                  title="Default view (today & active live runs)"
                >
                  Today / Live
                </button>
                <button
                  type="button"
                  className={`pill-btn${runDate === shiftDate(toLocalIsoDate(new Date()), -1) ? ' on' : ''}`}
                  onClick={() => setRunDate(shiftDate(toLocalIsoDate(new Date()), -1))}
                >
                  Yesterday
                </button>
                <button
                  type="button"
                  className={`pill-btn${runDate === lastFridayIsoDate() ? ' on' : ''}`}
                  onClick={() => setRunDate(lastFridayIsoDate())}
                  title="Jump to most recent Friday trading session"
                >
                  Last Fri
                </button>
              </div>
              {railMode === 'runs' && (
                <>
                  <input
                    type="search"
                    placeholder="Search run id…"
                    value={runQuery}
                    onChange={(e) => setRunQuery(e.target.value)}
                  />
                  <select value={runStatus} onChange={(e) => setRunStatus(e.target.value as RunStatus | '')}>
                    <option value="">All statuses</option>
                    <option value="live">Live</option>
                    <option value="stopped">Stopped</option>
                    <option value="crashed">Crashed</option>
                    <option value="backtest">Backtest</option>
                    <option value="unknown">Unknown</option>
                  </select>
                </>
              )}
            </div>
            {railMode === 'reports' ? (
              <PnLReportsPanel
                dateFilter={runDate}
                rustleRuns={runsForDisplay}
                onSelectReport={openReport}
              />
            ) : (
              <>
                <RunList
                  runs={railRunsForDisplay}
                  activeKey={selectedKey ?? undefined}
                  onSelectRun={selectRun}
                  compareMode={compareMode}
                  selectedKeys={new Set(compareSelection.map(runKey))}
                  onToggleCompare={toggleCompareSelection}
                />
                {railRuns.length < railTotal && (
                  <button className="new-run-btn" onClick={loadMore}>
                    Load more ({railRuns.length} of {railTotal})
                  </button>
                )}
                {compareMode && (
                  <div className="compare-bar">
                    <span>{compareSelection.length} of 2–4 runs selected</span>
                    <button
                      className="btn-mini go"
                      disabled={compareSelection.length < 2}
                      onClick={() => {
                        setActiveReport(null)
                        setComparing(compareSelection)
                      }}
                    >
                      Compare
                    </button>
                    <button className="btn-mini" onClick={exitCompareMode}>
                      Cancel
                    </button>
                  </div>
                )}
              </>
            )}
            <div className="rail-foot">
              <button className="new-run-btn" onClick={() => setShowConfigRoots(true)}>
                Config roots
              </button>
              <button className="new-run-btn" onClick={handleLogout}>
                Log out
              </button>
            </div>
          </aside>
        )}
        <main className="stage">
          {railCollapsed && (
            <button className="rail-expand" onClick={() => setRailCollapsed(false)} title="Expand panel">
              ⟩⟩
            </button>
          )}
          {activeReport ? (
            <PnLReportView
              key={activeReport.report_id}
              report={activeReport}
              onBack={() => setActiveReport(null)}
              onDelete={handleDeleteReport}
            />
          ) : comparing ? (
            <RunComparison
              runs={comparing}
              onOpenReport={openReport}
              onBack={() => {
                setComparing(null)
                exitCompareMode()
              }}
            />
          ) : selectedRun ? (
            <RunOverview
              key={runKey(selectedRun)}
              run={selectedRun}
              onLivePnl={onLivePnl}
              onOpenReport={openReport}
            />
          ) : (
            <p className="scope-empty">Select a run from the left, or start a new one.</p>
          )}
        </main>
      </div>

      {showNewRun && <NewRun onBack={() => setShowNewRun(false)} onStarted={() => setShowNewRun(false)} />}
      {showConfigRoots && <ConfigRoots onBack={() => setShowConfigRoots(false)} />}
    </div>
  )
}

export default function App() {
  const [auth, setAuth] = useState<AuthState>('checking')

  useEffect(() => {
    checkSession().then((ok) => setAuth(ok ? 'authenticated' : 'anonymous'))
  }, [])

  if (auth === 'checking') return null
  if (auth === 'anonymous') {
    return <Login onLoggedIn={() => setAuth('authenticated')} />
  }
  return <DashboardShell onLoggedOut={() => setAuth('anonymous')} />
}
