import { useEffect, useState } from 'react'
import ClaudeCompareControl from './ClaudeCompare'
import CopyLinkButton from './CopyLinkButton'
import type { PnLReport } from './PnLReports'
import type { RunTab } from './routes'
import type { Run } from './RunList'
import RunPerformance from './RunPerformance'
import RunMarket from './RunMarket'
import RunLatency from './RunLatency'
import RunApiCalls from './RunApiCalls'
import { useGateway, vnDate } from './GatewayView'
import TradeTape, { type TradeRow } from './TradeTape'
import { LineChart, StepChart } from './charts'

type EquityPoint = { ts: number; equity: number }
type PnLPoint = { ts: number; slot: string; realized: number; unrealized: number }
type WinRatePoint = { ts: number; slot: string; wins: number; losses: number; open: boolean }
type FillsPoint = { ts: number; slot: string; count: number }
type HealthPoint = { ts: number; component: string; ok: boolean; detail: string | null }
type PricePoint = { ts: number; price: number; trade: TradeRow | null }
type LatencySample = { ts: number; mean: number; p99: number; p999: number; p99_capped?: boolean; p999_capped?: boolean }

type Overview = {
  run_id: string
  project: string
  status: string
  encrypted_locked: boolean
  // Whether this run is actively background-polled right now, i.e. whether the
  // SSE stream endpoint would accept a subscription - sourced from the backend
  // rather than re-derived here, since which encrypted logs stay separable
  // (rustle vs. TickTrader-para) is a backend/log-format concern, not a UI one.
  live_tracked: boolean
  equity: EquityPoint[]
  trades: TradeRow[]
  // Low enough fill count that the Performance tab lists each slot's fills.
  slot_fills: boolean
  pnl: PnLPoint[]
  win_rates: WinRatePoint[]
  fills: FillsPoint[]
  health: HealthPoint[]
  symbol_prices: Record<string, PricePoint[]>
  channel_latency: Record<string, LatencySample[]>
  fill_history: Record<string, FillsPoint[]>
}

type SSEDelta = {
  equity: EquityPoint[]
  trades: TradeRow[]
  pnl: PnLPoint[]
  win_rates: WinRatePoint[]
  fills: FillsPoint[]
  health: HealthPoint[]
  symbol_prices: Record<string, PricePoint[]>
  channel_latency: Record<string, LatencySample[]>
  fill_history: Record<string, FillsPoint[]>
}

type Tab = 'overview' | 'performance' | 'market' | 'latency' | 'api'

const TABS: { key: Tab; label: string }[] = [
  { key: 'overview', label: 'Overview' },
  { key: 'performance', label: 'Performance' },
  { key: 'market', label: 'Market' },
  { key: 'latency', label: 'Latency' },
  { key: 'api', label: 'API calls' },
]

const EQUITY_BUCKET_SECONDS = 1 // matches live.py's EQUITY_BUCKET_SECONDS
const PRICE_BUCKET_SECONDS = 1 // matches live.py's PRICE_BUCKET_SECONDS
const TRADE_LIMIT = 50
const FILLS_HISTORY_LIMIT = 500 // matches live.py's FILLS_HISTORY_LIMIT

function mergeLatestByKey<T>(current: T[], incoming: T[], keyOf: (item: T) => string): T[] {
  if (incoming.length === 0) return current
  const byKey = new Map(current.map((item) => [keyOf(item), item]))
  for (const item of incoming) byKey.set(keyOf(item), item)
  return [...byKey.values()]
}

// Sums each slot's latest known count as of each event, rather than summing
// per-slot totals independently, since slots don't share timestamps.
function aggregateFillHistory(fillHistory: Record<string, FillsPoint[]>): { x: number; y: number }[] {
  const events = Object.values(fillHistory)
    .flat()
    .sort((a, b) => a.ts - b.ts)
  const latestBySlot = new Map<string, number>()
  return events.map((e) => {
    latestBySlot.set(e.slot, e.count)
    return { x: e.ts, y: [...latestBySlot.values()].reduce((sum, c) => sum + c, 0) }
  })
}

function mergeFillCounts(current: FillsPoint[], incoming: FillsPoint[]): FillsPoint[] {
  if (incoming.length === 0) return current
  const bySlot = new Map(current.map((item) => [item.slot, item]))
  for (const item of incoming) {
    const prior = bySlot.get(item.slot)
    bySlot.set(item.slot, { ts: item.ts, slot: item.slot, count: (prior?.count ?? 0) + item.count })
  }
  return [...bySlot.values()]
}

function mergeCapped<T>(current: Record<string, T[]>, incoming: Record<string, T[]>, limit: number): Record<string, T[]> {
  const keys = Object.keys(incoming)
  if (keys.length === 0) return current
  const next = { ...current }
  for (const key of keys) {
    next[key] = [...(next[key] ?? []), ...incoming[key]].slice(-limit)
  }
  return next
}

function mergeUncapped<T>(current: Record<string, T[]>, incoming: Record<string, T[]>): Record<string, T[]> {
  const keys = Object.keys(incoming)
  if (keys.length === 0) return current
  const next = { ...current }
  for (const key of keys) {
    next[key] = [...(next[key] ?? []), ...incoming[key]]
  }
  return next
}

// Mirrors live.py's `_bucket_equity`: keep the latest point per one-second
// bucket instead of a fixed-count slice, so a live-streaming run's equity
// curve keeps spanning its whole lifetime instead of collapsing back down to
// a recent window the moment any SSE delta arrives.
function bucketEquity(points: EquityPoint[]): EquityPoint[] {
  const byBucket = new Map<number, EquityPoint>()
  for (const p of points) byBucket.set(Math.floor(p.ts / EQUITY_BUCKET_SECONDS), p)
  return [...byBucket.entries()].sort((a, b) => a[0] - b[0]).map(([, p]) => p)
}

function bucketPrices(points: PricePoint[]): PricePoint[] {
  const byBucket = new Map<number, PricePoint>()
  for (const p of points) byBucket.set(Math.floor(p.ts / PRICE_BUCKET_SECONDS), p)
  return [...byBucket.entries()].sort((a, b) => a[0] - b[0]).map(([, p]) => p)
}

function mergeBucketedPrices(
  current: Record<string, PricePoint[]>,
  incoming: Record<string, PricePoint[]>,
): Record<string, PricePoint[]> {
  const keys = Object.keys(incoming)
  if (keys.length === 0) return current
  const next = { ...current }
  for (const key of keys) {
    next[key] = bucketPrices([...(next[key] ?? []), ...incoming[key]])
  }
  return next
}

function computeEquityMetrics(points: EquityPoint[]): { peak: number; maxDrawdown: number } {
  let peak = 0
  let maxDrawdown = 0
  for (const p of points) {
    if (p.equity > peak) peak = p.equity
    const dd = peak - p.equity
    if (dd > maxDrawdown) maxDrawdown = dd
  }
  return { peak, maxDrawdown }
}

function OverviewKpiStrip({ overview }: { overview: Overview }) {
  const realized = overview.pnl.reduce((sum, p) => sum + p.realized, 0)
  const unrealized = overview.pnl.reduce((sum, p) => sum + p.unrealized, 0)
  const totalPnl = realized + unrealized

  const wins = overview.win_rates.reduce((sum, w) => sum + w.wins, 0)
  const losses = overview.win_rates.reduce((sum, w) => sum + w.losses, 0)
  const closedTrips = wins + losses
  const winRateStr = closedTrips > 0 ? `${((wins / closedTrips) * 100).toFixed(1)}%` : '—'

  const totalFills = overview.fills.reduce((sum, f) => sum + f.count, 0)
  const activeSlots = new Set([
    ...overview.pnl.map((p) => p.slot),
    ...overview.fills.map((f) => f.slot),
    ...overview.win_rates.map((w) => w.slot),
  ]).size
  const openSlots = overview.win_rates.filter((w) => w.open).length
  const { peak, maxDrawdown } = computeEquityMetrics(overview.equity)

  return (
    <div className="kpi-strip">
      <div className="kpi-card">
        <span className="eyebrow">Total PnL</span>
        <span className={`kpi-value ${totalPnl > 0 ? 'pos' : totalPnl < 0 ? 'neg' : ''}`}>
          {totalPnl >= 0 ? '+' : ''}
          {totalPnl.toFixed(2)}
        </span>
        <span className="kpi-sub">
          Peak {peak >= 0 ? '+' : ''}
          {peak.toFixed(2)}
        </span>
      </div>

      <div className="kpi-card">
        <span className="eyebrow">Realized / Unrealized</span>
        <span className="kpi-value kpi-split">
          <span className={realized > 0 ? 'pos' : realized < 0 ? 'neg' : ''}>
            {realized >= 0 ? '+' : ''}
            {realized.toFixed(2)}
          </span>
          <span className="ink-faint"> / </span>
          <span className={unrealized > 0 ? 'pos' : unrealized < 0 ? 'neg' : 'ink-dim'}>
            {unrealized >= 0 ? '+' : ''}
            {unrealized.toFixed(2)}
          </span>
        </span>
        <span className="kpi-sub">{openSlots > 0 ? `${openSlots} open slot${openSlots === 1 ? '' : 's'}` : 'All slots flat'}</span>
      </div>

      <div className="kpi-card">
        <span className="eyebrow">Win Rate</span>
        <span className="kpi-value">{winRateStr}</span>
        <span className="kpi-sub">
          {wins}W – {losses}L ({closedTrips} trips)
        </span>
      </div>

      <div className="kpi-card">
        <span className="eyebrow">Max Drawdown</span>
        <span className={`kpi-value ${maxDrawdown > 0 ? 'neg' : ''}`}>
          {maxDrawdown > 0 ? `-${maxDrawdown.toFixed(2)}` : '0.00'}
        </span>
        <span className="kpi-sub">From peak equity</span>
      </div>

      <div className="kpi-card">
        <span className="eyebrow">Total Fills</span>
        <span className="kpi-value">{totalFills}</span>
        <span className="kpi-sub">Across {activeSlots} slot{activeSlots === 1 ? '' : 's'}</span>
      </div>
    </div>
  )
}

function EquityCurve({ points }: { points: EquityPoint[] }) {
  return (
    <LineChart
      series={[{ label: 'Equity', color: 'var(--accent)', fill: true, points: points.map((p) => ({ x: p.ts, y: p.equity })) }]}
    />
  )
}

function StopButton({ project, runId }: { project: string; runId: string }) {
  const [confirming, setConfirming] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [stopped, setStopped] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function handleConfirm() {
    setStopping(true)
    setError(null)
    const res = await fetch(`/api/runs/${project}/${runId}/stop`, { method: 'POST' })
    setStopping(false)
    if (res.ok) {
      setStopped(true)
    } else {
      const body = await res.json().catch(() => null)
      setError(body?.detail ?? 'Could not stop run')
    }
  }

  if (stopped) {
    return <span className="stop-confirm">Stop requested.</span>
  }

  if (!confirming) {
    return (
      <button className="action-btn stop" onClick={() => setConfirming(true)}>
        Stop run
      </button>
    )
  }

  return (
    <span className="stop-confirm">
      Stop this run?
      <button className="action-btn confirm" disabled={stopping} onClick={handleConfirm}>
        Confirm stop
      </button>
      <button className="action-cancel" disabled={stopping} onClick={() => setConfirming(false)}>
        Cancel
      </button>
      {error && <span role="alert">{error}</span>}
    </span>
  )
}

export default function RunOverview({
  run,
  initialTab = 'overview',
  onTabChange,
  onLivePnl,
  onOpenReport,
}: {
  run: Run
  initialTab?: RunTab
  onTabChange?: (tab: RunTab) => void
  // Total pnl (realized+unrealized across all slots), pushed on every SSE
  // update so the run list can show it without waiting on its own 60s poll -
  // mirrors live.py's `live_pnl_totals`. `null` on unmount/no-longer-live so
  // the list falls back to its own polled value instead of freezing here.
  onLivePnl?: (pnl: number | null) => void
  onOpenReport?: (report: PnLReport) => void
}) {
  const [overview, setOverview] = useState<Overview | null>(null)
  const [tab, setTab] = useState<Tab>(initialTab)
  const [marketLoaded, setMarketLoaded] = useState(false)
  const [marketLoading, setMarketLoading] = useState(false)

  function selectTab(next: Tab) {
    setTab(next)
    onTabChange?.(next)
  }

  useEffect(() => {
    let cancelled = false
    // App keys RunOverview by run identity, so a run switch remounts this
    // component fresh (new state, new chart instances) instead of patching in
    // place - no reset-on-change needed here. Defer full-day market price
    // loading to `/market` below so opening a run on Overview never waits on
    // parsing or downloading full-day market tick files.
    fetch(`/api/runs/${run.project}/${run.run_id}/overview?include_market=false`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data: Overview | null) => {
        if (!cancelled && data) setOverview(data)
      })
    return () => {
      cancelled = true
    }
  }, [run.project, run.run_id])

  useEffect(() => {
    if (tab !== 'market' || marketLoaded) return
    let cancelled = false
    setMarketLoading(true)
    fetch(`/api/runs/${run.project}/${run.run_id}/market`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data: { symbol_prices?: Record<string, PricePoint[]> } | null) => {
        if (cancelled) return
        if (data?.symbol_prices) {
          setOverview((prev) =>
            prev
              ? {
                  ...prev,
                  symbol_prices: mergeBucketedPrices(data.symbol_prices!, prev.symbol_prices),
                }
              : prev,
          )
        }
        setMarketLoaded(true)
        setMarketLoading(false)
      })
      .catch(() => {
        if (!cancelled) {
          setMarketLoaded(true)
          setMarketLoading(false)
        }
      })
    return () => {
      cancelled = true
    }
  }, [tab, marketLoaded, run.project, run.run_id])

  const isLive = overview?.live_tracked ?? false

  useEffect(() => {
    if (isLive && overview) {
      onLivePnl?.(overview.pnl.reduce((sum, p) => sum + p.realized + p.unrealized, 0))
    } else {
      onLivePnl?.(null)
    }
  }, [isLive, overview, onLivePnl])

  // Belt-and-braces: also clear on unmount (e.g. switching to a different
  // run) in case the effect above never re-ran with isLive=false first.
  useEffect(() => () => onLivePnl?.(null), [onLivePnl])

  useEffect(() => {
    if (!isLive) return
    const source = new EventSource(`/api/runs/${run.project}/${run.run_id}/stream`)
    source.addEventListener('message', (event) => {
      const delta: SSEDelta = JSON.parse(event.data)
      setOverview((prev) =>
        prev
          ? {
              ...prev,
              equity: bucketEquity([...prev.equity, ...delta.equity]),
              trades: [...prev.trades, ...delta.trades].slice(-TRADE_LIMIT),
              pnl: mergeLatestByKey(prev.pnl, delta.pnl, (p) => p.slot),
              win_rates: mergeLatestByKey(prev.win_rates, delta.win_rates, (w) => w.slot),
              fills: mergeFillCounts(prev.fills, delta.fills),
              health: mergeLatestByKey(prev.health, delta.health, (h) => h.component),
              symbol_prices: mergeBucketedPrices(prev.symbol_prices, delta.symbol_prices),
              channel_latency: mergeUncapped(prev.channel_latency, delta.channel_latency),
              fill_history: mergeCapped(prev.fill_history, delta.fill_history, FILLS_HISTORY_LIMIT),
            }
          : prev,
      )
    })
    source.addEventListener('done', () => source.close())
    // EventSource auto-retries by default and can't distinguish a 404 (the
    // run ended right as the connection opened - a real race, since /overview
    // and /stream are two separate requests) from a transient network blip.
    // Close outright rather than let it silently retry forever.
    source.onerror = () => source.close()
    return () => source.close()
  }, [isLive, run.project, run.run_id])

  const status = overview?.status ?? run.status
  const isBacktest = status === 'backtest'
  const visibleTabs = TABS.filter((t) => (t.key !== 'latency' && t.key !== 'api') || !isBacktest)

  // Shared gateway feed latency for the run's day, clipped to the run's window,
  // shown next to the run's own channels as `gateway:md:*`.
  const gateway = useGateway(
    tab === 'latency' && !isBacktest ? vnDate(run.started_at * 1000) : null,
    tab === 'latency' && isLive ? 5000 : null,
  )
  const gatewayLatency: Record<string, LatencySample[]> = {}
  if (tab === 'latency' && !isBacktest) {
    const end = run.ended_at ?? Infinity
    for (const [ch, samples] of Object.entries(gateway?.channel_latency ?? {})) {
      const inRun = samples.filter((x) => x.ts >= run.started_at && x.ts <= end)
      if (inRun.length > 0) gatewayLatency[`gateway:${ch}`] = inRun
    }
  }

  function renderTab() {
    if (!overview) return <p>Loading…</p>
    if (tab === 'latency') {
      return <RunLatency channelLatency={{ ...overview.channel_latency, ...gatewayLatency }} health={overview.health} />
    }
    if (tab === 'api') {
      return <RunApiCalls project={run.project} runId={run.run_id} live={isLive} />
    }
    if (tab === 'market') {
      return <RunMarket symbolPrices={overview.symbol_prices} loading={marketLoading} />
    }
    if (overview.encrypted_locked) {
      return <p className="overview-locked">🔒 encrypted — no key configured</p>
    }
    if (tab === 'performance') {
      return (
        <RunPerformance
          pnl={overview.pnl}
          winRates={overview.win_rates}
          fills={overview.fills}
          project={run.project}
          runId={run.run_id}
          slotFills={overview.slot_fills}
        />
      )
    }

    const totalFills = overview.fills.reduce((sum, f) => sum + f.count, 0)

    return (
      <>
        <OverviewKpiStrip overview={overview} />
        <div className="panel">
          <div className="panel-head">
            <span className="eyebrow">Equity</span>
          </div>
          <div className="chart-pad">
            <EquityCurve points={overview.equity} />
          </div>
        </div>
        <div className="panel">
          <div className="panel-head">
            <span className="eyebrow">Fills over time</span>
          </div>
          <div className="chart-pad">
            {Object.keys(overview.fill_history).length === 0 ? (
              <p className="overview-empty">No fills yet.</p>
            ) : (
              <StepChart series={[{ label: 'Fills', color: 'var(--accent)', points: aggregateFillHistory(overview.fill_history) }]} />
            )}
          </div>
        </div>
        <TradeTape
          project={run.project}
          runId={run.run_id}
          initialTrades={overview.trades}
          totalFills={totalFills}
        />
      </>
    )
  }

  return (
    <div className="run-overview">
      <div className="stage-head">
        <div className="stage-title-row">
          <span className={`pulse pulse--${status === 'live' ? 'live' : 'dead'}`} aria-hidden="true" />
          <span className="stage-title" title={run.run_id}>{run.name}</span>
          <span className={`tag ${run.project}`}>{run.project}</span>
          {run.run_type === 'shadow' && <span className="badge shadow">SHADOW</span>}
          <span className={`badge ${status}`}>{status.toUpperCase()}</span>
        </div>
        <div className="action-actions">
          <CopyLinkButton />
          {run.project === 'rustle' && (
            <ClaudeCompareControl project={run.project} runId={run.run_id} onOpenReport={onOpenReport} />
          )}
          {status === 'live' && <StopButton project={run.project} runId={run.run_id} />}
        </div>
      </div>

      <nav className="tabbar">
        {visibleTabs.map(({ key, label }) => (
          <button key={key} className={`tabbtn${tab === key ? ' active' : ''}`} onClick={() => selectTab(key)}>
            {label}
          </button>
        ))}
      </nav>

      <div className="tab-body">{renderTab()}</div>
    </div>
  )
}
