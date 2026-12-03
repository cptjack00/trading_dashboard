import { useEffect, useState } from 'react'
import RunLatency from './RunLatency'

type LatencySample = { ts: number; mean: number; p99: number; p999: number; p99_capped?: boolean; p999_capped?: boolean }
type Upstream = { state: string; reconnects: number; frames: number; last_frame_age_ms: number | null; deduped_quotes?: number }
type Client = { client: string; pid: number; sources: string[]; symbols: number; sent: number; queue_high_water: number }
type Status = {
  boot: string
  started_at_ms: number
  ts_ms: number
  upstream: Record<string, Upstream>
  ingress: { depth: number; high_water: number }
  clients: Client[]
  evictions: number
  journal: { written: number; dropped: number }
  lag: { dropped: number }
  hub_frame_p99_us: number
}
export type Gateway = {
  available: boolean
  date?: string
  status?: Status | null
  stale_ms?: number | null
  channel_latency?: Record<string, LatencySample[]>
}

export type GatewayLevel = 'ok' | 'warn' | 'down' | 'off'

const STALE_DOWN_MS = 10_000
const FRAME_AGE_WARN_MS = 5_000

const VN_OFFSET_MS = 7 * 3600_000

/** `YYYYMMDD` in Vietnam time, the date the gateway names its health log by. */
export function vnDate(epochMs: number): string {
  return new Date(epochMs + VN_OFFSET_MS).toISOString().slice(0, 10).replace(/-/g, '')
}

// ponytail: VN derivatives continuous sessions only (09:00-11:30, 13:00-14:45,
// Mon-Fri); no holiday calendar, so a holiday reads as "market open" and an
// idle gateway would show warn/down. Add the calendar if that gets noisy.
export function vnMarketOpen(epochMs: number = Date.now()): boolean {
  const d = new Date(epochMs + VN_OFFSET_MS)
  const day = d.getUTCDay()
  if (day === 0 || day === 6) return false
  const m = d.getUTCHours() * 60 + d.getUTCMinutes()
  return (m >= 540 && m < 690) || (m >= 780 && m < 885)
}

/** Alerts agreed for the gateway: down when status.json stops updating (market
 * hours; outside them a stopped gateway is just off), warn on any enabled source
 * not connected, a stale feed in market hours, or any dropped/evicted work. */
export function gatewayLevel(g: Gateway | null, now: number = Date.now()): GatewayLevel {
  const open = vnMarketOpen(now)
  const s = g?.status
  if (!g?.available || !s || (g.stale_ms ?? Infinity) > STALE_DOWN_MS) return open && g?.available ? 'down' : 'off'
  const sources = Object.values(s.upstream).filter((u) => u.state !== 'disabled')
  if (sources.some((u) => u.state !== 'connected')) return 'warn'
  if (open && sources.some((u) => (u.last_frame_age_ms ?? 0) > FRAME_AGE_WARN_MS)) return 'warn'
  if (s.evictions > 0 || s.journal.dropped > 0 || s.lag.dropped > 0) return 'warn'
  return 'ok'
}

/** `date`: `YYYYMMDD`, `''` for the gateway's today, `null` to not fetch at all. */
export function useGateway(date: string | null, pollMs: number | null): Gateway | null {
  const [data, setData] = useState<Gateway | null>(null)
  useEffect(() => {
    if (date === null) {
      setData(null)
      return
    }
    let cancelled = false
    const load = () =>
      fetch(`/api/gateway${date ? `?date=${date}` : ''}`)
        .then((r) => (r.ok ? r.json() : null))
        .then((g) => !cancelled && setData(g))
        .catch(() => !cancelled && setData(null))
    load()
    const id = pollMs ? window.setInterval(load, pollMs) : undefined
    return () => {
      cancelled = true
      window.clearInterval(id)
    }
  }, [date, pollMs])
  return data
}

const fmt = (n: number | null | undefined) => (n == null ? '—' : n.toLocaleString())

export default function GatewayView() {
  const today = vnDate(Date.now())
  const [date, setDate] = useState(today)
  const isToday = date === today
  const g = useGateway(date, isToday ? 2000 : null)
  const level = gatewayLevel(isToday ? g : null)
  const s = isToday ? g?.status : null

  return (
    <div className="panel chart-pad gateway-view">
      <div className="panel-head">
        <h2>
          <span className={`gw-dot ${level}`} aria-hidden="true" /> MD Gateway
          {isToday && <span className="gw-level"> {level}</span>}
        </h2>
        <input
          type="date"
          aria-label="Gateway date"
          value={`${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6)}`}
          max={`${today.slice(0, 4)}-${today.slice(4, 6)}-${today.slice(6)}`}
          onChange={(e) => e.target.value && setDate(e.target.value.replace(/-/g, ''))}
        />
      </div>

      {g && !g.available && <p className="overview-empty">No gateway directory configured or found (SIGNAL_DECK_GATEWAY_DIR).</p>}

      {s && (
        <>
          <p className="latency-stats">
            boot {s.boot} · status {((g?.stale_ms ?? 0) / 1000).toFixed(1)}s old · hub p99 {s.hub_frame_p99_us}µs · ingress{' '}
            {s.ingress.depth}/{s.ingress.high_water} hw · evictions {s.evictions} · journal dropped {s.journal.dropped} · lag dropped{' '}
            {s.lag.dropped}
          </p>
          <h3>Upstream</h3>
          <table className="data-table">
            <thead>
              <tr><th>Source</th><th>State</th><th>Reconnects</th><th>Frames</th><th>Last frame age</th><th>Deduped</th></tr>
            </thead>
            <tbody>
              {Object.entries(s.upstream).map(([src, u]) => (
                <tr key={src} className={u.state === 'disabled' ? 'gw-muted' : u.state === 'connected' ? '' : 'gw-bad'}>
                  <td>{src}</td><td>{u.state}</td><td>{u.reconnects}</td><td>{fmt(u.frames)}</td>
                  <td>{u.last_frame_age_ms == null ? '—' : `${fmt(u.last_frame_age_ms)} ms`}</td><td>{fmt(u.deduped_quotes)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <h3>Clients ({s.clients.length})</h3>
          {s.clients.length === 0 ? (
            <p className="overview-empty">No clients connected.</p>
          ) : (
            <table className="data-table">
              <thead>
                <tr><th>Client</th><th>PID</th><th>Sources</th><th>Symbols</th><th>Sent</th><th>Queue hw</th></tr>
              </thead>
              <tbody>
                {s.clients.map((c) => (
                  <tr key={`${c.client}-${c.pid}`}>
                    <td>{c.client}</td><td>{c.pid}</td><td>{c.sources.join(', ')}</td><td>{c.symbols}</td>
                    <td>{fmt(c.sent)}</td><td>{fmt(c.queue_high_water)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}

      {g?.available && (
        <>
          <h3>Feed latency (exchange → gateway)</h3>
          <RunLatency channelLatency={g.channel_latency ?? {}} health={[]} />
        </>
      )}
    </div>
  )
}
