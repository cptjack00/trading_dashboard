import { Fragment, useEffect, useState } from 'react'

type PnLPoint = { ts: number; slot: string; realized: number; unrealized: number }
type WinRatePoint = { ts: number; slot: string; wins: number; losses: number; open: boolean }
type FillsPoint = { ts: number; slot: string; count: number }
type TradeRow = { ts: number; symbol: string; side: string; price: number; qty: number; slot: string | null; fee: number | null }

// Matches live.py's SLOT_FILLS_LIMIT: the backend only offers per-slot fill
// lists for runs at or under it, so one page always holds a slot's whole day.
const SLOT_FILLS_LIMIT = 1000

function formatWinRate(wins: number, losses: number): string {
  const total = wins + losses
  return total === 0 ? '—' : `${((wins / total) * 100).toFixed(1)}% (${wins}-${losses})`
}

// `fillCount` changes whenever a live run fills on this slot, which refetches.
function SlotFills({ project, runId, slot, fillCount }: { project: string; runId: string; slot: string; fillCount: number }) {
  const [trades, setTrades] = useState<TradeRow[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const params = new URLSearchParams({ slot, limit: String(SLOT_FILLS_LIMIT) })
    let cancelled = false
    fetch(`/api/runs/${project}/${runId}/trades?${params}`)
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`))))
      .then((rows: TradeRow[]) => !cancelled && setTrades(rows.slice().reverse()))
      .catch((e: Error) => !cancelled && setError(e.message))
    return () => {
      cancelled = true
    }
  }, [project, runId, slot, fillCount])

  if (error) return <p className="overview-empty">Couldn't load fills: {error}</p>
  if (!trades) return <p className="overview-empty">Loading…</p>
  if (trades.length === 0) return <p className="overview-empty">No fills.</p>
  return (
    <table className="data-table slot-fills">
      <thead>
        <tr>
          <th>Time</th>
          <th>Symbol</th>
          <th>Side</th>
          <th>Qty</th>
          <th>Price</th>
          <th>Fee</th>
        </tr>
      </thead>
      <tbody>
        {trades.map((t, i) => (
          <tr key={i}>
            <td>{new Date(t.ts * 1000).toLocaleTimeString('en-GB')}</td>
            <td>{t.symbol}</td>
            <td className={t.side === 'buy' ? 'pos' : 'neg'}>{t.side}</td>
            <td>{t.qty}</td>
            <td>{t.price}</td>
            <td>{t.fee == null ? '—' : t.fee.toFixed(2)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function OpenPositions({ pnl, winRates }: { pnl: PnLPoint[]; winRates: WinRatePoint[] }) {
  const openSlots = winRates.filter((w) => w.open).map((w) => w.slot)
  if (openSlots.length === 0) return null

  const pnlBySlot = new Map(pnl.map((p) => [p.slot, p]))
  const totalUnrealized = openSlots.reduce((sum, slot) => sum + (pnlBySlot.get(slot)?.unrealized ?? 0), 0)

  return (
    <table className="data-table open-positions">
      <thead>
        <tr>
          <th colSpan={2}>Open positions</th>
        </tr>
        <tr>
          <th>Slot</th>
          <th>Unrealized PnL</th>
        </tr>
      </thead>
      <tbody>
        {openSlots.map((slot) => {
          const unrealized = pnlBySlot.get(slot)?.unrealized ?? 0
          return (
            <tr key={slot}>
              <td>{slot}</td>
              <td className={unrealized >= 0 ? 'run-pnl--pos' : 'run-pnl--neg'}>{unrealized.toFixed(2)}</td>
            </tr>
          )
        })}
      </tbody>
      <tfoot>
        <tr>
          <td>Total</td>
          <td className={totalUnrealized >= 0 ? 'run-pnl--pos' : 'run-pnl--neg'}>{totalUnrealized.toFixed(2)}</td>
        </tr>
      </tfoot>
    </table>
  )
}

export default function RunPerformance({
  pnl,
  winRates,
  fills,
  project,
  runId,
  slotFills,
}: {
  pnl: PnLPoint[]
  winRates: WinRatePoint[]
  fills: FillsPoint[]
  project: string
  runId: string
  // Low-fill runs only (backend decides): each slot row expands to its fills.
  slotFills: boolean
}) {
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const slots = [...new Set([...pnl, ...winRates, ...fills].map((r) => r.slot))].sort()
  if (slots.length === 0) {
    return <p className="overview-empty">No performance data yet.</p>
  }

  const pnlBySlot = new Map(pnl.map((p) => [p.slot, p]))
  const winRateBySlot = new Map(winRates.map((w) => [w.slot, w]))
  const fillsBySlot = new Map(fills.map((f) => [f.slot, f]))

  // Closed-trade PnL only - an open position's floating PnL lives in its own
  // space below instead of being folded into the same total (#11).
  const totalRealized = pnl.reduce((sum, p) => sum + p.realized, 0)
  const totalWins = winRates.reduce((sum, w) => sum + w.wins, 0)
  const totalLosses = winRates.reduce((sum, w) => sum + w.losses, 0)
  const totalFills = fills.reduce((sum, f) => sum + f.count, 0)

  return (
    <>
      <table className="data-table">
        <thead>
          <tr>
            <th>Slot</th>
            <th>Win rate</th>
            <th>Realized PnL</th>
            <th>Fills</th>
          </tr>
        </thead>
        <tbody>
          {slots.map((slot) => {
            const p = pnlBySlot.get(slot)
            const w = winRateBySlot.get(slot)
            const f = fillsBySlot.get(slot)
            const realized = p?.realized ?? 0
            const open = slotFills && expanded.has(slot)
            const toggle = () =>
              setExpanded((prev) => {
                const next = new Set(prev)
                if (!next.delete(slot)) next.add(slot)
                return next
              })
            return (
              <Fragment key={slot}>
                <tr>
                  <td>
                    {slotFills ? (
                      <button className="slot-toggle" onClick={toggle} aria-expanded={open}>
                        {open ? '▾' : '▸'} {slot}
                      </button>
                    ) : (
                      slot
                    )}
                  </td>
                  <td>{w ? formatWinRate(w.wins, w.losses) : '—'}</td>
                  <td className={realized >= 0 ? 'run-pnl--pos' : 'run-pnl--neg'}>{realized.toFixed(2)}</td>
                  <td>{f?.count ?? 0}</td>
                </tr>
                {open && (
                  <tr className="slot-fills-row">
                    <td colSpan={4}>
                      <SlotFills project={project} runId={runId} slot={slot} fillCount={f?.count ?? 0} />
                    </td>
                  </tr>
                )}
              </Fragment>
            )
          })}
        </tbody>
        <tfoot>
          <tr>
            <td>Total</td>
            <td>{formatWinRate(totalWins, totalLosses)}</td>
            <td className={totalRealized >= 0 ? 'run-pnl--pos' : 'run-pnl--neg'}>{totalRealized.toFixed(2)}</td>
            <td>{totalFills}</td>
          </tr>
        </tfoot>
      </table>
      <OpenPositions pnl={pnl} winRates={winRates} />
    </>
  )
}
