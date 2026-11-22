import { useState } from 'react'
import type { PnLReport } from './PnLReports'

export default function ClaudeCompareControl({
  project,
  runId,
  onOpenReport,
}: {
  project: string
  runId: string
  onOpenReport?: (report: PnLReport) => void
}) {
  const [windowSpec, setWindowSpec] = useState('auto')
  const [showOptions, setShowOptions] = useState(false)
  const [launching, setLaunching] = useState(false)
  const [error, setError] = useState<string | null>(null)

  if (project !== 'rustle') return null

  async function handleStart() {
    setLaunching(true)
    setError(null)
    setShowOptions(false)
    const res = await fetch('/api/pnl-reports', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        run_ids: [runId],
        window: windowSpec.trim() || 'auto',
      }),
    })
    setLaunching(false)
    if (res.ok) {
      const report: PnLReport = await res.json()
      onOpenReport?.(report)
    } else {
      const body = await res.json().catch(() => null)
      setError(body?.detail ?? 'Could not build Live vs Backtest PnL report')
    }
  }

  return (
    <div className="claude-compare-wrap">
      <div className="claude-compare-bar">
        {!showOptions ? (
          <button
            className="action-btn claude-btn"
            disabled={launching}
            onClick={() => setShowOptions(true)}
            title="Build deterministic Live vs Backtest PnL report on this dashboard"
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <path d="M18 20V10" />
              <path d="M12 20V4" />
              <path d="M6 20v-6" />
            </svg>
            {launching ? 'Building report…' : 'Live vs BT Report'}
          </button>
        ) : (
          <span className="claude-options-inline">
            <label htmlFor="pnl-window-input" className="eyebrow">
              Window
            </label>
            <input
              id="pnl-window-input"
              className="claude-window-input"
              value={windowSpec}
              onChange={(e) => setWindowSpec(e.target.value)}
              placeholder="auto | full | HH:MM:SS-HH:MM:SS"
              title="Comparison window: auto (default), full, or HH:MM:SS-HH:MM:SS"
            />
            <button className="action-btn claude-btn go" disabled={launching} onClick={handleStart}>
              Build
            </button>
            <button className="action-cancel" onClick={() => setShowOptions(false)}>
              Cancel
            </button>
          </span>
        )}

        {error && (
          <span role="alert" className="claude-error">
            {error}
          </span>
        )}
      </div>
    </div>
  )
}
