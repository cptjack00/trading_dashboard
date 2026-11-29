import { useEffect, useState } from 'react'
import CopyLinkButton from './CopyLinkButton'
import type { Run } from './RunList'
import { StepChart } from './charts'

export type PnLSegment = {
  run_id: string
  config_name: string
  date: string
  window_start: string
  window_end: string
  start_sec: number
  end_sec: number
  fills_live: number
  pnl_live: number
  fills_bt: number
  pnl_bt: number
  gap_live_minus_bt: number
}

export type PnLSideStats = {
  fills: number
  pnl: number
  wins: number
  losses: number
  avg_win: number
  max_win: number
  avg_loss: number
  max_loss: number
}

export type PnLSlotRow = {
  fills_live: number
  pnl_live: number
  fills_bt: number
  pnl_bt: number
  gap_live_minus_bt: number
}

export type PnLSnapshot = {
  sec: number
  clock: string
  pnl_live: number
  pnl_bt: number
  gap_live_minus_bt: number
}

export type PnLReport = {
  report_id: string
  date: string
  title: string
  status: 'running' | 'succeeded' | 'failed'
  created_at: number
  ended_at: number | null
  window_spec: string
  run_ids: string[]
  config_names: string[]
  symbol: string | null
  identical_slots: boolean
  slot_differences: string[]
  segments: PnLSegment[]
  summary: {
    label_live?: string
    label_bt?: string
    live?: PnLSideStats
    bt?: PnLSideStats
    gap_live_minus_bt?: number
    start_clock?: string
    end_clock?: string
    duration_sec?: number
  }
  chart: {
    live?: { sec: number; clock: string; pnl: number }[]
    bt?: { sec: number; clock: string; pnl: number }[]
  }
  slots: Record<string, PnLSlotRow> | null
  snapshots: PnLSnapshot[]
  findings: string[]
  notes: string[]
  error: string | null
}

function fmtSigned(val: number, decimals = 2): string {
  return `${val >= 0 ? '+' : ''}${val.toFixed(decimals)}`
}

function fmtDateLabel(yyyymmdd: string): string {
  if (yyyymmdd.length !== 8) return yyyymmdd
  return `${yyyymmdd.slice(0, 4)}-${yyyymmdd.slice(4, 6)}-${yyyymmdd.slice(6, 8)}`
}

function dateEpochBase(yyyymmdd: string): number {
  if (yyyymmdd.length !== 8) return 0
  const y = Number(yyyymmdd.slice(0, 4))
  const m = Number(yyyymmdd.slice(4, 6)) - 1
  const d = Number(yyyymmdd.slice(6, 8))
  return new Date(y, m, d, 0, 0, 0).getTime() / 1000
}

export function PnLReportView({
  report,
  onBack,
  onDelete,
}: {
  report: PnLReport
  onBack: () => void
  onDelete?: (reportId: string) => void
}) {
  const [current, setCurrent] = useState<PnLReport>(report)
  const [showSnapshots, setShowSnapshots] = useState(false)

  // Poll while the report is still running (e.g. running tt-replay)
  useEffect(() => {
    if (current.status !== 'running') return
    let cancelled = false
    const timer = setInterval(async () => {
      const res = await fetch(`/api/pnl-reports/${current.report_id}`)
      if (!res.ok || cancelled) return
      const data: PnLReport = await res.json()
      if (!cancelled) setCurrent(data)
    }, 1200)
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [current.report_id, current.status])

  const liveStats = current.summary.live
  const btStats = current.summary.bt
  const gap = current.summary.gap_live_minus_bt ?? 0
  const baseEpoch = dateEpochBase(current.date)

  const livePoints = (current.chart.live ?? []).map((p) => ({
    x: baseEpoch + p.sec,
    y: p.pnl,
  }))
  const btPoints = (current.chart.bt ?? []).map((p) => ({
    x: baseEpoch + p.sec,
    y: p.pnl,
  }))

  const slotEntries = current.slots ? Object.entries(current.slots) : []
  const maxSlotAbsPnl =
    slotEntries.length > 0
      ? Math.max(
          0.01,
          ...slotEntries.flatMap(([, row]) => [Math.abs(row.pnl_live), Math.abs(row.pnl_bt), Math.abs(row.gap_live_minus_bt)]),
        )
      : 1

  return (
    <div className="pnl-report-view">
      <div className="stage-head">
        <div className="stage-title-row">
          <span className="eyebrow">Live vs Backtest Report · {fmtDateLabel(current.date)}</span>
          <span className="stage-title">{current.title}</span>
          {current.symbol && <span className="tag rustle">{current.symbol}</span>}
          <span className={`badge ${current.status === 'succeeded' ? 'live' : current.status === 'failed' ? 'crashed' : 'backtest'}`}>
            {current.status.toUpperCase()}
          </span>
        </div>
        <div className="action-actions">
          <CopyLinkButton />
          {onDelete && (
            <button
              className="action-btn stop"
              onClick={() => onDelete(current.report_id)}
              title="Delete this saved report"
            >
              Delete
            </button>
          )}
          <button className="action-cancel" onClick={onBack}>
            Close report
          </button>
        </div>
      </div>

      {current.status === 'running' && (
        <div className="panel chart-pad">
          <p className="overview-empty">
            Building comparison report (decrypting logs / running checkpoint-free backtest replay if needed)…
          </p>
        </div>
      )}

      {current.status === 'failed' && (
        <div className="panel chart-pad">
          <p role="alert" className="claude-error">
            Report failed: {current.error ?? 'Unknown error'}
          </p>
        </div>
      )}

      {current.status === 'succeeded' && liveStats && btStats && (
        <>
          {/* Joined Windows / Segments Banner */}
          <div className="report-segments-bar">
            {current.segments.map((seg, idx) => (
              <div className="report-segment-chip" key={`${seg.run_id}-${idx}`}>
                <span className="eyebrow">Window {idx + 1}</span>
                <span className="mono-strong">{seg.config_name}</span>
                <span className="ink-dim">
                  {seg.window_start.slice(0, 8)} .. {seg.window_end.slice(0, 8)}
                </span>
                <span>
                  Live <strong className={seg.pnl_live >= 0 ? 'pos' : 'neg'}>{fmtSigned(seg.pnl_live)}</strong> vs BT{' '}
                  <strong className={seg.pnl_bt >= 0 ? 'pos' : 'neg'}>{fmtSigned(seg.pnl_bt)}</strong> (gap{' '}
                  <strong className={seg.gap_live_minus_bt >= 0 ? 'pos' : 'neg'}>{fmtSigned(seg.gap_live_minus_bt)}</strong>)
                </span>
              </div>
            ))}
          </div>

          {current.notes.length > 0 && (
            <div className="report-notes">
              {current.notes.map((n, i) => (
                <p key={i} className="report-note-item">
                  ⓘ {n}
                </p>
              ))}
            </div>
          )}

          {/* KPI Strip */}
          <div className="kpi-strip">
            <div className="kpi-card">
              <span className="eyebrow">Backtest PnL</span>
              <span className={`kpi-value ${btStats.pnl >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(btStats.pnl, 2)}</span>
              <span className="kpi-sub">
                {btStats.fills} fills · {btStats.wins}W / {btStats.losses}L
              </span>
            </div>

            <div className="kpi-card">
              <span className="eyebrow">Live PnL</span>
              <span className={`kpi-value ${liveStats.pnl >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(liveStats.pnl, 2)}</span>
              <span className="kpi-sub">
                {liveStats.fills} fills · {liveStats.wins}W / {liveStats.losses}L
              </span>
            </div>

            <div className="kpi-card">
              <span className="eyebrow">Execution Gap (Live − BT)</span>
              <span className={`kpi-value ${gap >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(gap, 2)}</span>
              <span className="kpi-sub">
                Fill Δ: {liveStats.fills - btStats.fills >= 0 ? '+' : ''}
                {liveStats.fills - btStats.fills} fills
              </span>
            </div>

            <div className="kpi-card">
              <span className="eyebrow">Avg Win (Live / BT)</span>
              <span className="kpi-value kpi-split">
                <span className="pos">+{liveStats.avg_win.toFixed(3)}</span>
                <span className="ink-faint"> / </span>
                <span className="pos">+{btStats.avg_win.toFixed(3)}</span>
              </span>
              <span className="kpi-sub">
                Max +{liveStats.max_win.toFixed(2)} / +{btStats.max_win.toFixed(2)}
              </span>
            </div>

            <div className="kpi-card">
              <span className="eyebrow">Avg Loss (Live / BT)</span>
              <span className="kpi-value kpi-split">
                <span className="neg">{liveStats.avg_loss.toFixed(3)}</span>
                <span className="ink-faint"> / </span>
                <span className="neg">{btStats.avg_loss.toFixed(3)}</span>
              </span>
              <span className="kpi-sub">
                Max {liveStats.max_loss.toFixed(2)} / {btStats.max_loss.toFixed(2)}
              </span>
            </div>
          </div>

          {/* Cumulative Stitched Step Chart */}
          <div className="panel">
            <div className="panel-head">
              <span className="eyebrow">
                Cumulative PnL Across All Slots ({current.summary.start_clock} .. {current.summary.end_clock})
              </span>
              <span className="panel-count">
                {current.segments.length > 1
                  ? `${current.segments.length} joined windows stitched`
                  : `window: ${current.window_spec}`}
              </span>
            </div>
            <div className="chart-pad">
              <StepChart
                series={[
                  { label: `Backtest (${fmtSigned(btStats.pnl, 2)})`, color: 'var(--phosphor)', points: btPoints },
                  { label: `Live (${fmtSigned(liveStats.pnl, 2)})`, color: 'var(--amber)', points: livePoints },
                ]}
              />
            </div>
          </div>

          {/* Findings Narrative */}
          {current.findings.length > 0 && (
            <div className="panel">
              <div className="panel-head">
                <span className="eyebrow">Execution &amp; Slippage Findings</span>
              </div>
              <div className="report-findings-body">
                {current.findings.map((para, i) => (
                  <p key={i}>{para}</p>
                ))}
              </div>
            </div>
          )}

          {/* Per-Slot Breakdown Table */}
          {current.slots && slotEntries.length > 0 && (
            <div className="panel">
              <div className="panel-head">
                <span className="eyebrow">Per-Slot Breakdown ({slotEntries.length} identical slots)</span>
              </div>
              <div className="tape-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Slot</th>
                      <th className="num">BT Fills</th>
                      <th className="num">BT PnL</th>
                      <th className="num">Live Fills</th>
                      <th className="num">Live PnL</th>
                      <th className="num">Gap (Live − BT)</th>
                      <th>Visual Gap</th>
                    </tr>
                  </thead>
                  <tbody>
                    {slotEntries.map(([slot, row]) => {
                      const gapPct = Math.min(100, (Math.abs(row.gap_live_minus_bt) / maxSlotAbsPnl) * 100)
                      return (
                        <tr key={slot}>
                          <td className="mono-strong">{slot}</td>
                          <td className="num">{row.fills_bt}</td>
                          <td className={`num ${row.pnl_bt >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(row.pnl_bt, 2)}</td>
                          <td className="num">{row.fills_live}</td>
                          <td className={`num ${row.pnl_live >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(row.pnl_live, 2)}</td>
                          <td className={`num mono-strong ${row.gap_live_minus_bt >= 0 ? 'pos' : 'neg'}`}>
                            {fmtSigned(row.gap_live_minus_bt, 2)}
                          </td>
                          <td className="slot-bar-cell">
                            <div className="slot-bar-track">
                              <div
                                className={`slot-bar-fill ${row.gap_live_minus_bt >= 0 ? 'pos' : 'neg'}`}
                                style={{ width: `${gapPct}%` }}
                              />
                            </div>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                  <tfoot>
                    <tr>
                      <td>Total</td>
                      <td className="num">{btStats.fills}</td>
                      <td className={`num ${btStats.pnl >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(btStats.pnl, 2)}</td>
                      <td className="num">{liveStats.fills}</td>
                      <td className={`num ${liveStats.pnl >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(liveStats.pnl, 2)}</td>
                      <td className={`num ${gap >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(gap, 2)}</td>
                      <td />
                    </tr>
                  </tfoot>
                </table>
              </div>
            </div>
          )}

          {/* 2-Minute Snapshots Drawer */}
          {current.snapshots.length > 0 && (
            <div className="panel">
              <div className="panel-head">
                <span className="eyebrow">Cumulative PnL Snapshots (2-minute intervals)</span>
                <button className="btn-mini" onClick={() => setShowSnapshots((v) => !v)}>
                  {showSnapshots ? 'Hide snapshots' : `Show ${current.snapshots.length} snapshots`}
                </button>
              </div>
              {showSnapshots && (
                <div className="tape-wrap tape-scroll">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Clock</th>
                        <th className="num">Backtest PnL</th>
                        <th className="num">Live PnL</th>
                        <th className="num">Gap (Live − BT)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {current.snapshots.map((snap, i) => (
                        <tr key={i}>
                          <td>{snap.clock}</td>
                          <td className={`num ${snap.pnl_bt >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(snap.pnl_bt, 2)}</td>
                          <td className={`num ${snap.pnl_live >= 0 ? 'pos' : 'neg'}`}>{fmtSigned(snap.pnl_live, 2)}</td>
                          <td className={`num ${snap.gap_live_minus_bt >= 0 ? 'pos' : 'neg'}`}>
                            {fmtSigned(snap.gap_live_minus_bt, 2)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </>
      )}
    </div>
  )
}

export function PnLReportsPanel({
  dateFilter,
  rustleRuns,
  onSelectReport,
}: {
  dateFilter: string
  rustleRuns: Run[]
  onSelectReport: (report: PnLReport) => void
}) {
  const [reports, setReports] = useState<PnLReport[]>([])
  const [selectedRunIds, setSelectedRunIds] = useState<string[]>([])
  const [windowSpec, setWindowSpec] = useState('auto')
  const [building, setBuilding] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function loadReports() {
    const params = new URLSearchParams()
    if (dateFilter) params.set('date', dateFilter)
    const res = await fetch(`/api/pnl-reports?${params}`)
    if (res.ok) {
      setReports(await res.json())
    }
  }

  useEffect(() => {
    loadReports()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dateFilter])

  function toggleRun(runId: string) {
    setSelectedRunIds((prev) => (prev.includes(runId) ? prev.filter((id) => id !== runId) : [...prev, runId]))
  }

  async function handleBuild() {
    if (selectedRunIds.length === 0) return
    setBuilding(true)
    setError(null)
    const res = await fetch('/api/pnl-reports', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        run_ids: selectedRunIds,
        window: windowSpec.trim() || 'auto',
        date: dateFilter || undefined,
      }),
    })
    setBuilding(false)
    if (res.ok) {
      const created: PnLReport = await res.json()
      setSelectedRunIds([])
      await loadReports()
      onSelectReport(created)
    } else {
      const body = await res.json().catch(() => null)
      setError(body?.detail ?? 'Could not create PnL report')
    }
  }

  // Prefer live rustle runs in the builder selector so the operator picks 1..N live windows to join
  const candidateRuns = rustleRuns.filter((r) => r.project === 'rustle')

  return (
    <div className="pnl-reports-rail">
      <div className="pnl-builder-box">
        <span className="eyebrow">Build Live vs BT Report (Join 1+ Windows)</span>
        {candidateRuns.length === 0 ? (
          <p className="overview-empty">No rustle runs for this date filter.</p>
        ) : (
          <ul className="pnl-candidate-list">
            {candidateRuns.map((r) => {
              const checked = selectedRunIds.includes(r.run_id)
              return (
                <li
                  key={r.run_id}
                  className={`pnl-candidate-item${checked ? ' selected' : ''}`}
                  onClick={() => toggleRun(r.run_id)}
                  role="checkbox"
                  aria-checked={checked}
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault()
                      toggleRun(r.run_id)
                    }
                  }}
                >
                  <span className={`ticket-check${checked ? ' checked' : ''}`}>{checked ? '✓' : ''}</span>
                  <span className="ticket-name" title={r.run_id}>
                    {r.name}
                  </span>
                  <span className={`chip chip-status ${r.status}`}>{r.status}</span>
                </li>
              )
            })}
          </ul>
        )}
        <div className="pnl-builder-controls">
          <input
            type="text"
            value={windowSpec}
            onChange={(e) => setWindowSpec(e.target.value)}
            placeholder="Window: auto | full | HH:MM:SS-HH:MM:SS"
            title="Window mode: auto (active overlap), full, or explicit clock range"
          />
          <button
            className="btn-mini go"
            disabled={selectedRunIds.length === 0 || building}
            onClick={handleBuild}
          >
            {building
              ? 'Building…'
              : selectedRunIds.length > 1
                ? `Join ${selectedRunIds.length} Runs & Build`
                : 'Build Report'}
          </button>
        </div>
        {error && (
          <p role="alert" className="claude-error">
            {error}
          </p>
        )}
      </div>

      <div className="pnl-saved-head">
        <span className="eyebrow">
          Saved Reports {dateFilter ? `(${dateFilter})` : '(All Dates)'}
        </span>
      </div>

      {reports.length === 0 ? (
        <p className="overview-empty">No reports for this date yet.</p>
      ) : (
        <ul className="run-list">
          {reports.map((rep) => {
            const gap = rep.summary.gap_live_minus_bt ?? 0
            return (
              <li
                key={rep.report_id}
                className="run-ticket channel-rustle"
                onClick={() => onSelectReport(rep)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    onSelectReport(rep)
                  }
                }}
              >
                <span className={`ticket-status ${rep.status === 'succeeded' ? 'live' : rep.status === 'failed' ? 'crashed' : 'backtest'}`} />
                <span className="ticket-main">
                  <span className="ticket-name" title={rep.title}>
                    {rep.title}
                  </span>
                  <span className="ticket-meta">
                    <span className="chip chip-project rustle">{fmtDateLabel(rep.date)}</span>
                    <span className="chip chip-status">
                      {rep.segments.length > 1 ? `${rep.segments.length} windows` : rep.window_spec}
                    </span>
                  </span>
                </span>
                {rep.status === 'succeeded' && (
                  <span className={`ticket-pnl ${gap > 0 ? 'pos' : gap < 0 ? 'neg' : 'flat'}`}>
                    Δ {fmtSigned(gap, 2)}
                  </span>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
