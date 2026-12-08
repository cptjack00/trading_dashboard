import { useEffect, useState } from 'react'
import { LineChart } from './charts'

// GET /api/runs/{project}/{run_id}/api-calls: broker API calls by category and
// HTTP code, from the run's health_log.jsonl (rustle and TickTrader-para alike).
type ApiCalls = {
  totals: Record<string, Record<string, number>>
  series: Record<string, Record<string, [number, number][]>>
}

const CATEGORIES: { key: string; label: string }[] = [
  { key: 'order_replace', label: 'Replace' },
  { key: 'order_place', label: 'Place' },
  { key: 'order_cancel', label: 'Cancel' },
  { key: 'order_status', label: 'Order status' },
  { key: 'other', label: 'Other' },
]

function codeColor(code: string): string {
  if (code.startsWith('2')) return '#16a34a'
  if (code === '429') return '#dc2626'
  if (code.startsWith('4')) return '#eab308'
  if (code.startsWith('5')) return '#a855f7'
  return '#64748b' // transport_error and anything unlabelled
}

const byCode = (a: string, b: string) => a.localeCompare(b, undefined, { numeric: true })

function useApiCalls(project: string, runId: string, pollMs: number | null): ApiCalls | null {
  const [data, setData] = useState<ApiCalls | null>(null)
  useEffect(() => {
    let cancelled = false
    const load = () =>
      fetch(`/api/runs/${encodeURIComponent(project)}/${encodeURIComponent(runId)}/api-calls`)
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => !cancelled && setData(d))
        .catch(() => !cancelled && setData(null))
    load()
    const id = pollMs ? window.setInterval(load, pollMs) : undefined
    return () => {
      cancelled = true
      window.clearInterval(id)
    }
  }, [project, runId, pollMs])
  return data
}

export default function RunApiCalls({ project, runId, live }: { project: string; runId: string; live: boolean }) {
  const data = useApiCalls(project, runId, live ? 5000 : null)
  const [hidden, setHidden] = useState<Set<string>>(() => new Set())
  if (data === null) return <p>Loading…</p>
  const shown = CATEGORIES.filter(({ key }) => data.totals[key])
  if (shown.length === 0) return <p className="overview-empty">No API call counts for this run (no health_log.jsonl).</p>

  const toggle = (label: string) =>
    setHidden((prev) => {
      const next = new Set(prev)
      if (!next.delete(label)) next.add(label)
      return next
    })

  return (
    <>
      {shown.map(({ key, label }) => {
        const totals = data.totals[key]
        const codes = Object.keys(totals).sort(byCode)
        const total = codes.reduce((n, c) => n + totals[c], 0)
        const series = data.series[key] ?? {}
        return (
          <section key={key}>
            <h3>
              {label} — {total.toLocaleString()} calls
            </h3>
            <p className="latency-stats">
              {codes.map((code, i) => (
                <span key={code} style={{ color: codeColor(code) }}>
                  {i > 0 && ' · '}
                  {code}: {totals[code].toLocaleString()}
                </span>
              ))}
            </p>
            <LineChart
              hiddenLabels={hidden}
              onToggleLabel={toggle}
              series={Object.keys(series)
                .sort(byCode)
                .map((code) => ({
                  label: `${code} /s`,
                  color: codeColor(code),
                  points: series[code].map(([x, y]) => ({ x, y })),
                }))}
            />
          </section>
        )
      })}
    </>
  )
}
