"""Live ingestion for the run-detail Overview tab.

An asyncio poll loop (~1s) tails each currently *live* run's log and fans new
equity/trade deltas out to subscribed SSE clients. Completed runs (stopped,
backtest, crashed) are never polled in the background - their Overview is
computed on demand, once, and cached, since their log never grows again.

A run whose log is detected as encrypted (magic-header sniff, no decode
attempted) is neither polled nor parsed on demand: no key-resolution
mechanism exists yet (see `sources/base.py`), so encrypted always means
"locked" here.
"""

from __future__ import annotations

import asyncio
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from .api_calls import api_call_series
from .runs import (
    _TICKTRADER_DATE_RE,
    _status,
    find_run,
    iter_runs,
    make_ticktrader_orders_adapter,
    ticktrader_log_paths,
    ticktrader_orders_path,
    ticktrader_run_date,
)
from .sources.base import (
    EquityPoint,
    Fills,
    HealthSample,
    LatencySample,
    LogSourceAdapter,
    ParsedLog,
    PnL,
    PricePoint,
    Trade,
    WinRate,
    is_locked,
)
from .sources.market_data import (
    MarketTickAdapter,
    read_bucketed_market_prices,
    resolve_futures_alias,
)
from .sources.rustle import RustleAdapter, RustleHealthLogAdapter, _load_run_date, _load_slot_symbols
from .sources.ticktrader import TickTraderLatencyAdapter, TickTraderTradeLogAdapter

POLL_INTERVAL_SECONDS = 1.0
EQUITY_BUCKET_SECONDS = 1
PRICE_BUCKET_SECONDS = 1
TRADE_TAPE_LIMIT = 50
SLOT_FILLS_LIMIT = 1000  # runs at or under this many fills a day get per-slot fill lists
PRICE_HISTORY_LIMIT = 500
FILLS_HISTORY_LIMIT = 500

# ponytail: TickTrader-para's two known telemetry channels, hardcoded rather than
# discovered - add a third only if a real channel shows up.
TICKTRADER_LATENCY_CHANNELS = ("data", "api")

RunKey = tuple[str, str]  # (project, run_id)


def _log_paths(run_dir: Path, project: str) -> list[Path]:
    """Every trade-log file backing this run. Almost always one file; a
    ticktrader multi-strategy launch splits trades across `{main}-{strategy}`
    sibling files instead of the main dir's own (header-only) trade_log.csv -
    see `runs.ticktrader_log_paths`. A multi-symbol run reads its orders.txt
    instead, the only log that ties each fill to its slot."""
    if project == "rustle":
        return [run_dir / "trade_log.jsonl"]
    orders_path = ticktrader_orders_path(run_dir)
    if orders_path is not None:
        return [orders_path]
    return ticktrader_log_paths(run_dir)


def _log_signature(log_paths: list[Path]) -> tuple:
    """(size, mtime) of each log file - changes whenever a log is still being
    written, which a non-live status alone can't rule out (e.g. a tt-replay
    launched outside the dashboard has no `runner.pid`, so it reads as
    `unknown` while still writing)."""
    sig = []
    for path in log_paths:
        try:
            st = path.stat()
        except OSError:
            continue
        sig.append((str(path), st.st_size, st.st_mtime_ns))
    return tuple(sig)


class _MergingAdapter:
    """Tails several log files as one logical run's worth of trades - the
    ticktrader multi-strategy case above. Slot ids are strategy-namespaced in
    that data (e.g. `comeback_v9_5_0` vs `spread_v2_6_0`), so folding their
    per-slot pnl/win-rate/fills together is safe."""

    def __init__(self, adapters: list[LogSourceAdapter]) -> None:
        self._adapters = adapters
        # Running per-slot realized+unrealized total across *every* source file,
        # for `equity` below - each adapter's own `parsed.equity` is only a
        # running sum of that one file's own slots, so trusting it here would
        # let a later-processed file's stale total silently overwrite an
        # earlier one's real movement whenever both tick in the same second.
        self._slot_total: dict[str, float] = {}

    def tail(self) -> ParsedLog:
        merged = ParsedLog()
        for adapter in self._adapters:
            parsed = adapter.tail()
            merged.trades.extend(parsed.trades)
            merged.status.extend(parsed.status)
            merged.health.extend(parsed.health)
            merged.win_rates.extend(parsed.win_rates)
            merged.pnl.extend(parsed.pnl)
            merged.fills.extend(parsed.fills)
            for symbol, points in parsed.symbol_prices.items():
                merged.symbol_prices.setdefault(symbol, []).extend(points)
            for channel, samples in parsed.channel_latency.items():
                merged.channel_latency.setdefault(channel, []).extend(samples)
        # Recompute equity from the merged, time-ordered pnl stream (slot ids are
        # strategy-namespaced, so summing across files here is safe) instead of
        # each adapter's own per-file points, which land in per-file blocks, not
        # real time order.
        for entry in sorted(merged.pnl, key=lambda p: p.ts):
            self._slot_total[entry.slot] = entry.realized + entry.unrealized
            merged.equity.append(EquityPoint(ts=entry.ts, equity=sum(self._slot_total.values())))
        return merged


def _make_adapter(log_path: Path, project: str, manifest: dict) -> LogSourceAdapter:
    if project == "rustle":
        config_path = manifest.get("config_path")
        run_date = _resolve_run_day("rustle", log_path.parent, manifest)
        return RustleAdapter(
            log_path,
            config_path=Path(config_path) if config_path else None,
            run_date=run_date,
        )
    if log_path.name == "orders.txt":
        return make_ticktrader_orders_adapter(log_path, manifest)
    run_date = ticktrader_run_date(log_path.parent, manifest)
    return TickTraderTradeLogAdapter(log_path, symbol=manifest.get("symbol", ""), run_date=run_date)


def _make_adapters(log_paths: list[Path], project: str, manifest: dict) -> "LogSourceAdapter | _MergingAdapter":
    if len(log_paths) == 1:
        return _make_adapter(log_paths[0], project, manifest)
    return _MergingAdapter([_make_adapter(p, project, manifest) for p in log_paths])


def _ticktrader_latency_path(run_dir: Path, channel: str) -> Path:
    return run_dir / f"{channel}_latency.jsonl"


def _rustle_health_log_path(run_dir: Path) -> Path:
    return run_dir / "health_log.jsonl"


def _extract_toml_symbols(data: dict) -> set[str]:
    """Collect every instrument symbol or futures alias declared across any of
    rustle's or TickTrader-para's config shapes: top-level `symbol`,
    `[multi_symbol].symbols`, and per-slot `members` / `config.symbol` /
    `config.main_leg` / `config.far_leg`."""
    found: set[str] = set()
    top = data.get("symbol")
    if isinstance(top, str) and top:
        found.add(top)
    multi = data.get("multi_symbol")
    if isinstance(multi, dict):
        syms = multi.get("symbols")
        if isinstance(syms, list):
            for s in syms:
                if isinstance(s, str) and s:
                    found.add(s)
        slots = multi.get("slots")
        if isinstance(slots, list):
            for slot in slots:
                if not isinstance(slot, dict):
                    continue
                members = slot.get("members")
                if isinstance(members, list):
                    for m in members:
                        if isinstance(m, str) and m:
                            found.add(m)
                cfg = slot.get("config")
                if isinstance(cfg, dict):
                    for key in ("symbol", "main_leg", "far_leg"):
                        val = cfg.get(key)
                        if isinstance(val, str) and val:
                            found.add(val)
    top_slots = data.get("slots")
    if isinstance(top_slots, list):
        for slot in top_slots:
            if not isinstance(slot, dict):
                continue
            cfg = slot.get("config")
            if isinstance(cfg, dict):
                val = cfg.get("symbol")
                if isinstance(val, str) and val:
                    found.add(val)
    return found


def _run_symbols(project: str, manifest: dict) -> list[str]:
    """Every real instrument or alias this run trades, resolved from its config
    (across both single-symbol and multi-symbol shapes in rustle and
    TickTrader-para), falling back to `manifest["symbol"]`."""
    found: set[str] = set()
    config_path = manifest.get("config_path")
    if config_path:
        path = Path(config_path)
        if project == "rustle":
            found.update(_load_slot_symbols(path).values())
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        found.update(_extract_toml_symbols(data))
    manifest_sym = manifest.get("symbol")
    if isinstance(manifest_sym, str) and manifest_sym:
        found.add(manifest_sym)
    return sorted(found)


def _resolve_run_day(project: str, run_dir: Path, manifest: dict) -> str:
    # A run dir whose own name carries an 8-digit YYYYMMDD date token (both
    # `ticktrader-YYYYMMDD-HHMMSS` and rustle's `<mode>_<config>/YYYYMMDD/`)
    # always wins over a config's `from_date`, which is often a stale backtest
    # date left in a live production config.
    match = _TICKTRADER_DATE_RE.search(run_dir.name)
    if match:
        return match.group(1)
    if project == "ticktrader":
        return ticktrader_run_date(run_dir, manifest)
    config_path = manifest.get("config_path")
    run_date = _load_run_date(Path(config_path)) if config_path else None
    return run_date or datetime.now().strftime("%Y%m%d")


def _market_tick_path(cwd: Path, symbol: str, day: str) -> Path:
    return cwd / "data" / symbol / "tick_data" / f"{day}.txt"


def _data_roots(cwd: Path, manifest: dict) -> list[Path]:
    """Candidate `data/` roots for a run: `{cwd}/data` first, followed by any
    `data_dir` declared in the run's config TOML (e.g. a rustle config pointing
    at TickTrader-para's shared `data/` tree)."""
    roots = [cwd / "data"]
    config_path = manifest.get("config_path")
    if config_path:
        try:
            cfg_data_dir = tomllib.loads(Path(config_path).read_text()).get("data_dir")
        except (OSError, tomllib.TOMLDecodeError):
            cfg_data_dir = None
        if isinstance(cfg_data_dir, str) and cfg_data_dir:
            p = Path(cfg_data_dir)
            if not p.is_absolute():
                p = cwd / p
            if p not in roots:
                roots.append(p)
    return roots


def _resolve_symbol_tick_paths(
    cwd: Path, manifest: dict, symbols: list[str], day: str
) -> list[tuple[str, Path]]:
    """Resolve each symbol (or futures alias like `VN30F1M`) to `(resolved_symbol,
    tick_file_path)` on `day`, checking contract-code directories first so live
    and rustle runs using aliases find the collector's contract-code files."""
    roots = _data_roots(cwd, manifest)
    resolved_by_symbol: dict[str, Path] = {}
    for symbol in symbols:
        code = resolve_futures_alias(symbol, day)
        candidates = [code, symbol] if code and code != symbol else [symbol]
        for candidate in candidates:
            if candidate in resolved_by_symbol:
                break
            found_path = next(
                (root / candidate / "tick_data" / f"{day}.txt" for root in roots if (root / candidate / "tick_data" / f"{day}.txt").is_file()),
                None,
            )
            if found_path is not None:
                resolved_by_symbol[candidate] = found_path
                break
    return [(sym, resolved_by_symbol[sym]) for sym in sorted(resolved_by_symbol)]


_latency_snapshot_cache: dict[Path, tuple[tuple[int, int], dict[str, list[LatencySample]]]] = {}


def _rustle_latency_snapshot(run_dir: Path) -> dict[str, list[LatencySample]]:
    """One-shot read of a rustle live/shadow run's full `health_log.jsonl` history -
    live-only, so a backtest run (no such file) always comes back empty."""
    path = _rustle_health_log_path(run_dir)
    try:
        st = path.stat()
    except OSError:
        return {}
    sig = (st.st_size, st.st_mtime_ns)
    cached = _latency_snapshot_cache.get(path)
    if cached is not None and cached[0] == sig:
        return cached[1]
    result = RustleHealthLogAdapter(path).tail().channel_latency
    _latency_snapshot_cache[path] = (sig, result)
    return result


def _ticktrader_latency_snapshot(run_dir: Path) -> dict[str, list[LatencySample]]:
    """One-shot read of every present TickTrader-para latency channel file."""
    result: dict[str, list[LatencySample]] = {}
    for channel in TICKTRADER_LATENCY_CHANNELS:
        path = _ticktrader_latency_path(run_dir, channel)
        try:
            st = path.stat()
        except OSError:
            continue
        sig = (st.st_size, st.st_mtime_ns)
        cached = _latency_snapshot_cache.get(path)
        if cached is not None and cached[0] == sig:
            samples = cached[1].get(channel, [])
        else:
            parsed = TickTraderLatencyAdapter(path, channel=channel).tail().channel_latency
            _latency_snapshot_cache[path] = (sig, parsed)
            samples = parsed.get(channel, [])
        if samples:
            result[channel] = samples
    return result


_Slotted = TypeVar("_Slotted", PnL, WinRate)


def _merge_latest_by_slot(target: dict[str, _Slotted], entries: list[_Slotted]) -> None:
    """Fold in new PnL/WinRate samples, keeping only the latest (already-cumulative) one per slot."""
    for entry in entries:
        target[entry.slot] = entry


def _merge_latest_health(target: dict[str, HealthSample], entries: list[HealthSample]) -> None:
    """Fold in new HealthSample entries, keeping only the latest one per component."""
    for entry in entries:
        target[entry.component] = entry


def _group_by_slot(entries: list[Fills]) -> dict[str, list[Fills]]:
    grouped: dict[str, list[Fills]] = {}
    for entry in entries:
        grouped.setdefault(entry.slot, []).append(entry)
    return grouped


def _record_fills(
    totals: dict[str, Fills], history: dict[str, list[Fills]], entries: list[Fills]
) -> dict[str, list[Fills]]:
    """Fold new per-fill events into `totals` (summed count per slot, latest-only -
    what the Performance table shows) and into `history` (a capped running-total
    series per slot, for the fills-over-time chart). Returns the new history
    entries grouped by slot, for callers that also need this tick's delta."""
    produced: list[Fills] = []
    for entry in entries:
        prior = totals.get(entry.slot)
        total = (prior.count if prior else 0) + entry.count
        cumulative = Fills(ts=entry.ts, slot=entry.slot, count=total)
        totals[entry.slot] = cumulative
        produced.append(cumulative)
    delta = _group_by_slot(produced)
    _merge_capped(history, delta, FILLS_HISTORY_LIMIT)
    return delta


def _merge_capped(target: dict[str, list], new: dict[str, list], limit: int) -> None:
    for key, values in new.items():
        if not values:
            continue
        target[key] = (target.get(key, []) + values)[-limit:]


def _merge_extend(target: dict[str, list], new: dict[str, list]) -> None:
    # ponytail: latency samples arrive at network-call cadence, not tick cadence,
    # and TickTraderLatencyAdapter itself already keeps a session's full history
    # uncapped - matching that here keeps "trend over the run's lifetime" true.
    for key, values in new.items():
        if not values:
            continue
        target[key] = target.get(key, []) + values


def _bucket_equity(points: list[EquityPoint]) -> list[EquityPoint]:
    """Keep the latest point observed within each `EQUITY_BUCKET_SECONDS`-wide
    time bucket, spanning the run's full lifetime rather than a fixed-count
    window: a count-based cap only ever shows the most recent slice once a
    fast-ticking run (ticktrader emits one equity point per pnl-bearing row -
    hundreds of thousands over a trading day) outgrows it, no matter how large
    the count. This keeps the curve's total size bounded (a trading day is a
    few tens of thousands of one-second buckets, not hundreds of thousands of
    raw rows) while it still covers the whole run from open to now."""
    by_bucket: dict[int, EquityPoint] = {}
    for point in points:
        by_bucket[int(point.ts // EQUITY_BUCKET_SECONDS)] = point
    return [by_bucket[key] for key in sorted(by_bucket)]


def _bucket_prices(points: list[PricePoint]) -> list[PricePoint]:
    """Keep the latest `PricePoint` observed within each `PRICE_BUCKET_SECONDS`-wide
    (1s) bucket across the whole trading day (~12k points max per symbol instead
    of 130k+ raw ticks, matching lightweight-charts' 1s time resolution)."""
    by_bucket: dict[int, PricePoint] = {}
    for point in points:
        by_bucket[int(point.ts // PRICE_BUCKET_SECONDS)] = point
    return [by_bucket[key] for key in sorted(by_bucket)]


def _merge_bucketed_prices(
    target: dict[str, list[PricePoint]], new: dict[str, list[PricePoint]]
) -> dict[str, list[PricePoint]]:
    delta: dict[str, list[PricePoint]] = {}
    for key, values in new.items():
        if not values:
            continue
        bucketed_new = _bucket_prices(values)
        delta[key] = bucketed_new
        target[key] = _bucket_prices(target.get(key, []) + bucketed_new)
    return delta


@dataclass
class Overview:
    run_id: str
    project: str
    status: str
    encrypted_locked: bool
    # Whether this run is actively background-polled right now, i.e. whether
    # `/stream` would accept a subscription for it. False for every on-demand
    # (completed-run or not-yet-polled) computation - see `get_overview`.
    live_tracked: bool = False
    equity: list[EquityPoint] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)
    pnl: list[PnL] = field(default_factory=list)
    win_rates: list[WinRate] = field(default_factory=list)
    fills: list[Fills] = field(default_factory=list)
    health: list[HealthSample] = field(default_factory=list)
    symbol_prices: dict[str, list[PricePoint]] = field(default_factory=dict)
    channel_latency: dict[str, list[LatencySample]] = field(default_factory=dict)
    # Per-slot running fill count over time (a step chart), distinct from `fills`
    # above which only ever carries the latest cumulative total per slot.
    fill_history: dict[str, list[Fills]] = field(default_factory=dict)


@dataclass
class Delta:
    equity: list[EquityPoint]
    trades: list[Trade]
    pnl: list[PnL] = field(default_factory=list)
    win_rates: list[WinRate] = field(default_factory=list)
    fills: list[Fills] = field(default_factory=list)
    health: list[HealthSample] = field(default_factory=list)
    symbol_prices: dict[str, list[PricePoint]] = field(default_factory=dict)
    channel_latency: dict[str, list[LatencySample]] = field(default_factory=dict)
    fill_history: dict[str, list[Fills]] = field(default_factory=dict)


@dataclass
class _LiveState:
    project: str
    adapter: "LogSourceAdapter | _MergingAdapter | None"
    encrypted_locked: bool = False
    equity: list[EquityPoint] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)
    latest_pnl: dict[str, PnL] = field(default_factory=dict)
    latest_win_rates: dict[str, WinRate] = field(default_factory=dict)
    fill_totals: dict[str, Fills] = field(default_factory=dict)
    fill_history: dict[str, list[Fills]] = field(default_factory=dict)
    latest_health: dict[str, HealthSample] = field(default_factory=dict)
    symbol_prices: dict[str, list[PricePoint]] = field(default_factory=dict)
    channel_latency: dict[str, list[LatencySample]] = field(default_factory=dict)
    latency_adapters: dict[str, LogSourceAdapter] = field(default_factory=dict)
    market_adapters: dict[str, LogSourceAdapter] = field(default_factory=dict)
    subscribers: list["asyncio.Queue[Delta | None]"] = field(default_factory=list)


class LiveIngestionManager:
    def __init__(
        self,
        rustle_root: Path | None,
        ticktrader_root: Path | None,
        rustle_cwd: Path | None = None,
        ticktrader_cwd: Path | None = None,
    ) -> None:
        self._rustle_root = rustle_root
        self._ticktrader_root = ticktrader_root
        # Where each project's independent market-data collector writes
        # `data/{symbol}/tick_data/{day}.txt` - see `_tail_market_prices`.
        self._cwds = {"rustle": rustle_cwd, "ticktrader": ticktrader_cwd}
        self._live: dict[RunKey, _LiveState] = {}
        # Value: (log paths, their `_log_signature` when read, overview).
        self._completed_cache: dict[RunKey, tuple[list[Path], tuple, Overview]] = {}
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run_forever())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _run_forever(self) -> None:
        while True:
            self.poll_once()
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    def poll_once(self) -> None:
        """One tick: tail every currently-live run, drop ones that ended."""
        found = find_all_live(self._rustle_root, self._ticktrader_root, self._cwds)
        live_keys = set(found)

        for key in list(self._live):
            if key not in live_keys:
                state = self._live.pop(key)
                for queue in state.subscribers:
                    queue.put_nowait(None)  # sentinel: run ended, close the stream

        for key, (run_dir, manifest, project) in found.items():
            self._poll_run(key, run_dir, manifest, project)

    def _poll_run(self, key: RunKey, run_dir: Path, manifest: dict, project: str) -> None:
        log_paths = [p for p in _log_paths(run_dir, project) if p.is_file()]
        if not log_paths:
            return

        state = self._live.get(key)
        if state is None:
            encrypted = any(is_locked(p) for p in log_paths)
            if encrypted and project == "rustle":
                # An encrypted trade_log.jsonl locks the whole run out of background
                # polling, even though health_log.jsonl (a separate file) would still
                # be readable on its own - keeping that restriction deliberately
                # simple rather than half-locking a run.
                return
            adapter = None if encrypted else _make_adapters(log_paths, project, manifest)
            state = _LiveState(project=project, adapter=adapter, encrypted_locked=encrypted)
            self._live[key] = state

        equity: list[EquityPoint] = []
        trades: list[Trade] = []
        pnl: list[PnL] = []
        win_rates: list[WinRate] = []
        fills: list[Fills] = []
        health: list[HealthSample] = []
        prices: dict[str, list[PricePoint]] = {}
        latency: dict[str, list[LatencySample]] = {}

        if state.adapter is not None:
            parsed = state.adapter.tail()
            equity, trades = parsed.equity, parsed.trades
            pnl, win_rates, fills, health = parsed.pnl, parsed.win_rates, parsed.fills, parsed.health

        # Market prices always come from the independent collector, not the
        # trade log above - so they keep flowing even when that log is
        # encrypted-locked (`state.adapter is None`).
        prices = self._tail_market_prices(project, run_dir, manifest, state.market_adapters)

        if project == "ticktrader":
            # TickTrader-para's latency channels live in their own files, so they keep
            # flowing even when the trade log itself is encrypted-locked.
            latency = self._poll_ticktrader_latency(run_dir, state)
        elif project == "rustle":
            # health_log.jsonl is rustle's own separate file too (not, as an earlier
            # comment here assumed, interleaved into trade_log.jsonl).
            latency = self._poll_rustle_latency(run_dir, state)

        if not any((equity, trades, pnl, win_rates, fills, health, prices, latency)):
            return

        state.equity = _bucket_equity(state.equity + equity)
        # Uncapped: a run's total trade count is small enough (thousands, not
        # millions) to hold in memory for its lifetime - `/overview` trims to the
        # latest TRADE_TAPE_LIMIT for first paint; `/trades` pages through the rest.
        state.trades = state.trades + trades
        _merge_latest_by_slot(state.latest_pnl, pnl)
        _merge_latest_by_slot(state.latest_win_rates, win_rates)
        fill_history_delta = _record_fills(state.fill_totals, state.fill_history, fills)
        _merge_latest_health(state.latest_health, health)
        prices_delta = _merge_bucketed_prices(state.symbol_prices, prices)
        _merge_extend(state.channel_latency, latency)

        delta = Delta(
            equity=equity, trades=trades, pnl=pnl, win_rates=win_rates, fills=fills, health=health,
            symbol_prices=prices_delta, channel_latency=latency, fill_history=fill_history_delta,
        )
        for queue in state.subscribers:
            queue.put_nowait(delta)

    def _tail_market_prices(
        self,
        project: str,
        run_dir: Path,
        manifest: dict,
        adapters: dict[str, LogSourceAdapter] | None,
    ) -> dict[str, list[PricePoint]]:
        """Tail (or, with `adapters=None`, one-shot read) each of this run's
        real instruments' price file from the independent collector's `data/`
        tree - never the strategy's own trade log, which fragments one
        instrument into a fake per-slot "symbol" whenever `_run_symbols` can't
        resolve a real one."""
        cwd = self._cwds.get(project)
        if cwd is None:
            return {}
        day = _resolve_run_day(project, run_dir, manifest)
        symbols = _run_symbols(project, manifest)
        result: dict[str, list[PricePoint]] = {}
        for symbol, path in _resolve_symbol_tick_paths(cwd, manifest, symbols, day):
            if adapters is None:
                points = read_bucketed_market_prices(
                    path, symbol=symbol, day=day, bucket_seconds=PRICE_BUCKET_SECONDS
                )
            else:
                adapter = adapters.get(symbol)
                if adapter is None:
                    adapter = MarketTickAdapter(path, symbol=symbol, day=day)
                    adapters[symbol] = adapter
                points = adapter.tail().symbol_prices.get(symbol, [])
            if points:
                result[symbol] = points
        return result

    def _poll_ticktrader_latency(
        self, run_dir: Path, state: "_LiveState"
    ) -> dict[str, list[LatencySample]]:
        new: dict[str, list[LatencySample]] = {}
        for channel in TICKTRADER_LATENCY_CHANNELS:
            path = _ticktrader_latency_path(run_dir, channel)
            if not path.is_file():
                continue
            adapter = state.latency_adapters.get(channel)
            if adapter is None:
                adapter = TickTraderLatencyAdapter(path, channel=channel)
                state.latency_adapters[channel] = adapter
            samples = adapter.tail().channel_latency.get(channel, [])
            if samples:
                new[channel] = samples
        return new

    def _poll_rustle_latency(self, run_dir: Path, state: "_LiveState") -> dict[str, list[LatencySample]]:
        path = _rustle_health_log_path(run_dir)
        if not path.is_file():
            return {}
        adapter = state.latency_adapters.get("health")
        if adapter is None:
            adapter = RustleHealthLogAdapter(path)
            state.latency_adapters["health"] = adapter
        return adapter.tail().channel_latency

    def get_market_prices(self, project: str, run_id: str) -> dict[str, list[PricePoint]] | None:
        """Full-day 1-second-bucketed market price series for every instrument
        this run trades, loaded on demand when the Market tab is opened."""
        key = (project, run_id)
        state = self._live.get(key)
        if state is not None:
            return {k: list(v) for k, v in state.symbol_prices.items()}
        found = find_run(
            self._rustle_root, self._ticktrader_root, project, run_id, cwd=self._cwds.get(project)
        )
        if found is None:
            return None
        run_dir, manifest = found
        return self._tail_market_prices(project, run_dir, manifest, None)

    def get_api_calls(self, project: str, run_id: str) -> dict | None:
        """Broker API call counts by category and HTTP code, for the API calls tab."""
        found = find_run(
            self._rustle_root, self._ticktrader_root, project, run_id, cwd=self._cwds.get(project)
        )
        if found is None:
            return None
        return api_call_series(found[0] / "health_log.jsonl")

    def get_overview(self, project: str, run_id: str, *, include_market: bool = True) -> Overview | None:
        key = (project, run_id)

        state = self._live.get(key)
        if state is not None:
            return Overview(
                run_id=run_id, project=project, status="live", encrypted_locked=state.encrypted_locked,
                live_tracked=True,
                equity=list(state.equity), trades=list(state.trades),
                pnl=list(state.latest_pnl.values()), win_rates=list(state.latest_win_rates.values()),
                fills=list(state.fill_totals.values()), health=list(state.latest_health.values()),
                symbol_prices={k: list(v) for k, v in state.symbol_prices.items()} if include_market else {},
                channel_latency={k: list(v) for k, v in state.channel_latency.items()},
                fill_history={k: list(v) for k, v in state.fill_history.items()},
            )

        cached = self._completed_cache.get(key)
        if cached is not None and _log_signature(cached[0]) == cached[1]:
            overview = cached[2]
            if include_market and not overview.symbol_prices:
                found = find_run(
                    self._rustle_root, self._ticktrader_root, project, run_id, cwd=self._cwds.get(project)
                )
                if found is not None:
                    run_dir, manifest = found
                    overview.symbol_prices = self._tail_market_prices(project, run_dir, manifest, None)
            if not include_market and overview.symbol_prices:
                return replace(overview, symbol_prices={})
            return overview

        found = find_run(
            self._rustle_root, self._ticktrader_root, project, run_id, cwd=self._cwds.get(project)
        )
        if found is None:
            return None
        run_dir, manifest = found
        status = _status(run_type=manifest["run_type"], state=manifest["state"])
        log_paths = [p for p in _log_paths(run_dir, project) if p.is_file()]
        # Both projects' latency channels live in their own file(s), separate from
        # the trade log, so they stay readable regardless of its encryption state.
        if project == "ticktrader":
            channel_latency = _ticktrader_latency_snapshot(run_dir)
        elif project == "rustle":
            channel_latency = _rustle_latency_snapshot(run_dir)
        else:
            channel_latency = {}

        # Independent of the trade log below (which may not exist yet, or be
        # encrypted-locked) - see `_tail_market_prices`. When `include_market=False`,
        # deferred to `GET /api/runs/{project}/{run_id}/market` so initial Overview
        # load never blocks on parsing full-day market tick files.
        symbol_prices = (
            self._tail_market_prices(project, run_dir, manifest, None)
            if include_market
            else {}
        )

        if not log_paths:
            overview = Overview(
                run_id=run_id, project=project, status=status, encrypted_locked=False,
                symbol_prices=symbol_prices,
                channel_latency=channel_latency,
            )
        elif any(is_locked(p) for p in log_paths):
            overview = Overview(
                run_id=run_id, project=project, status=status, encrypted_locked=True,
                symbol_prices=symbol_prices,
                channel_latency=channel_latency,
            )
        else:
            adapter = _make_adapters(log_paths, project, manifest)
            parsed = adapter.tail()
            latest_pnl: dict[str, PnL] = {}
            latest_win_rates: dict[str, WinRate] = {}
            fill_totals: dict[str, Fills] = {}
            fill_history: dict[str, list[Fills]] = {}
            latest_health: dict[str, HealthSample] = {}
            _merge_latest_by_slot(latest_pnl, parsed.pnl)
            _merge_latest_by_slot(latest_win_rates, parsed.win_rates)
            _record_fills(fill_totals, fill_history, parsed.fills)
            _merge_latest_health(latest_health, parsed.health)
            overview = Overview(
                run_id=run_id, project=project, status=status, encrypted_locked=False,
                equity=_bucket_equity(parsed.equity), trades=parsed.trades,
                pnl=list(latest_pnl.values()), win_rates=list(latest_win_rates.values()),
                fills=list(fill_totals.values()), health=list(latest_health.values()),
                symbol_prices=symbol_prices,
                channel_latency=channel_latency,
                fill_history=fill_history,
            )

        if status != "live":
            self._completed_cache[key] = (log_paths, _log_signature(log_paths), overview)
            if log_paths:
                from .runs import _latest_pnl_total, _log_pnl_cache

                pnl_total = _latest_pnl_total(overview.pnl)
                if len(log_paths) == 1:
                    try:
                        st = log_paths[0].stat()
                        _log_pnl_cache[log_paths[0]] = ((st.st_size, st.st_mtime_ns), pnl_total)
                    except OSError:
                        pass
        return overview

    def live_pnl_totals(self) -> dict[RunKey, float]:
        """Total pnl (realized+unrealized) per currently-live run, read off the
        state this manager already tails every `POLL_INTERVAL_SECONDS` - lets
        `/api/runs` show live PnL without re-parsing each run's whole log from
        scratch on its own (much slower) poll cadence."""
        return {
            key: sum(p.realized + p.unrealized for p in state.latest_pnl.values())
            for key, state in self._live.items()
        }

    def get_trades(
        self, project: str, run_id: str, *, before: float | None, limit: int, slot: str | None = None
    ) -> list[Trade] | None:
        """Older page of a run's full (uncapped) trade history, for the trade
        tape's scroll-to-load - `/overview` only ever hands back the latest
        `TRADE_TAPE_LIMIT` for first paint."""
        overview = self.get_overview(project, run_id, include_market=False)
        if overview is None:
            return None
        trades = overview.trades
        if slot is not None:
            trades = [t for t in trades if t.slot == slot]
        if before is not None:
            trades = [t for t in trades if t.ts < before]
        return trades[-limit:]

    def subscribe(self, project: str, run_id: str) -> "asyncio.Queue[Delta | None] | None":
        state = self._live.get((project, run_id))
        if state is None:
            return None
        queue: "asyncio.Queue[Delta | None]" = asyncio.Queue()
        state.subscribers.append(queue)
        return queue

    def unsubscribe(self, project: str, run_id: str, queue: "asyncio.Queue[Delta | None]") -> None:
        state = self._live.get((project, run_id))
        if state is not None and queue in state.subscribers:
            state.subscribers.remove(queue)


def find_all_live(
    rustle_root: Path | None,
    ticktrader_root: Path | None,
    cwds: dict[str, Path | None] | None = None,
) -> dict[RunKey, tuple[Path, dict, str]]:
    """Every currently-live run's (run_dir, manifest, project), keyed by (project, run_id)."""
    cwds = cwds or {}
    live: dict[RunKey, tuple[Path, dict, str]] = {}
    for project, root in (("rustle", rustle_root), ("ticktrader", ticktrader_root)):
        if root is None:
            continue
        for run_dir, manifest in iter_runs(root, project, cwd=cwds.get(project)):
            if _status(run_type=manifest["run_type"], state=manifest["state"]) == "live":
                live[(project, manifest["run_id"])] = (run_dir, manifest, project)
    return live
