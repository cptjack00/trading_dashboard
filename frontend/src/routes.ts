export type RunTab = 'overview' | 'performance' | 'market' | 'latency' | 'api'

export type AppRoute =
  | { view: 'runs' }
  | { view: 'artifacts' }
  | { view: 'gateway' }
  | { view: 'artifact'; artifactId: string }
  | { view: 'run'; project: string; runId: string; tab?: RunTab }

const VALID_RUN_TABS = new Set<RunTab>(['overview', 'performance', 'market', 'latency', 'api'])

function safeDecode(segment: string): string {
  try {
    return decodeURIComponent(segment)
  } catch {
    return segment
  }
}

export function parseRoute(pathname: string, search = ''): AppRoute {
  const clean = pathname.replace(/\/+$/, '') || '/'
  if (clean === '/' || clean === '/runs') {
    return { view: 'runs' }
  }
  if (clean === '/gateway') {
    return { view: 'gateway' }
  }
  if (clean === '/artifacts') {
    return { view: 'artifacts' }
  }
  if (clean.startsWith('/artifacts/')) {
    const id = safeDecode(clean.slice('/artifacts/'.length))
    if (id) return { view: 'artifact', artifactId: id }
    return { view: 'artifacts' }
  }
  if (clean.startsWith('/runs/')) {
    const rest = clean.slice('/runs/'.length)
    const slash = rest.indexOf('/')
    if (slash > 0 && slash < rest.length - 1) {
      const project = safeDecode(rest.slice(0, slash))
      const runId = safeDecode(rest.slice(slash + 1))
      const params = new URLSearchParams(search)
      const rawTab = params.get('tab') as RunTab | null
      const tab = rawTab && VALID_RUN_TABS.has(rawTab) ? rawTab : undefined
      return { view: 'run', project, runId, tab }
    }
    return { view: 'runs' }
  }
  return { view: 'runs' }
}

export function formatRoute(route: AppRoute): string {
  switch (route.view) {
    case 'runs':
      return '/'
    case 'artifacts':
      return '/artifacts'
    case 'gateway':
      return '/gateway'
    case 'artifact':
      return `/artifacts/${encodeURIComponent(route.artifactId)}`
    case 'run': {
      const base = `/runs/${encodeURIComponent(route.project)}/${encodeURIComponent(route.runId)}`
      return route.tab && route.tab !== 'overview' ? `${base}?tab=${encodeURIComponent(route.tab)}` : base
    }
  }
}

export function pushRoute(route: AppRoute): void {
  const target = formatRoute(route)
  const current = `${window.location.pathname}${window.location.search}`
  if (current !== target) {
    window.history.pushState(null, '', target)
  }
}

export function replaceRoute(route: AppRoute): void {
  const target = formatRoute(route)
  const current = `${window.location.pathname}${window.location.search}`
  if (current !== target) {
    window.history.replaceState(null, '', target)
  }
}

export async function copyCurrentUrl(): Promise<boolean> {
  const url = window.location.href
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(url)
      return true
    } catch {
      // fall through to textarea fallback
    }
  }
  try {
    const el = document.createElement('textarea')
    el.value = url
    el.setAttribute('readonly', '')
    el.style.position = 'fixed'
    el.style.opacity = '0'
    document.body.appendChild(el)
    el.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(el)
    return ok
  } catch {
    return false
  }
}
