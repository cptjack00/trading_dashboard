import { gatewayLevel, useGateway } from './GatewayView'
import type { Run } from './RunList'

const PROJECTS = ['rustle', 'ticktrader'] as const
const PROJECT_LABEL: Record<string, string> = { rustle: 'RUSTLE', ticktrader: 'TICKTRADER-PARA' }

export default function Topstrip({ runs, onOpenGateway }: { runs: Run[]; onOpenGateway: () => void }) {
  const gw = useGateway('', 5000)
  const level = gatewayLevel(gw)
  const sources = Object.entries(gw?.status?.upstream ?? {}).filter(([, u]) => u.state !== 'disabled')
  return (
    <header className="topstrip">
      {PROJECTS.map((project) => {
        const projectRuns = runs.filter((r) => r.project === project)
        const liveRuns = projectRuns.filter((r) => r.run_type === 'live' && r.status !== 'backtest')
        const live = liveRuns.some((r) => r.status === 'live')
        // Backtest and paper-shadow PnL aren't real money moved - only real
        // live runs' PnL belongs in the account-level total up top.
        const pnl = liveRuns.reduce((sum, r) => sum + r.pnl, 0)
        return (
          <div className="channel" key={project}>
            <span className={`pulse-dot${live ? ' live' : ''}`} aria-hidden="true" />
            <div className="channel-body">
              <span className={`channel-name ${project}`}>{PROJECT_LABEL[project]}</span>
              <span className="channel-meta">
                {projectRuns.length} run{projectRuns.length === 1 ? '' : 's'}
                <span className={`channel-pnl ${pnl >= 0 ? 'pos' : 'neg'}`}>
                  {pnl >= 0 ? '+' : ''}
                  {pnl.toFixed(2)}
                </span>
              </span>
            </div>
          </div>
        )
      })}
      {gw?.available && (
        <button type="button" className="channel gw-channel" onClick={onOpenGateway} title="Market-data gateway">
          <span className={`gw-dot ${level}`} aria-hidden="true" />
          <div className="channel-body">
            <span className="channel-name">GATEWAY <span className={`gw-level ${level}`}>{level}</span></span>
            <span className="channel-meta">
              {sources.map(([src, u]) => (
                <span key={src} className={u.state === 'connected' ? '' : 'gw-bad'}>
                  {src === 'pinetree' ? 'PT' : src.toUpperCase()}
                </span>
              ))}
              {gw.status && <span>{gw.status.clients.length} clients</span>}
            </span>
          </div>
        </button>
      )}
    </header>
  )
}
