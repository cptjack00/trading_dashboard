import { useEffect, useRef, useState } from 'react'
import CopyLinkButton from './CopyLinkButton'
import { PnLReportView, type PnLReport } from './PnLReports'
import type { Run } from './RunList'

export type ArtifactKind = 'research' | 'note' | 'pnl_report'

export type ArtifactItem = {
  artifact_id: string
  kind: ArtifactKind
  title: string
  date: string
  tags: string[]
  summary: string
  metric: string
  status: string
  created_at: number
  filename?: string
  content?: string
  pnl_report?: PnLReport
}

type ArtifactListResponse = {
  artifacts: ArtifactItem[]
  tags: string[]
}

type KpiCardSpec = {
  label: string
  value: string
  tone?: 'pos' | 'neg' | 'flat'
  sub?: string
}

type ChartSeriesSpec = {
  label: string
  color: string
  width?: number
  values: number[]
}

type ChartBlockSpec = {
  type: 'line' | 'bar'
  title?: string
  labels: string[]
  series: ChartSeriesSpec[]
}

function resolveColor(c: string): string {
  if (!c.startsWith('var(')) return c
  const name = c.slice(4, -1).trim()
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return v || '#3ed598'
}

function ArtifactChart({ spec }: { spec: ChartBlockSpec }) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const wrapRef = useRef<HTMLDivElement | null>(null)
  const [hidden, setHidden] = useState<Set<string>>(() => new Set())
  const [hoverIdx, setHoverIdx] = useState<number>(-1)

  const toggleSeries = (label: string) => {
    setHidden((prev) => {
      const next = new Set(prev)
      if (next.has(label)) next.delete(label)
      else next.add(label)
      return next
    })
  }

  useEffect(() => {
    const canvas = canvasRef.current
    const wrap = wrapRef.current
    if (!canvas || !wrap) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const draw = () => {
      const rect = wrap.getBoundingClientRect()
      const dpr = window.devicePixelRatio || 1
      const W = Math.max(240, Math.floor(rect.width))
      const H = 260
      canvas.width = W * dpr
      canvas.height = H * dpr
      canvas.style.width = `${W}px`
      canvas.style.height = `${H}px`
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
      ctx.clearRect(0, 0, W, H)

      const ink = resolveColor('var(--ink)')
      const dim = resolveColor('var(--ink-dim)')
      const hairline = resolveColor('var(--hairline)')
      const pad = { l: 54, r: 16, t: 14, b: 26 }
      const pw = W - pad.l - pad.r
      const ph = H - pad.t - pad.b

      const visible = spec.series.filter((s) => !hidden.has(s.label))
      if (visible.length === 0 || spec.labels.length === 0) return

      const allVals = visible.flatMap((s) => s.values)
      let ymin = Math.min(0, ...allVals)
      let ymax = Math.max(0, ...allVals)
      const span = ymax - ymin || 1
      ymin -= span * 0.08
      ymax += span * 0.08

      const yOf = (v: number) => pad.t + ph - ((v - ymin) / (ymax - ymin)) * ph
      const y0 = yOf(0)

      // Horizontal grid
      ctx.strokeStyle = hairline
      ctx.lineWidth = 1
      ctx.font = '11px monospace'
      ctx.fillStyle = dim
      ctx.textAlign = 'right'
      for (let g = 0; g <= 4; g++) {
        const val = ymin + (g / 4) * (ymax - ymin)
        const y = yOf(val)
        ctx.beginPath()
        ctx.moveTo(pad.l, y)
        ctx.lineTo(W - pad.r, y)
        ctx.stroke()
        ctx.fillText(Math.round(val).toString(), pad.l - 6, y + 4)
      }

      // Zero line
      ctx.strokeStyle = ink
      ctx.globalAlpha = 0.3
      ctx.beginPath()
      ctx.moveTo(pad.l, y0)
      ctx.lineTo(W - pad.r, y0)
      ctx.stroke()
      ctx.globalAlpha = 1

      const n = spec.labels.length
      if (spec.type === 'line') {
        const xOf = (i: number) => pad.l + (n > 1 ? (i / (n - 1)) * pw : pw / 2)
        // X-axis ticks (up to ~9 evenly spaced labels)
        const step = Math.max(1, Math.floor(n / 8))
        ctx.textAlign = 'center'
        ctx.fillStyle = dim
        for (let i = 0; i < n; i += step) {
          ctx.fillText(spec.labels[i], xOf(i), H - 8)
        }
        visible.forEach((s) => {
          ctx.strokeStyle = resolveColor(s.color)
          ctx.lineWidth = s.width ?? 1.8
          ctx.beginPath()
          s.values.forEach((v, i) => {
            const x = xOf(i)
            const y = yOf(v)
            if (i === 0) ctx.moveTo(x, y)
            else ctx.lineTo(x, y)
          })
          ctx.stroke()
        })
        if (hoverIdx >= 0 && hoverIdx < n) {
          const hx = xOf(hoverIdx)
          ctx.strokeStyle = dim
          ctx.setLineDash([3, 3])
          ctx.lineWidth = 1
          ctx.beginPath()
          ctx.moveTo(hx, pad.t)
          ctx.lineTo(hx, pad.t + ph)
          ctx.stroke()
          ctx.setLineDash([])
          visible.forEach((s) => {
            ctx.fillStyle = resolveColor(s.color)
            ctx.beginPath()
            ctx.arc(hx, yOf(s.values[hoverIdx] ?? 0), 3.5, 0, Math.PI * 2)
            ctx.fill()
          })
        }
      } else {
        const grpW = pw / n
        const bw = Math.max(5, (grpW * 0.72) / visible.length)
        spec.labels.forEach((lbl, i) => {
          const gx = pad.l + i * grpW + grpW * 0.14
          visible.forEach((s, si) => {
            const v = s.values[i] ?? 0
            const x = gx + si * bw
            const y = yOf(v)
            ctx.fillStyle = resolveColor(s.color)
            ctx.fillRect(x, Math.min(y, y0), Math.max(2, bw - 2), Math.max(1, Math.abs(y - y0)))
          })
          ctx.fillStyle = dim
          ctx.textAlign = 'center'
          ctx.fillText(lbl, pad.l + (i + 0.5) * grpW, H - 8)
        })
      }
    }

    draw()
    const obs = new ResizeObserver(draw)
    obs.observe(wrap)
    return () => obs.disconnect()
  }, [spec, hidden, hoverIdx])

  const visible = spec.series.filter((s) => !hidden.has(s.label))

  return (
    <div className="panel artifact-chart-panel">
      {spec.title && (
        <div className="panel-head">
          <span className="eyebrow">{spec.title}</span>
          {hoverIdx >= 0 && hoverIdx < spec.labels.length && (
            <span className="panel-count mono-strong">{spec.labels[hoverIdx]}</span>
          )}
        </div>
      )}
      <div className="artifact-chart-legend">
        {spec.series.map((s) => {
          const isOff = hidden.has(s.label)
          return (
            <button
              key={s.label}
              type="button"
              className={`artifact-legend-btn${isOff ? ' off' : ''}`}
              onClick={() => toggleSeries(s.label)}
            >
              <span className="artifact-legend-dot" style={{ background: s.color }} />
              <span>{s.label}</span>
              {hoverIdx >= 0 && hoverIdx < s.values.length && !isOff && (
                <span className="mono-strong">
                  {s.values[hoverIdx] >= 0 ? '+' : ''}
                  {s.values[hoverIdx].toFixed(1)}
                </span>
              )}
            </button>
          )
        })}
      </div>
      <div
        ref={wrapRef}
        className="artifact-chart-wrap"
        onMouseMove={(e) => {
          const rect = e.currentTarget.getBoundingClientRect()
          const mx = e.clientX - rect.left
          const padL = 54
          const padR = 16
          const pw = rect.width - padL - padR
          if (mx < padL || mx > rect.width - padR || spec.labels.length === 0 || visible.length === 0) {
            setHoverIdx(-1)
            return
          }
          const idx =
            spec.type === 'line'
              ? Math.round(((mx - padL) / pw) * (spec.labels.length - 1))
              : Math.floor(((mx - padL) / pw) * spec.labels.length)
          setHoverIdx(Math.max(0, Math.min(spec.labels.length - 1, idx)))
        }}
        onMouseLeave={() => setHoverIdx(-1)}
      >
        <canvas ref={canvasRef} style={{ width: '100%', height: '260px', display: 'block' }} />
      </div>
    </div>
  )
}

function renderInline(text: string): React.ReactNode[] {
  const parts: React.ReactNode[] = []
  const re = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)/g
  let last = 0
  let match: RegExpExecArray | null
  let key = 0
  while ((match = re.exec(text)) !== null) {
    if (match.index > last) parts.push(text.slice(last, match.index))
    const tok = match[0]
    if (tok.startsWith('**') && tok.endsWith('**')) {
      parts.push(<strong key={key++}>{tok.slice(2, -2)}</strong>)
    } else if (tok.startsWith('`') && tok.endsWith('`')) {
      parts.push(<code key={key++} className="artifact-code">{tok.slice(1, -1)}</code>)
    } else if (tok.startsWith('*') && tok.endsWith('*')) {
      parts.push(<em key={key++}>{tok.slice(1, -1)}</em>)
    }
    last = match.index + tok.length
  }
  if (last < text.length) parts.push(text.slice(last))
  return parts
}

function ArtifactMarkdown({ content }: { content: string }) {
  const lines = content.split('\n')
  const blocks: React.ReactNode[] = []
  let i = 0
  let key = 0

  while (i < lines.length) {
    const line = lines[i]
    const trimmed = line.trim()

    if (!trimmed) {
      i++
      continue
    }

    // Fenced blocks: ```kpi, ```chart, or standard code block
    if (trimmed.startsWith('```')) {
      const lang = trimmed.slice(3).trim().toLowerCase()
      const buf: string[] = []
      i++
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        buf.push(lines[i])
        i++
      }
      i++ // skip closing fence
      const raw = buf.join('\n')
      if (lang === 'kpi') {
        try {
          const cards: KpiCardSpec[] = JSON.parse(raw)
          blocks.push(
            <div key={key++} className="kpi-strip">
              {cards.map((c, idx) => (
                <div key={idx} className="kpi-card">
                  <span className="eyebrow">{c.label}</span>
                  <span className={`kpi-value ${c.tone ?? ''}`}>{c.value}</span>
                  {c.sub && <span className="kpi-sub">{c.sub}</span>}
                </div>
              ))}
            </div>,
          )
          continue
        } catch {
          // fall through to code block
        }
      }
      if (lang === 'chart') {
        try {
          const spec: ChartBlockSpec = JSON.parse(raw)
          blocks.push(<ArtifactChart key={key++} spec={spec} />)
          continue
        } catch {
          // fall through to code block
        }
      }
      blocks.push(
        <pre key={key++} className="artifact-pre">
          <code>{raw}</code>
        </pre>,
      )
      continue
    }

    // Headings
    if (trimmed.startsWith('### ')) {
      blocks.push(<h3 key={key++} className="artifact-h3">{renderInline(trimmed.slice(4))}</h3>)
      i++
      continue
    }
    if (trimmed.startsWith('## ')) {
      blocks.push(<h2 key={key++} className="artifact-h2">{renderInline(trimmed.slice(3))}</h2>)
      i++
      continue
    }
    if (trimmed.startsWith('# ')) {
      blocks.push(<h1 key={key++} className="artifact-h1">{renderInline(trimmed.slice(2))}</h1>)
      i++
      continue
    }

    // Horizontal rule
    if (trimmed === '---' || trimmed === '***') {
      blocks.push(<hr key={key++} className="artifact-hr" />)
      i++
      continue
    }

    // Blockquote
    if (trimmed.startsWith('> ')) {
      const qLines: string[] = []
      while (i < lines.length && lines[i].trim().startsWith('> ')) {
        qLines.push(lines[i].trim().slice(2))
        i++
      }
      blocks.push(
        <blockquote key={key++} className="artifact-quote">
          {qLines.map((ql, qi) => (
            <p key={qi}>{renderInline(ql)}</p>
          ))}
        </blockquote>,
      )
      continue
    }

    // Markdown table
    if (trimmed.startsWith('|') && i + 1 < lines.length && /^\|[\s:|-]+\|$/.test(lines[i + 1].trim())) {
      const parseRow = (r: string) =>
        r
          .trim()
          .replace(/^\|/, '')
          .replace(/\|$/, '')
          .split('|')
          .map((c) => c.trim())
      const headers = parseRow(trimmed)
      const aligns = parseRow(lines[i + 1]).map((c) => (c.endsWith(':') && !c.startsWith(':') ? 'num' : ''))
      i += 2
      const rows: string[][] = []
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(parseRow(lines[i]))
        i++
      }
      blocks.push(
        <div key={key++} className="panel">
          <div className="tape-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  {headers.map((h, hi) => (
                    <th key={hi} className={aligns[hi]}>
                      {renderInline(h)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, ri) => (
                  <tr key={ri}>
                    {row.map((cell, ci) => (
                      <td key={ci} className={aligns[ci]}>
                        {renderInline(cell)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>,
      )
      continue
    }

    // Unordered or ordered list
    if (/^([-*]|\d+\.)\s+/.test(trimmed)) {
      const ordered = /^\d+\.\s+/.test(trimmed)
      const items: string[] = []
      while (i < lines.length && /^([-*]|\d+\.)\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^([-*]|\d+\.)\s+/, ''))
        i++
      }
      const Tag = ordered ? 'ol' : 'ul'
      blocks.push(
        <Tag key={key++} className="artifact-list">
          {items.map((it, idx) => (
            <li key={idx}>{renderInline(it)}</li>
          ))}
        </Tag>,
      )
      continue
    }

    // Paragraph
    const pLines: string[] = []
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trim().startsWith('#') &&
      !lines[i].trim().startsWith('```') &&
      !lines[i].trim().startsWith('|') &&
      !lines[i].trim().startsWith('> ') &&
      !/^([-*]|\d+\.)\s+/.test(lines[i].trim())
    ) {
      pLines.push(lines[i].trim())
      i++
    }
    blocks.push(<p key={key++} className="artifact-p">{renderInline(pLines.join(' '))}</p>)
  }

  return <div className="artifact-md">{blocks}</div>
}

export function ArtifactView({
  artifact,
  onBack,
  onDelete,
}: {
  artifact: ArtifactItem
  onBack: () => void
  onDelete: (artifactId: string) => void
}) {
  const [detail, setDetail] = useState<ArtifactItem>(artifact)
  const [loading, setLoading] = useState(
    artifact.kind === 'pnl_report' ? !artifact.pnl_report : artifact.content === undefined,
  )

  useEffect(() => {
    let cancelled = false
    setDetail(artifact)
    const needsFetch = artifact.kind === 'pnl_report' ? !artifact.pnl_report : artifact.content === undefined
    if (!needsFetch) {
      setLoading(false)
      return
    }
    setLoading(true)
    fetch(`/api/artifacts/${encodeURIComponent(artifact.artifact_id)}`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data: ArtifactItem | null) => {
        if (!cancelled && data) setDetail(data)
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [artifact])

  if (detail.kind === 'pnl_report' && detail.pnl_report) {
    return <PnLReportView report={detail.pnl_report} onBack={onBack} onDelete={onDelete} />
  }

  return (
    <div className="pnl-report-view artifact-doc-view">
      <div className="stage-head">
        <div className="stage-title-row">
          <span className="eyebrow">
            {detail.kind === 'note' ? 'Research Note' : 'Research Report'} · {detail.date}
          </span>
          <span className="stage-title">{detail.title}</span>
          {detail.metric && <span className="tag rustle">{detail.metric}</span>}
        </div>
        <div className="action-actions">
          <CopyLinkButton />
          <button className="action-btn stop" onClick={() => onDelete(detail.artifact_id)}>
            Delete
          </button>
          <button className="action-cancel" onClick={onBack}>
            Close
          </button>
        </div>
      </div>

      {detail.tags.length > 0 && (
        <div className="artifact-tag-row">
          {detail.tags.map((t) => (
            <span key={t} className="chip chip-project rustle">
              #{t}
            </span>
          ))}
        </div>
      )}

      {loading ? (
        <div className="panel chart-pad">
          <p className="overview-empty">Loading artifact…</p>
        </div>
      ) : (
        <ArtifactMarkdown content={detail.content ?? ''} />
      )}
    </div>
  )
}

export function ArtifactsPanel({
  rustleRuns,
  activeArtifactId,
  refreshToken,
  onSelectArtifact,
  onSelectPnLReport,
}: {
  rustleRuns: Run[]
  activeArtifactId?: string
  refreshToken: number
  onSelectArtifact: (artifact: ArtifactItem) => void
  onSelectPnLReport: (report: PnLReport) => void
}) {
  const [kindFilter, setKindFilter] = useState<'' | ArtifactKind>('')
  const [query, setQuery] = useState('')
  const [tagFilter, setTagFilter] = useState('')
  const [dateFilter, setDateFilter] = useState('')
  const [artifacts, setArtifacts] = useState<ArtifactItem[]>([])
  const [availableTags, setAvailableTags] = useState<string[]>([])
  const [showBuilder, setShowBuilder] = useState(false)
  const [showNewNote, setShowNewNote] = useState(false)

  // New note form state
  const [noteTitle, setNoteTitle] = useState('')
  const [noteKind, setNoteKind] = useState<'research' | 'note'>('note')
  const [noteTags, setNoteTags] = useState('')
  const [noteMetric, setNoteMetric] = useState('')
  const [noteBody, setNoteBody] = useState('')
  const [savingNote, setSavingNote] = useState(false)

  // PnL builder state
  const [selectedRunIds, setSelectedRunIds] = useState<string[]>([])
  const [windowSpec, setWindowSpec] = useState('auto')
  const [building, setBuilding] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function loadArtifacts() {
    const params = new URLSearchParams()
    if (kindFilter) params.set('kind', kindFilter)
    if (query.trim()) params.set('q', query.trim())
    if (tagFilter) params.set('tag', tagFilter)
    if (dateFilter) params.set('date', dateFilter)
    const res = await fetch(`/api/artifacts?${params}`)
    if (res.ok) {
      const data: ArtifactListResponse = await res.json()
      setArtifacts(data.artifacts)
      setAvailableTags(data.tags)
    }
  }

  useEffect(() => {
    const timer = setTimeout(() => {
      loadArtifacts()
    }, 150)
    return () => clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kindFilter, query, tagFilter, dateFilter, refreshToken])

  function toggleRun(runId: string) {
    setSelectedRunIds((prev) => (prev.includes(runId) ? prev.filter((id) => id !== runId) : [...prev, runId]))
  }

  async function handleBuildPnL() {
    if (selectedRunIds.length === 0) return
    setBuilding(true)
    setError(null)
    const res = await fetch('/api/pnl-reports', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        run_ids: selectedRunIds,
        window: windowSpec.trim() || 'auto',
      }),
    })
    setBuilding(false)
    if (res.ok) {
      const created: PnLReport = await res.json()
      setSelectedRunIds([])
      setShowBuilder(false)
      await loadArtifacts()
      onSelectPnLReport(created)
    } else {
      const body = await res.json().catch(() => null)
      setError(body?.detail ?? 'Could not create PnL report')
    }
  }

  async function handleSaveNote() {
    if (!noteTitle.trim() || !noteBody.trim()) return
    setSavingNote(true)
    setError(null)
    const res = await fetch('/api/artifacts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        title: noteTitle.trim(),
        kind: noteKind,
        tags: noteTags
          .split(',')
          .map((t) => t.trim())
          .filter(Boolean),
        metric: noteMetric.trim(),
        content: noteBody,
      }),
    })
    setSavingNote(false)
    if (res.ok) {
      const created: ArtifactItem = await res.json()
      setNoteTitle('')
      setNoteTags('')
      setNoteMetric('')
      setNoteBody('')
      setShowNewNote(false)
      await loadArtifacts()
      onSelectArtifact(created)
    } else {
      const body = await res.json().catch(() => null)
      setError(body?.detail ?? 'Could not save note')
    }
  }

  const candidateRuns = rustleRuns.filter((r) => r.project === 'rustle')

  return (
    <div className="pnl-reports-rail artifacts-rail">
      {/* Independent Artifact Filters (not shared with Runs) */}
      <div className="rail-tabs">
        {(['', 'research', 'note', 'pnl_report'] as const).map((k) => (
          <button
            key={k || 'all'}
            className={`rail-tab${kindFilter === k ? ' on' : ''}`}
            onClick={() => setKindFilter(k)}
          >
            {k === '' ? 'All' : k === 'research' ? 'Research' : k === 'note' ? 'Notes' : 'PnL'}
          </button>
        ))}
      </div>

      <div className="rail-filters">
        <input
          type="search"
          placeholder="Search artifacts, tags, content…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <div className="artifact-filter-row">
          <select value={tagFilter} onChange={(e) => setTagFilter(e.target.value)} aria-label="Filter by tag">
            <option value="">All tags</option>
            {availableTags.map((t) => (
              <option key={t} value={t}>
                #{t}
              </option>
            ))}
          </select>
          <input
            type="date"
            aria-label="Filter artifacts by date"
            value={dateFilter}
            onChange={(e) => setDateFilter(e.target.value)}
          />
          {(query || tagFilter || dateFilter || kindFilter) && (
            <button
              type="button"
              className="btn-mini"
              onClick={() => {
                setKindFilter('')
                setQuery('')
                setTagFilter('')
                setDateFilter('')
              }}
              title="Clear artifact filters"
            >
              Clear
            </button>
          )}
        </div>
        <div className="artifact-quick-actions">
          <button
            type="button"
            className={`btn-mini${showNewNote ? ' go' : ''}`}
            onClick={() => {
              setShowNewNote((v) => !v)
              setShowBuilder(false)
            }}
          >
            + New Note
          </button>
          <button
            type="button"
            className={`btn-mini${showBuilder ? ' go' : ''}`}
            onClick={() => {
              setShowBuilder((v) => !v)
              setShowNewNote(false)
            }}
          >
            + PnL Compare
          </button>
        </div>
      </div>

      {/* Inline New Research Note composer */}
      {showNewNote && (
        <div className="pnl-builder-box">
          <span className="eyebrow">New Research Note (Markdown)</span>
          <input
            type="text"
            placeholder="Title…"
            value={noteTitle}
            onChange={(e) => setNoteTitle(e.target.value)}
          />
          <div className="artifact-filter-row">
            <select value={noteKind} onChange={(e) => setNoteKind(e.target.value as 'research' | 'note')}>
              <option value="research">Research Report</option>
              <option value="note">Note</option>
            </select>
            <input
              type="text"
              placeholder="Metric (e.g. +1,244 pts)"
              value={noteMetric}
              onChange={(e) => setNoteMetric(e.target.value)}
            />
          </div>
          <input
            type="text"
            placeholder="Tags (comma-separated, e.g. vn30f1m, mr)"
            value={noteTags}
            onChange={(e) => setNoteTags(e.target.value)}
          />
          <textarea
            rows={5}
            className="artifact-textarea"
            placeholder="# Findings&#10;Write markdown here…"
            value={noteBody}
            onChange={(e) => setNoteBody(e.target.value)}
          />
          <div className="pnl-builder-controls">
            <button
              className="btn-mini go"
              disabled={!noteTitle.trim() || !noteBody.trim() || savingNote}
              onClick={handleSaveNote}
            >
              {savingNote ? 'Saving…' : 'Save Artifact'}
            </button>
            <button className="btn-mini" onClick={() => setShowNewNote(false)}>
              Cancel
            </button>
          </div>
          {error && (
            <p role="alert" className="claude-error">
              {error}
            </p>
          )}
        </div>
      )}

      {/* Collapsible Live vs BT PnL Report Builder */}
      {showBuilder && (
        <div className="pnl-builder-box">
          <span className="eyebrow">Build Live vs BT Report (Join 1+ Windows)</span>
          {candidateRuns.length === 0 ? (
            <p className="overview-empty">No rustle runs currently loaded.</p>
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
            />
            <button
              className="btn-mini go"
              disabled={selectedRunIds.length === 0 || building}
              onClick={handleBuildPnL}
            >
              {building ? 'Building…' : 'Build'}
            </button>
          </div>
          {error && (
            <p role="alert" className="claude-error">
              {error}
            </p>
          )}
        </div>
      )}

      <div className="pnl-saved-head">
        <span className="eyebrow">Artifacts ({artifacts.length})</span>
      </div>

      {artifacts.length === 0 ? (
        <p className="overview-empty">No artifacts match the current filter.</p>
      ) : (
        <ul className="run-list">
          {artifacts.map((art) => {
            const isActive = activeArtifactId === art.artifact_id
            const metricPos = art.metric.includes('+')
            const metricNeg = art.metric.includes('-') && !metricPos
            return (
              <li
                key={art.artifact_id}
                className={`run-ticket artifact-ticket channel-rustle${isActive ? ' active' : ''}`}
                onClick={() => onSelectArtifact(art)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    onSelectArtifact(art)
                  }
                }}
              >
                <div className="artifact-ticket-top">
                  <span
                    className={`ticket-status ${
                      art.kind === 'pnl_report'
                        ? art.status === 'succeeded'
                          ? 'live'
                          : art.status === 'failed'
                            ? 'crashed'
                            : 'backtest'
                        : 'backtest'
                    }`}
                  />
                  <span className="ticket-name" title={art.title}>
                    {art.title}
                  </span>
                  {art.metric && (
                    <span className={`ticket-pnl ${metricPos ? 'pos' : metricNeg ? 'neg' : 'flat'}`}>
                      {art.metric}
                    </span>
                  )}
                </div>
                <div className="artifact-ticket-meta">
                  <span className="chip chip-project rustle">
                    {art.kind === 'pnl_report' ? 'PNL' : art.kind === 'note' ? 'NOTE' : 'RESEARCH'}
                  </span>
                  <span className="chip chip-status">{art.date}</span>
                  {art.tags.slice(0, 2).map((t) => (
                    <span key={t} className="chip chip-status">
                      #{t}
                    </span>
                  ))}
                </div>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
