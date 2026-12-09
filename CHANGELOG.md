# Changelog

## [Unreleased]

### Added

- **API calls** run tab (`backend/src/signal_deck/api_calls.py`,
  `frontend/src/RunApiCalls.tsx`): `GET /api/runs/{project}/{run_id}/api-calls`
  reads the run's `health_log.jsonl` (rustle, and now TickTrader-para in the
  same scheme) and returns broker API call totals and calls/s per HTTP code for
  replace, place, cancel, order status and other. Rate-limit 429s show in red.

- Market-data gateway monitoring (`backend/src/signal_deck/gateway.py`,
  `frontend/src/GatewayView.tsx`, `frontend/src/Topstrip.tsx`,
  `frontend/src/RunOverview.tsx`): `GET /api/gateway?date=` reads rustle
  `tt-md-gateway`'s `status.json` and `health_log_YYYYMMDD.jsonl` from
  `SIGNAL_DECK_GATEWAY_DIR` (default `$SIGNAL_DECK_RUSTLE_CWD/data/_gateway`).
  A **GATEWAY** Topstrip pill shows ok / warn / down / off and opens the
  `/gateway` view, which lists upstream sources, clients, drop/eviction
  counters, and the feed-latency charts. A live run's Latency tab also shows
  the gateway's `md:*` feed latency for that run's time window.

- Latency chart outlier controls (`frontend/src/RunLatency.tsx`,
  `frontend/src/charts.tsx`, `frontend/src/index.css`): added a **Linear / Log**
  y-axis scale toggle (`PriceScaleMode.Logarithmic`), clickable series legend
  toggles (`mean`, `p99`, `p999`) that hide/show series and rescale the axis,
  and a **Clip outliers (p95)** toggle (`autoscaleInfoProvider`) that caps the
  y-axis at 1.15× the 95th percentile while preserving true spike values in the
  crosshair tooltip.

- Shareable frontend URL paths and Copy Link button (`backend/src/signal_deck/app.py`,
  `frontend/src/routes.ts`, `frontend/src/CopyLinkButton.tsx`, `frontend/src/App.tsx`,
  `frontend/src/Artifacts.tsx`, `frontend/src/PnLReports.tsx`, `frontend/src/RunOverview.tsx`):
  - Added SPA fallback routing in FastAPI so direct deep links (`/artifacts`,
    `/artifacts/<artifact_id>`, `/runs/<project>/<run_id>?tab=<tab>`) serve
    `index.html` while keeping `/api/*` 404s and static assets intact.
  - Added browser History API navigation (`pushState` / `popstate`) so sharing
    links, reloading pages, and using browser Back/Forward preserve the active
    artifact, run, or tab (including across login and mobile auto-collapse).
  - Added a **Copy link** button to Artifact, PnL Report, and Run headers with
    an HTTP-safe clipboard fallback for Tailscale `http://...:8000` URLs.

- Dedicated on-demand Market endpoint (`GET /api/runs/{project}/{run_id}/market`,
  `backend/src/signal_deck/app.py`, `backend/src/signal_deck/live.py`,
  `frontend/src/RunOverview.tsx`, `frontend/src/RunMarket.tsx`): opening a run
  now fetches `/overview?include_market=false` for instant Overview/Performance
  first paint and lazily loads full-day 1-second-bucketed market price charts
  only when the **Market** tab is opened.
- Resizable sidebar rail (`frontend/src/App.tsx`, `frontend/src/index.css`):
  added a vertical drag handle on the right edge of the left rail (`240px` to
  `720px`, persisted in `localStorage` under `signal_deck_rail_width`, with
  double-click to reset to default `340px`).

### Changed

- Faster run discovery, overview loading, and latency/market log parsing:
  - `TickTraderLatencyAdapter` (`backend/src/signal_deck/sources/ticktrader.py`):
    replaced per-line `bisect.insort` into a contiguous Python list ($O(N^2)$
    across hundreds of thousands of `data_latency.jsonl` / `api_latency.jsonl`
    events) and per-line `json.loads` / `datetime.fromisoformat` with dual
    min-heaps tracking exact order-statistic `p99` and `p999` in $O(\log k)$
    time, fast byte-regex extraction with cached hour-prefix ISO timestamp
    arithmetic, and 1-second time bucketing (`LATENCY_BUCKET_SECONDS = 1`) so
    emitted latency series and JSON payloads stay compact.
  - `RustleHealthLogAdapter` (`backend/src/signal_deck/sources/rustle.py`):
    skips empty heartbeat lines before `json.loads`, caches histogram `le`
    bucket bounds once per channel, operates on plain integer count arrays, and
    uses `bisect_left` for quantile interpolation.
  - `RustleAdapter` (`backend/src/signal_deck/sources/rustle.py`): pre-filters
    raw lines for `"FILLED"`, `"MARK"`, and `"OPEN_MARK"` before calling
    `json.loads` (skipping the ~99.9% `OPEN`/`REPLACED`/`CANCELLED` lines on
    200+ MB logs, ~6× faster) and replaces per-line `datetime.strptime` with
    precomputed midnight epoch + `HH:MM:SS.mmm` slice arithmetic.
  - `read_bucketed_market_prices` (`backend/src/signal_deck/sources/market_data.py`,
    `backend/src/signal_deck/live.py`): full-day market tick files
    (`data/{symbol}/tick_data/{YYYYMMDD}.txt`) are deduplicated by `HH:MM:SS`
    second prefix before regex/float parsing (~45 ms for a 13.5 MB / 132k-line
    day), bucketed to 1-second resolution (`PRICE_BUCKET_SECONDS = 1`, matching
    `lightweight-charts`' integer-second time axis), and cached by
    `(path, day, bucket_seconds) -> (st_size, st_mtime_ns)` so repeat views and
    runs sharing an instrument on the same day resolve in 0 ms.
  - Run PnL & latency snapshot caching (`backend/src/signal_deck/runs.py`,
    `backend/src/signal_deck/live.py`): cached `(size, mtime_ns) -> pnl` for
    all `rustle` (`trade_log.jsonl`) and `ticktrader` (`trade_log.csv`) runs,
    cached one-shot latency file snapshots by `(size, mtime_ns)`, and added
    direct path resolution in `find_run` before falling back to a full
    directory walk.

- Deterministic Live vs Backtest PnL Report Builder & Multi-Window Stitching
  (`backend/src/signal_deck/pnl_report.py`, `frontend/src/PnLReports.tsx`):
  replaced the headless Claude CLI spawn with a self-contained, deterministic
  programmatic report builder rendered directly inside Signal Deck (no external
  online artifacts or interactive shell approvals required).
  - **Automatic Backtest Resolution & Safe Replay**: for any `rustle` live run
    (`live_<stem>/<date>`), resolves its counterpart backtest log
    (`bt_<stem>/<date>`). If the backtest has not been run yet, generates a
    checkpoint-free throwaway config (`bt_<stem>.toml` with all
    `[multi_symbol.slots.config.memory]` blocks stripped and `from_date =
    to_date = <date>`) in a temporary scratch directory outside `configs/` and
    runs `SIGNAL_DECK_RUSTLE_BACKTEST_CMD` (`tt-replay`).
  - **Multi-Window Join / Stitch**: select 1 or more `rustle` live runs from
    different windows on the same day (e.g. a morning session and an afternoon
    session after a config switch or restart) via the **PnL Reports** rail tab
    or the **Compare** view. Segments are sorted chronologically, clipped so
    consecutive windows never overlap, evaluated using per-slot PnL deltas
    (`end - pre_window_baseline`) within each window, and stitched additively
    into one continuous Live cumulative PnL curve and one continuous Backtest
    cumulative PnL curve across the trading day.
  - **On-Dashboard Report View & Date Filtering**: reports are persisted in
    `SIGNAL_DECK_PNL_REPORTS_FILE` (`pnl_reports.json`), filterable by date via
    `GET /api/pnl-reports?date=YYYY-MM-DD`, and display window summary chips,
    a 5-card KPI strip (Backtest PnL, Live PnL, Execution Gap, Avg Win, Avg
    Loss), an interactive stitched step chart, automated execution/slippage
    findings, a per-slot breakdown table with visual gap bars (when configs
    share identical slots), and 2-minute interval snapshots.
- Date filter for historical trading days: `GET /api/runs` now accepts an
  optional `date` query parameter (`YYYY-MM-DD` or `YYYYMMDD`). When set,
  discovery surfaces manifest-backed and manifest-less runs for that specific
  trading day (instead of only today's / currently-alive runs), and `find_run`
  resolves historical manifest-less runs across all dates so their detail
  views, trade tapes, and Claude `compare-run-pnl` jobs work on weekends or
  past sessions. The Runs rail now includes a date picker with previous/next
  day steppers (`‹` / `›`) and quick-jump pills (**Today / Live**,
  **Yesterday**, **Last Fri**), scoping both the rail list and topstrip totals.
- Claude `compare-run-pnl` launcher for `rustle` runs: the run detail header
  (and the multi-run comparison view) now includes a **Claude PnL Compare**
  control that spawns a background headless Claude process (`SIGNAL_DECK_CLAUDE_CMD`,
  defaulting to `claude -p`) inside `SIGNAL_DECK_RUSTLE_CWD` with the
  `compare-run-pnl` skill prompt and an optional `--window` override
  (`auto`, `full`, or `HH:MM:SS-HH:MM:SS`). While running, the UI polls
  `GET /api/runs/{project}/{run_id}/claude-compare` and surfaces a one-click
  **Open Claude Artifact** pill link (plus copy button and collapsible execution
  log) as soon as the shareable Claude artifact or GitHub Gist URL is produced.
- Overview KPI strip & Interactive Trade Tape: added a 5-card KPI summary row
  at the top of the Overview tab (**Total PnL** with peak equity, **Realized /
  Unrealized** split with open-slot count, **Win Rate** with round-trip W-L
  breakdown, **Max Drawdown** from peak equity, and **Total Fills** across
  active slots), plus an interactive **Recent Trade Tape** panel with side
  filters (`ALL`/`BUY`/`SELL`), symbol/slot search, and on-demand pagination
  via `GET /api/runs/{project}/{run_id}/trades`.

- Performance tab: on runs with at most 1,000 fills in the day (low-fill
  strategies such as spread_mm_v2 and spread_zscore_v2_midprice_v2), each
  slot row expands to list that slot's fills for the day: time, symbol, side,
  qty, price and fee. A live run's open list refreshes as the slot fills.
  `GET /api/runs/{project}/{run_id}/trades` now takes a `slot` filter, and
  the overview reports `slot_fills`.

- Sealed rustle trade logs (`#SIGNAL-DECK-ENC-V1`, ADR-0001) are now decrypted
  when `SIGNAL_DECK_LOG_IDENTITY` points at the operator's age identity. Such
  runs show every chart and poll live like plaintext runs. Without the identity,
  or with the wrong one, they stay "encrypted-locked" as before. Adds the
  `cryptography` dependency and needs the `age` CLI.

- `GET /api/runs` now takes `project`, `status`, `q` (run id substring) and
  `limit`/`offset` pagination query params, returning the total match count
  via an `X-Total-Count` header. The Runs panel gained a search box, status
  filter, and "Load more" button on top of it.

- Repo scaffold: FastAPI (uvicorn) backend serving a Vite/React frontend as
  one process, with a `hmac`/`secrets`-based shared-secret login issuing a
  signed httpOnly session cookie. Binds only to a configured Tailscale
  address (never `0.0.0.0`); no TLS termination in-app. Systemd unit at
  `deploy/signal-deck.service`. (#1)
- Shared adapter base (`sources/base.py`) defining the internal data model
  (`Trade`, `EquityPoint`, `RunStatus`, `HealthSample`, per-slot
  `WinRate`/`PnL`/`Fills`, per-symbol matched-price series with trade
  markers, per-channel latency percentile series) and incremental
  byte-offset log tailing with a pluggable line-decoder seam that
  auto-detects a magic header for future per-line AEAD decryption
  (unimplemented). `sources/rustle.py` adapts rustle's JSONL trade/latency
  logs onto this model. (#2)
- `sources/ticktrader.py` adapts TickTrader-para's logs onto the shared
  model: `TickTraderTradeLogAdapter` reads a per-slot `trade_log.csv`
  (columns looked up by header name, tolerant of column set/order changes
  across strategy versions) for trades, matched prices, and PnL; hand
  `TickTraderLatencyAdapter` a `data_latency.jsonl`/`api_latency.jsonl` and
  a channel name and it emits a running mean/p99/p999 per new sample. (#3)
- Unified run list: `GET /api/runs` discovers runs for both projects by
  scanning a configured root directory per project (`SIGNAL_DECK_RUSTLE_RUNS_DIR`
  / `SIGNAL_DECK_TICKTRADER_RUNS_DIR`), one subdirectory per run holding a
  `run.json` manifest plus that project's log files, and totals each run's
  latest per-slot PnL via the shared adapters. The run list UI polls this
  endpoint every 5s and shows, per run: project, a live/dead heartbeat
  pulse, a status badge (live/stopped/crashed/backtest), elapsed duration
  (or a real start/end date-range for backtests), and PnL — all without a
  full page reload. (#4)
- Run detail Overview tab: clicking a run in the list opens its detail view
  with a live-updating equity curve and recent trade tape. Backend:
  `GET /api/runs/{project}/{run_id}/overview` returns a snapshot (from an
  in-memory cache for completed runs, computed once since their log never
  grows again); `GET /api/runs/{project}/{run_id}/stream` is an SSE feed of
  equity/trade deltas for live runs only, backed by an asyncio poll loop
  (~1s) that tails each currently-live run and fans deltas out to subscribers,
  closing the stream when a run ends. A run whose log is detected as
  encrypted (magic-header sniff — no key-resolution mechanism exists yet) is
  neither polled nor parsed; the Overview shows a "🔒 encrypted — no key
  configured" placeholder while the run's real status (e.g. LIVE) still
  displays normally. (#5)
- Run detail Performance, Market, and Latency tabs, extending #5's ingestion
  pipeline: `GET /api/runs/{project}/{run_id}/overview` and the SSE stream now
  also carry per-slot PnL/win-rate/fill-count (Performance, plus an overall
  total), per-symbol matched price movement with buy/sell trade markers
  (Market), per-component health status, and per-channel ws/api latency
  mean/p99/p999 with an uncapped trend history spanning the run's lifetime
  (Latency). TickTrader-para's latency channels are tailed from their own
  `{channel}_latency.jsonl` files, so the Latency tab (and health) keeps
  working even when a run's trade log is encrypted-locked; rustle interleaves
  everything in one `events.jsonl`, so an encrypted rustle run has no
  separable latency/health to show. Performance and Market show the same
  "🔒 encrypted" placeholder as Overview when locked; the frontend now reads
  a `live_tracked` field from the Overview response to decide whether to open
  the SSE stream, rather than re-deriving that from project name. The Latency
  tab is hidden entirely for backtest runs. (#6)
- Comparison view: a "Compare runs" toggle on the run list lets an operator
  select 2-4 runs, in any mix of project and status, and view them side by
  side — reusing the existing per-run `overview` endpoint rather than adding
  a new one. Shows a table of PnL/fills/win-rate per run (with a PnL delta
  column when exactly 2 runs are selected), an overlaid cumulative-PnL chart
  normalized by run-progress fraction (index/length, not wall-clock time or
  point count, so runs of different lengths still line up start-to-finish),
  and grouped per-slot PnL/fill bar charts. Per-slot bars align slots
  positionally (1st vs. 1st, 2nd vs. 2nd, ...) across runs rather than by
  slot name, since two runs can use unrelated slot identifiers even when
  their counts match; when slot counts differ, a plain fallback message
  replaces the charts instead of a misleading alignment. (#7)
- Config discovery, the backend/UI groundwork for the New Run flow (#9): a
  local JSON settings store (`SIGNAL_DECK_CONFIG_ROOTS_FILE`) holds a list of
  root directories to scan per project, with `GET`/`POST /api/config-roots/{project}`
  to read and add roots and `GET /api/config-scan/{project}` doing a
  recursive `**/*.toml` scan of them on demand. A "Config roots" panel in the
  UI lets an operator add a new root directory per project and preview a
  scan — no upload, catalog, or validation wizard. (#8)
- New Run flow: a two-stage "New run" panel — Stage 1 picks Project → Run
  type → Config (from #8's scan list), Stage 2 (revealed once a config is
  picked) requires an explicit arm toggle before Start is enabled for LIVE,
  or shows a plain, always-enabled "Start backtest" button with a "reads
  historical data only" note for BACKTEST. Backend: `POST /api/runs`
  (`process_control.py`'s `ProcessRegistry.start_run`) rejects any `config`
  path that isn't under one of the project's own registered scan roots
  (#8), then `subprocess.Popen`s the project's configured binary
  (`SIGNAL_DECK_RUSTLE_BINARY` / `SIGNAL_DECK_TICKTRADER_BINARY`) with
  `--config <path>`, redirects stdout/stderr to a per-run log file, writes
  the run's `run.json` manifest immediately (so it shows up in the existing
  run list within one poll, no page reload), and tracks PID/start time in a
  registry persisted to `SIGNAL_DECK_PROCESS_REGISTRY_FILE` that survives a
  dashboard restart. `GET /api/runs` now also reconciles tracked runs'
  liveness (PID polling) on the same 5s cadence the frontend already polls
  it at, updating a finished run's manifest to `stopped` or `crashed`. (#9)
- Stop control: a "Stop run" button on a live run's detail view, with an
  inline "Stop this run? [Confirm stop] [Cancel]" step before it fires.
  Backend: `POST /api/runs/{project}/{run_id}/stop` sends **SIGTERM** (not
  SIGINT — see ADR-0002) to the tracked PID, deduplicated so a repeated stop
  request against the same run sends at most one SIGTERM regardless of
  timing, while a durable "operator stopped run `<name>` at `<time>`" record
  (`SIGNAL_DECK_STOP_LOG_FILE`) is still appended on every request for
  accountability. No halt/cancel/flatten commands, and none of the old
  Control channel's ceremony (`CommandBinding`, proposer/approver, audited
  journal), are exposed or rebuilt. (#10)
- Independent run tracking: `runs.py` discovers runs the dashboard didn't
  launch itself, alongside the existing manifest-based discovery — any
  directory under a project's runs root holding a trade log
  (`trade_log.jsonl`/`.csv`) with no `run.json` sibling, found via a
  depth-agnostic scan (rustle nests two levels deep, ticktrader one). A
  manifest-less run's `run_id` is its directory path relative to the runs
  root with `/` replaced by `__`, stable across dashboard restarts. Liveness
  comes from a `runner.pid` file both engines now write next to their trade
  log (rustle's own `tt-live-runner` change, see its `CHANGELOG.md`;
  ticktrader already had this): present and alive → `live`; otherwise →
  a new `unknown` status, distinct from `crashed`/`stopped` since a run this
  process never launched has no exit code or stop record to tell them apart.
  The Stop button is hidden for `unknown` runs (no ownership to act on), and
  its run-list badge reads as a neutral dot rather than a live pulse or a
  crash indicator. Manifest-less discovery only surfaces a run from today or
  still alive (a cheap mtime/pid check, before any log parsing) — a project's
  runs root can hold months of completed sessions with multi-hundred-MB trade
  logs each, and re-parsing all of them for PnL on every `/api/runs` poll
  (~5s cadence) is a real production-scale problem this project hit directly
  while testing against actual TickTrader-para/rustle log directories.
  Ticktrader's own multi-strategy launch convention (mirrored from its
  dashboard's `reader.py`) writes one "main" session dir per launch — its
  own `trade_log.csv` is header-only — plus one `{main}-{strategy}` sibling
  dir per strategy slot holding the real trades; those siblings are grouped
  under the main dir (summing pnl across the family) so a multi-strategy
  launch shows as one run-list entry instead of one per strategy. The same
  grouping now also applies to that run's detail view (Overview/Performance/
  Market/`/trades`): `live.py` tails every child's `trade_log.csv` instead of
  the main dir's own (empty) one and merges their trades/pnl/fills/prices,
  since slot ids are already strategy-namespaced in that data
  (`comeback_v9_5_0` vs `spread_v2_6_0`) so merging per-slot state is safe.
- Interactive charts: replaced the hand-rolled inline-SVG `LineChart`/
  `BarChart` (`charts.tsx`) and `RunOverview`'s equity curve with
  `uPlot`-backed equivalents (same props shape, so callers needed no changes
  beyond the equity curve itself) — labeled axes, a grid, a hover
  tooltip/crosshair, and drag-to-zoom-on-x (double-click to reset) that a
  hand-rolled SVG chart didn't have. The equity curve gains a filled-area
  treatment shaded to zero. New: a "Fills over time" step chart on the
  Performance tab, per slot — the backend now retains a capped running-total
  time series per slot (`fill_history`) alongside the existing latest-total
  snapshot the table already showed, since that snapshot alone had nothing
  to plot a trend from.
- Trade tape: dropped the hard 50-trade retention cap (`live.py`'s
  `TRADE_TAPE_LIMIT` previously discarded everything older, both for the
  in-memory live state and the on-demand completed-run read) — a run's full
  trade history is now held in memory for its lifetime.
  `GET /api/runs/{project}/{run_id}/trades?before=<ts>&limit=100` pages
  through it; `/overview` still only ever returns the latest 50 for first
  paint, so the initial load path is unchanged. The frontend trade tape is
  now a scrollable list that fetches older pages on demand as the operator
  scrolls, instead of rendering a fixed 50-row table.
- Two owed ADRs and this repo's own `CONTEXT.md`: `docs/adr/0001-...` covers
  the encrypted-log tiering/framing/detection design (per-line AEAD framing
  over whole-file or field-level, a self-describing header over
  config-driven detection); `docs/adr/0002-...` covers SIGTERM-over-SIGINT
  for stop, grounded in `tt-live-runner`'s `ShutdownCoordinator` escalation
  behavior. `CONTEXT.md` re-anchors "Operator console," "Run halt," "Control
  channel," and "Operator intervention" from rustle's own `CONTEXT.md`, now
  that tt-console is superseded. (#11)
- `RustleHealthLogAdapter` (`sources/rustle.py`) tails a live/shadow rustle
  run's `health_log.jsonl` — a ~5s-cadence snapshot of the same in-process
  Prometheus histograms `/metrics` would scrape (`md_latency`, `api_request`)
  — and wires it into the Latency tab, closing the gap noted above. Each
  snapshot's bucket counts are cumulative since process start, so a lone
  line says nothing about recent latency: the adapter keeps the previous
  snapshot per channel (grouped by feed for `md_latency`, by endpoint for
  `api_request`) and diffs consecutive ones, interpolating p99/p999 from the
  delta bucket counts (Prometheus's own `histogram_quantile` approach). A
  negative delta (the run's own process restarted, resetting the counters)
  is treated as a new baseline rather than reported as latency. Left alone:
  rustle's live health checks (component up/down), which nothing in
  `health_log.jsonl` maps onto yet.
- The rail can now be collapsed (a small tab on its right edge) to reclaim
  width for the run detail view, and expanded again via a floating button at
  the workspace's top-left corner.
- New Run modal: picking a config now loads its raw TOML text into an
  editable box, so parameters that only live inside the config file (e.g.
  rustle's `from_date`) can be tweaked without leaving the dashboard. Edits
  default to a one-off launch (written into the run's own directory as
  `used_config.toml`, source file untouched); a toggle lets the operator
  also overwrite the saved config file for next time. Backend: new
  `GET /api/config/{project}?path=...` (reuses the existing registered-root
  check), and `POST /api/runs` accepts optional `config_content` /
  `save_to_source`, rejecting invalid TOML before launching anything.
- Run list tickets now show a colored project chip (RUSTLE/TICKTRADER) and a
  colored status chip (LIVE/STOPPED/CRASHED/BACKTEST) instead of plain text,
  so run kind and mode read at a glance instead of needing the text read.
- Run detail Performance tab: the closed-trade table now shows realized PnL
  only; a slot currently in an open position no longer folds its floating
  PnL into that total. Open positions get their own small table below,
  listing each open slot's unrealized PnL and a subtotal.

### Changed

- Performance table's win rate now also shows the raw win-loss count (e.g.
  `83.3% (5-1)`), and a slot with an open (not-yet-flat) position is marked
  with a `*` next to its PnL: win/loss is only scored on a completed
  flat-to-flat round trip, so a slot can legitimately show a strong win rate
  next to negative PnL when its still-open position is currently a loser
  that hasn't closed (and been scored) yet — this was previously
  unexplained and looked like a bug.
- Market tab's price series is now read straight from each project's own
  independent market-data collector (`data/{symbol}/tick_data/{day}.txt`,
  written by `tt-collect`/`collect_mqtt_data_v4.py` outside this dashboard)
  instead of re-derived from the strategy's own trade-log fills. Fixes a
  multi-slot rustle run showing one fake per-slot "market" chart instead of
  one real chart per instrument, whenever no `config_path` slot→symbol
  mapping was available; also means the Market tab now works even when the
  trade log itself is encrypted-locked.
- Market tab no longer marks individual trade fills as dots on the price
  line — just the matched price series, which is what the tab is actually
  for; per-trade detail already lives in the trade log.
- Fills-over-time moved from the Performance tab to Overview, and now plots
  one aggregated total-fills series instead of a line per slot — the
  per-slot breakdown is still available as counts in the Performance table.
- Replaced `uPlot` with `lightweight-charts` for the equity curve, latency,
  market, per-slot fills, and run-comparison charts: real crosshair tooltips,
  native scroll/pinch zoom and drag-to-pan, and a proper legend, in place of
  the bare unstyled lines. `BarChart` (per-slot comparison) now draws grouped
  bars on a fake ordinal time axis, since the library has no native
  categorical axis — group labels are positioned by reading the chart's own
  time-to-pixel mapping rather than guessed via CSS, so they stay aligned
  under their cluster at any width.
- New Run flow: replaced each project's single configured binary
  (`SIGNAL_DECK_RUSTLE_BINARY` / `SIGNAL_DECK_TICKTRADER_BINARY`, always
  invoked as `<binary> --config <path>`) with a launch command per
  `(project, run_type)` plus a `cwd` per project —
  `SIGNAL_DECK_{RUSTLE,TICKTRADER}_{BACKTEST,LIVE}_CMD` and
  `SIGNAL_DECK_{RUSTLE,TICKTRADER}_CWD`. A project's live and backtest runs
  can be genuinely different binaries with different argv shapes (rustle:
  `cargo run -p tt-replay --bin tt-replay --release -- --config <path>` for
  backtest vs. `cargo run -p tt-live-runner --bin tt-live-runner --release --
  --config <path>` for live — both rustle binaries require an explicit
  `--config` flag, neither accepts a bare positional path), and cargo/
  `python -m` invocations need to run from inside the target repo, not this
  process's own working directory. The config path is always appended as
  the final argv token after `shlex.split`ing the configured command, never
  string-substituted, so a path with spaces can't reshape the command.
- New Run flow (rustle only): launches now also pass `--out
  <run_dir>/trade_log.jsonl`, forcing rustle's own trade log into this run's
  directory instead of its native `<mode>_<config-stem>/<date>/` path, which
  the dashboard has no way to resolve on its own — the date is picked
  internally by rustle from the config, not passed in. A config with a
  multi-date range can't be launched from the dashboard this way (`--out`
  only accepts a single resolved date); use a single-date config for
  dashboard-launched runs.
- `sources/rustle.py`'s `RustleAdapter` now parses rustle's real
  `trade_log.jsonl` schema (`slot_id, timestamp, type, best_bid, best_ask,
  spread, trade_price, trade_side, matched_volume, position, action, pnl` —
  `crates/tt-engine/src/trade_log_schema.rs`) instead of a schema that never
  matched any rustle output. `type` is always `"CONTROL"` in production and
  carries no signal; only `action == "FILLED"` rows are fills, and `pnl` is
  each slot's running realized-pnl snapshot, not a per-fill delta (both
  verified against a real run's output and tt-replay's own printed
  per-lane summary). Since the schema has no `symbol` column, a fill's
  instrument is resolved from the run's own config TOML
  (`[[multi_symbol.slots]] slot_label -> config.symbol`), read once at
  adapter construction from a new `config_path` field the process registry
  now writes into `run.json`; the bare `HH:MM:SS.mmm` timestamps are
  likewise anchored to the config's `from_date`. Win rate is derived
  per-slot (see Fixed, below, for the round-trip-vs-per-fill scoring
  detail).
- `/api/runs` (the run list) now polls every 60s instead of 5s - which runs
  exist barely changes minute to minute, and a run's own live PnL/equity
  already updates far faster via its Overview SSE stream once selected. A
  "⟳ Rescan" button in the rail triggers an immediate on-demand refresh.
- Removed the Overview tab's trade tape (raw fill-by-fill table) - unused.

### Fixed

- PnL compare's on-demand replay (`backend/src/signal_deck/pnl_report.py`)
  now uses the live config's own `data_dir`, resolved against rustle's cwd.
  Before, it always pointed at TickTrader-para's `data/`. On hosts where the
  live run reads gateway data (e.g. `data_dir = "data"` under rustle), it
  failed with "No matching data files found".

- Shadow run PnL isolation and EOD `_fwd` replay lookup
  (`backend/src/signal_deck/runs.py`, `backend/src/signal_deck/pnl_report.py`,
  `frontend/src/Topstrip.tsx`, `frontend/src/RunList.tsx`,
  `frontend/src/RunOverview.tsx`, `frontend/src/App.tsx`,
  `frontend/src/index.css`):
  - Manifest-less rustle `shadow_*` runs now receive `run_type = "shadow"` (instead
    of `"live"`) and `*_fwd` EOD forward-replay directories receive
    `run_type = "backtest"`, while active shadow processes with `runner.pid` keep
    `status = "live"` for SSE/live tailing and render `SHADOW` chips/badges in
    the run list and overview header.
  - `Topstrip` now filters both the live pulse indicator and top-level account
    PnL to real `run_type === 'live'` (non-backtest) runs, preventing paper-shadow
    PnL from mixing into live account PnL on the same day.
  - `PnLReportManager` now checks `logs/<stem>_fwd/<date>/trade_log.jsonl` (where
    `bar_forward_report.py` stores EOD checkpointed forward replays) before
    `bt_<stem>`, `<stem>`, and `backtest_<stem>`, avoiding fallback to a
    checkpoint-free throwaway `tt-replay` when comparing bar-portfolio shadow
    runs, and preserves `shadow_*` / `*_fwd` segment labels in report summaries.

- Cross-day carried open slots missing from Performance → Open Positions
  (`backend/src/signal_deck/sources/ticktrader.py`,
  `backend/src/signal_deck/sources/rustle.py`): `TickTraderOrdersAdapter` now
  emits initial `WinRate(..., open=True)` entries on its first `tail()` for
  carried non-flat slots restored from checkpoint logs (before any fills in the
  current session), and `RustleAdapter` emits `WinRate(..., open=True)` on
  `OPEN_MARK` rows.

- Mobile responsive layout (`frontend/src/App.tsx`, `frontend/src/index.css`,
  `frontend/src/Artifacts.tsx`):
  - Replaced the inline `width: ${railWidth}px` on `<aside className="rail">`
    with a `--rail-width` CSS custom property so the `@media (max-width: 720px)`
    full-width rule (`width: 100%`) is no longer overridden on mobile screens.
  - Removed the `max-height: 300px` cap on `.rail` at mobile widths (which
    squashed the runs/artifacts list to 0 px height beneath the filter chrome)
    and hid the desktop `.rail-resizer` handle.
  - Moved `.rail-collapse` inline inside `.rail-head` on mobile (instead of
    floating at `right: -13px`), auto-collapsed the rail upon selecting a run,
    artifact, PnL report, or comparison on mobile viewports, and rendered
    `.rail-expand` inline with a `Runs`/`Artifacts` label so it never overlaps
    the stage header.
  - Compacted `.topstrip` into a single 2-column row on mobile, made `.tabbar`
    horizontally scrollable, tightened `.kpi-strip` to 2 columns on narrow
    screens, and lowered `ArtifactChart`'s minimum canvas width from `320px` to
    `240px` so charts fit inside mobile panels without clipping.

- Market tab and dense time-series charts (`frontend/src/charts.tsx`) now fit the
  entire trading day in view instead of clamping at a ~30-minute window:
  `lightweight-charts` defaults `timeScale.minBarSpacing` to `0.5` px, which
  capped a ~1,000 px viewport to ~2,000 points (~33 minutes of 1-second market
  ticks) even after `fitContent()`. Lowered `minBarSpacing` to `0.001` and
  enabled `fixLeftEdge`, `fixRightEdge`, and `lockVisibleTimeRangeOnResize` so
  full-day 1-second series (~12,000+ points) fit edge-to-edge by default like
  the PnL chart while preserving zoom-in and pan within the session bounds.

- Market tab now renders full-day price charts across all `rustle` and
  `TickTrader-para` runs (`backend/src/signal_deck/runs.py`,
  `backend/src/signal_deck/live.py`, `backend/src/signal_deck/sources/market_data.py`,
  `frontend/src/RunOverview.tsx`):
  - Replaced the 500-raw-tick cap (`PRICE_HISTORY_LIMIT = 500`, which only held
    ~20–60 seconds of an active futures session) with full-day 1-second time
    bucketing (`PRICE_BUCKET_SECONDS = 1`) on both the backend and frontend SSE
    stream.
  - Resolved index-futures aliases (`VN30F1M`, `VN30F2M`, `VN30F1Q`, `VN30F2Q`,
    `VN100F1M`, `VN100F2M`, `VN100F1Q`, `VN100F2Q`) to their session contract
    codes (`41I1*`, `41I2*`, including third-Thursday delivery roll and Vietnam
    holiday step-back) so runs configured with aliases find the independent
    collector's contract-code tick files.
  - Fixed `rustle` manifest-less config discovery to search `configs/prod/` as
    well as `configs/` across `live_`, `bt_`, `backtest_`, and unprefixed run
    folders; extracted symbols across `[multi_symbol].symbols`, `slots[].members`,
    `main_leg`, and `far_leg` in addition to `slot.config.symbol`; anchored the
    run date to the run folder's `YYYYMMDD` name before falling back to the
    config's `from_date`; honored `data_dir` in TOML configs; and allowed the
    Market tab to render even when a run's trade log is encrypted-locked.

- A live multi-symbol run (spread_mm_v2, spread_zscore_v2_midprice_v2) now
  books PnL on positions carried over from an earlier session. Each restart
  opens a fresh session dir, so a trip opened yesterday and closed today used to
  look like a new position that never went flat, and its PnL never showed up.
  Each slot's carried legs, cost basis and resting orders now come from the
  strategy's own checkpoint-restore lines in `live.log`. Carried legs' entry
  fees were paid in the earlier session, so they aren't charged again.

- Realized PnL for multi-symbol ticktrader runs (spread_mm, spread_zscore) was
  wrong, sometimes with the wrong sign. Their `trade_log.csv` keys rows by
  symbol, so its `pnl` was one average-cost position per symbol shared by
  every slot trading it; open pairs on a shared leg leaked into "realized".
  These runs now read `orders.txt` instead: each fill is tied to its slot via
  the placing intent, and PnL is realized per slot only when it is flat
  again (fees per contract from the run's `config.toml`). On 2026-11-12,
  spread_mm_v2 showed +2.10 and now shows -4.45; a spread_zscore run showed
  -9.88 and now shows +5.34. The same runs now also get per-slot win rates,
  trades and fills labeled with the real slot, and live fill times in local
  time (they were 7h early). Applies to past runs too. Not yet for
  `backtest-multi-*` dirs, which carry no `config.toml`.
- A non-live run's overview is re-read when its trade log changes instead of
  being cached forever on first view. A tt-replay launched outside the
  dashboard has no `runner.pid`, so it reads as `unknown` while it's still
  writing, and its charts froze wherever the replay was the first time the run
  was opened.
- Latency tab marks a rustle p99/p999 as `≥` when it falls past the
  histogram's last finite bucket. It used to show that bucket's bound (1000ms
  for `md_latency`) as if it were the real percentile, even when the mean
  was far above it.
- `GET /api/runs` no longer 500s when a run's log is encrypted — PnL
  computation now skips parsing (encrypted logs were previously handed
  straight to an adapter's `parse_line`, which expects plaintext). (#5)
- Win rate is now scored once per flat-to-flat round trip per slot instead
  of once per fill — a multi-fill trade (e.g. an opening fill followed by a
  closing fill) was previously counted as two separate win/loss events
  instead of one.
- The Market tab showed "No market data yet." for every manifest-less
  ticktrader run (i.e. anything not launched from the dashboard's New Run
  flow) — the synthesized manifest for those runs never carried a
  `config_path`, so the traded `symbol` could never be resolved to look up
  its `data/{symbol}/tick_data/` file, even though the run's own `config.toml`
  sits right in its run dir. Now wired up: a manifest-less ticktrader run dir
  with a `config.toml` next to its `trade_log.csv` gets that as its
  `config_path`. (The independent collector's `data/` root itself was never
  hardcoded — it's `SIGNAL_DECK_TICKTRADER_CWD`/`SIGNAL_DECK_RUSTLE_CWD` plus
  `data/{symbol}/tick_data/`, already correctly set in `.env`.)
- The Market tab still showed "No market data yet." for two cases the above
  fix missed: (1) manifest-less rustle runs (rustle drops no config into its
  own run dir the way ticktrader does) — a production launch's run dir is
  now matched back to its `configs/{name}.toml` by the `{run_type}_` prefix
  the launcher names it with; (2) manifest-less multi-symbol ticktrader runs,
  whose `config.toml` carries its symbols under `[multi_symbol].symbols`
  rather than the flat `symbol = "..."` a single-symbol run writes.
- rustle's win rate/trade count was still wrong even after the above: it
  used the trade log's `position` column as the slot's own flat marker, but
  that column is `lane.state.position().qty` — the *commingled* position of
  every slot sharing that symbol's lane — so it almost never actually read 0
  at a single slot's own round trip, undercounting trades massively (e.g. a
  slot with 76 fills showed only 1 scored round trip). rustle strategies
  always trade order size 1 and return to flat after exactly one closing
  fill, so a round trip is now counted every 2 fills per slot instead.
- `TickTraderLatencyAdapter` (`sources/ticktrader.py`) no longer resorts and
  re-averages its entire sample history on every incoming line — it now
  inserts into an already-sorted list (`bisect.insort`) and keeps a running
  sum instead. Discovered live: a real multi-strategy session's ~32k-sample
  `api_latency.jsonl` took the old approach past a minute to fully tail
  (blocking the live-poll loop's single-threaded event loop the whole time);
  the incremental version reads the same file in ~0.2s with identical output.
- `TickTraderTradeLogAdapter` never emitted `EquityPoint`s — every ticktrader
  run's Overview tab equity curve has always read "Not enough data yet.",
  since only rustle's adapter populated one. Now emits one on every
  pnl-bearing row: the sum of every slot's latest realized+unrealized, so a
  multi-slot run's curve is the account's total mark-to-market value, not
  just one slot's own delta.
- `TickTraderTradeLogAdapter`'s timestamps were bare seconds-since-midnight
  with no real date anchor (unlike rustle's adapter), so every chart's x-axis
  showed meaningless raw numbers (e.g. `41330`) instead of a time - and with
  time-axis formatting disabled entirely in `charts.tsx`, rustle's real epoch
  timestamps read just as poorly. ticktrader timestamps now anchor to a real
  date (`YYYYMMDD` parsed from the run dir's own name - TickTrader-para's
  convention embeds it directly - falling back to the manifest's
  `started_at`, then today), and uPlot's native time-axis formatting is on
  by default for `LineChart`/`StepChart` (`RunComparison`'s one
  normalized-progress-fraction chart opts out via `timeAxis={false}`).
- The equity curve was capped to its last 500 points, discarded oldest-first
  as new ones streamed in - for a fast-ticking run (ticktrader emits one
  point per pnl-bearing row, hundreds of thousands over a trading day) that
  meant the graph only ever showed the last ~70 seconds of activity, no
  matter when you opened the dashboard. Replaced the count cap with
  one-second time buckets (keep the latest point per bucket): bounded size
  (a trading day is tens of thousands of buckets, not hundreds of thousands
  of raw rows) that still spans the run's entire lifetime.
- The frontend re-introduced the same fixed-count equity cap on the client
  side (`RunOverview.tsx` sliced to the last 500 points on every SSE delta),
  undoing the backend's time-bucketed retention the moment a live run's
  first update arrived - only a run viewed *after* it ended (never receiving
  a delta) actually showed its full history. The frontend now buckets by the
  same one-second window as `live.py`. Also: `EventSource` auto-retries
  forever by default and can't tell a 404 (the run ended in the race between
  the initial `/overview` fetch and the `/stream` connection opening, two
  separate requests) from a transient blip - it now closes outright on any
  stream error instead of silently retrying.
- Switching the selected run left the Overview tab (equity curve,
  performance/market/latency panels) showing the previously-selected run's
  data: `<RunOverview>` was never keyed by run identity, so React patched the
  existing instance in place on a switch instead of remounting it - stale
  component state stuck around, and each uPlot chart kept its prior instance
  (and zoom range) rather than rebuilding against the new run's data. Now
  keyed by `project-run_id`, so a run switch always mounts a fresh instance.
- The run list's PnL column re-parsed each run's entire trade log from
  scratch on every poll (`discover_all_runs` via `/api/runs`), duplicating
  work the live-ingestion loop already does incrementally every second for
  live runs. A live run's PnL now comes straight from `LiveIngestionManager`'s
  already-tailed state instead of a from-scratch reparse.
- A manually-launched (manifest-less) run kept showing as "live" in the run
  list forever once its `runner.pid` PID number got reused by an unrelated
  process — `is_pid_alive` is just `os.kill(pid, 0)`, which can't tell a
  reused PID from the original one. Manifest-less runs older than 24h are no
  longer considered "worth tracking" regardless of PID liveness.
- The new rail-collapse button was easy to lose in the already-tight
  3-button `.rail-actions` row; moved it out to float on the rail's own
  border instead (mirroring the expand button's floating pattern), so it no
  longer competes with those buttons for space.
- Every `charts.tsx` time-axis chart (fills-over-time, market, latency, …)
  read wrong on two counts: lightweight-charts formats its own tick labels
  using UTC getters regardless of the browser's timezone, so the axis read
  hours off from the (correctly local-time) tooltip; and passing a raw
  fractional epoch (sub-second precision straight from Python) as `time`
  could round two adjacent points onto the same second, which the library
  rejects outright — throwing partway through a multi-series `setData` and
  silently killing every series after the one that collided, along with the
  `fitContent()` call that would otherwise have framed the whole run in one
  view. Timestamps are now shifted by the local UTC offset before being
  handed to the library (so its own UTC-based rendering lands on the correct
  local time) and rounded to whole seconds with same-second duplicates
  collapsed to the latest value.
- The run rail's PnL for the currently-open run sat on its own 60s
  `/api/runs` poll even though that run's Overview tab already had a live
  SSE stream open — so the rail could lag the Overview equity chart by up
  to a minute for a fast-moving live run. `RunOverview` now pushes its
  running total (`sum(realized + unrealized)` across slots, mirroring
  `live_manager.live_pnl_totals`) up on every SSE delta; the rail displays
  that in place of the polled value for that one run only, falling back to
  the poll once the run stops being live or its tab is closed. Run
  discovery itself is unaffected and still polls every 60s.
- `TickTraderTradeLogAdapter` counted every `type=="TRADE"` row as one of
  our own fills, but pinetree's stream emits that type for its own public
  market-trade prints too (trade side always `"UNKNOWN"`, PnL unchanged) —
  a busy market inflated the fills/trades count and win-rate denominator
  with prints that were never our executions. Only `type=="FILL"` or a
  populated `action` of `BUY`/`SELL`/`FILLED` is now treated as our own
  fill; every row (execution or not) still feeds the Market tab's price
  series.
- A multi-strategy ticktrader run's equity curve could silently regress:
  `_MergingAdapter.tail()` concatenated each source file's own running
  `equity` total in per-file processing order rather than real time order,
  so whichever file happened to be tailed last that tick would overwrite
  the merged total with its own file-local sum, discarding the other
  files' contributions. Equity is now recomputed from the merged,
  time-ordered pnl stream — a running per-slot realized+unrealized total
  summed across every source file on each new point.
- Zooming or panning a live line/step chart no longer snaps back to the
  full view on the next data poll; the chart fits its content only once
  per build.
