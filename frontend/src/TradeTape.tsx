import { useState } from 'react'

export type TradeRow = {
  ts: number
  symbol: string
  side: string
  price: number
  qty: number
  slot: string | null
  fee?: number | null
}

const PAGE_LIMIT = 100

export default function TradeTape({
  project,
  runId,
  initialTrades,
  totalFills,
}: {
  project: string
  runId: string
  initialTrades: TradeRow[]
  totalFills: number
}) {
  const [olderTrades, setOlderTrades] = useState<TradeRow[]>([])
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [exhausted, setExhausted] = useState(false)
  const [sideFilter, setSideFilter] = useState<'all' | 'buy' | 'sell'>('all')
  const [query, setQuery] = useState('')

  // Deduplicate and sort newest-first
  const combined = [...olderTrades, ...initialTrades]
  const sortedNewest = [...combined].sort((a, b) => b.ts - a.ts)

  const filtered = sortedNewest.filter((t) => {
    if (sideFilter !== 'all' && t.side.toLowerCase() !== sideFilter) return false
    if (query.trim()) {
      const q = query.trim().toLowerCase()
      const symMatch = t.symbol.toLowerCase().includes(q)
      const slotMatch = (t.slot ?? '').toLowerCase().includes(q)
      if (!symMatch && !slotMatch) return false
    }
    return true
  })

  const oldestTimestamp = combined.length > 0 ? Math.min(...combined.map((t) => t.ts)) : null
  const canLoadOlder = !exhausted && oldestTimestamp !== null && combined.length < totalFills

  async function loadOlder() {
    if (oldestTimestamp === null || loadingOlder) return
    setLoadingOlder(true)
    const params = new URLSearchParams({
      before: String(oldestTimestamp),
      limit: String(PAGE_LIMIT),
    })
    const res = await fetch(`/api/runs/${project}/${runId}/trades?${params}`)
    setLoadingOlder(false)
    if (!res.ok) return
    const batch: TradeRow[] = await res.json()
    if (batch.length < PAGE_LIMIT) setExhausted(true)
    if (batch.length > 0) {
      setOlderTrades((prev) => [...batch, ...prev])
    } else {
      setExhausted(true)
    }
  }

  return (
    <div className="panel">
      <div className="panel-head">
        <div className="panel-head-left">
          <span className="eyebrow">Recent Trade Tape</span>
          <span className="panel-count">
            {filtered.length} shown{totalFills > 0 ? ` of ${totalFills}` : ''}
          </span>
        </div>
        <div className="tape-controls">
          <div className="tape-side-pills" role="group" aria-label="Filter by trade side">
            {(['all', 'buy', 'sell'] as const).map((side) => (
              <button
                key={side}
                className={`pill-btn${sideFilter === side ? ` on ${side}` : ''}`}
                onClick={() => setSideFilter(side)}
              >
                {side.toUpperCase()}
              </button>
            ))}
          </div>
          <input
            type="search"
            className="tape-search"
            placeholder="Filter symbol / slot…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
      </div>

      {filtered.length === 0 ? (
        <p className="overview-empty">No matching fills.</p>
      ) : (
        <div className="tape-wrap tape-scroll">
          <table className="data-table">
            <thead>
              <tr>
                <th>Time</th>
                <th>Symbol</th>
                <th>Slot</th>
                <th>Side</th>
                <th className="num">Qty</th>
                <th className="num">Price</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((t, idx) => {
                const isBuy = t.side.toLowerCase() === 'buy'
                return (
                  <tr key={`${t.ts}-${t.symbol}-${t.slot ?? ''}-${idx}`}>
                    <td>{new Date(t.ts * 1000).toLocaleTimeString('en-GB')}</td>
                    <td className="mono-strong">{t.symbol || '—'}</td>
                    <td className="ink-dim">{t.slot ?? '—'}</td>
                    <td>
                      <span className={`side-badge ${isBuy ? 'buy' : 'sell'}`}>{t.side.toUpperCase()}</span>
                    </td>
                    <td className="num">{t.qty}</td>
                    <td className="num">{t.price}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      {canLoadOlder && (
        <div className="tape-foot">
          <button className="btn-mini" disabled={loadingOlder} onClick={loadOlder}>
            {loadingOlder ? 'Loading older fills…' : 'Load older fills'}
          </button>
        </div>
      )}
    </div>
  )
}
