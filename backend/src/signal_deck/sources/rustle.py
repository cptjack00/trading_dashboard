"""Adapter for rustle's `trade_log.jsonl`.

Frozen 12-column schema (`crates/tt-engine/src/trade_log_schema.rs`):
`slot_id, timestamp, type, best_bid, best_ask, spread, trade_price,
trade_side, matched_volume, position, action, pnl`. `type` is always
`"CONTROL"` in production (rustle's own doc comment on the schema module
confirms this - order-lifecycle rows, not raw market ticks), so it carries
no useful signal here; `action` is the real discriminator. Only
`action == "FILLED"` rows represent an actual fill - `OPEN`/`REPLACED`/
`CANCELLED` rows are order-lifecycle noise with an unchanged `pnl` (verified
against a real run: `pnl` only moves on `FILLED` rows). `pnl` itself is each
slot's running realized-pnl snapshot as of that row, not a per-fill delta -
confirmed by cross-checking a slot's last `FILLED` row against tt-replay's
own printed per-lane summary for that slot.

There is no `symbol` column, so a fill's instrument comes from the run's own
config TOML (`[[multi_symbol.slots]] slot_label -> config.symbol`), read
once when the adapter is constructed. `timestamp` is a bare `HH:MM:SS.mmm`
with no date, so the config's `from_date` anchors it to a real epoch time -
this only works for the single-date runs the New Run flow launches (backtest
launches pass `--out`, which itself only accepts a single resolved date).
"""

from __future__ import annotations

import bisect
import json
import re
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import EquityPoint, Fills, LatencySample, LogSourceAdapter, ParsedLog, PnL, PricePoint, Trade, WinRate


def _load_slot_symbols(config_path: Path) -> dict[str, str]:
    try:
        data = tomllib.loads(config_path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    slots = data.get("multi_symbol", {}).get("slots", [])
    return {
        slot["slot_label"]: slot["config"]["symbol"]
        for slot in slots
        if "slot_label" in slot and "symbol" in slot.get("config", {})
    }


def _load_run_date(config_path: Path) -> str | None:
    try:
        data = tomllib.loads(config_path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    date = data.get("from_date")
    return date if isinstance(date, str) else None


def _day_epoch(day_yyyymmdd: str) -> float | None:
    try:
        return datetime.strptime(day_yyyymmdd, "%Y%m%d").timestamp()
    except ValueError:
        return None


class RustleAdapter(LogSourceAdapter):
    def __init__(
        self,
        path: Path,
        *,
        config_path: Path | None = None,
        run_date: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(path, **kwargs)
        self._slot_symbols = _load_slot_symbols(config_path) if config_path else {}
        folder_date = path.parent.name if re.fullmatch(r"\d{8}", path.parent.name) else None
        resolved_date = (
            run_date
            or folder_date
            or (_load_run_date(config_path) if config_path else None)
            or datetime.now().strftime("%Y%m%d")
        )
        # Fallback: today, in whatever timezone this process runs in - wrong
        # calendar date for a historical backtest, but keeps the run usable
        # (relative time ordering within the run is still correct) instead of
        # refusing to render when a config can't be read.
        self._run_date = resolved_date
        self._day_epoch = _day_epoch(self._run_date)
        self._slot_realized: dict[str, float] = {}
        self._slot_open_realized: dict[str, float] = {}
        self._slot_wins: dict[str, int] = {}
        self._slot_losses: dict[str, int] = {}
        self._slot_fill_count: dict[str, int] = {}
        # Day-PnL marks (rows from a rustle build that logs them): each carried
        # slot's OPEN_MARK baseline, whether it is flat, and its close MARKs.
        self._open_unrealized: dict[str, float] = {}
        self._flat: dict[str, bool] = {}
        self._marks: dict[str, dict[str, float]] = {}
        self._last_ts = float("-inf")

    def _epoch(self, timestamp: str) -> float:
        if self._day_epoch is not None and len(timestamp) >= 8 and timestamp[2] == ":" and timestamp[5] == ":":
            try:
                return (
                    self._day_epoch
                    + int(timestamp[0:2]) * 3600
                    + int(timestamp[3:5]) * 60
                    + float(timestamp[6:])
                )
            except ValueError:
                pass
        dt = datetime.strptime(f"{self._run_date} {timestamp}", "%Y%m%d %H:%M:%S.%f")
        return dt.timestamp()

    def _unrealized(self, slot: str) -> float:
        """Slot open-position PnL relative to its day baseline, so realized +
        this is day PnL. Exact once the close MARKs land, or while the slot is
        flat (nothing open: 0 − baseline). Mid-position before close there is no
        mark, so it reads 0. ponytail: no intraday marks, add MARK rows on a
        timer in rustle if the live intraday curve needs them."""
        baseline = self._open_unrealized.get(slot, 0.0)
        if slot in self._marks:
            return sum(self._marks[slot].values()) - baseline
        return -baseline if self._flat.get(slot, False) else 0.0

    def parse_line(self, line: bytes, into: ParsedLog) -> None:
        # 99.9%+ of a production trade_log.jsonl is OPEN/REPLACED/CANCELLED
        # order-lifecycle noise; skip lines that can't carry FILLED, MARK, or
        # OPEN_MARK before paying for json.loads.
        if b'"FILLED"' not in line and b'"MARK"' not in line and b'"OPEN_MARK"' not in line:
            return
        text = line.strip()
        if not text:
            return
        row: dict[str, Any] = json.loads(text)
        action = row.get("action")
        if action not in ("FILLED", "MARK", "OPEN_MARK"):
            return

        slot: str = row["slot_id"]
        # Rows are in engine order, but a multi-leg slot's reports can carry
        # slightly earlier exchange stamps than the row before them. Clamp so a
        # later ts-sort (live.py) can't reorder a slot's running pnl.
        ts = self._last_ts = max(self._epoch(row["timestamp"]), self._last_ts)
        realized = row["pnl"]
        self._slot_realized[slot] = realized

        if action == "OPEN_MARK":
            self._open_unrealized[slot] = row.get("unrealized") or 0.0
            self._flat[slot] = False
            into.win_rates.append(
                WinRate(
                    ts=ts,
                    slot=slot,
                    wins=self._slot_wins.get(slot, 0),
                    losses=self._slot_losses.get(slot, 0),
                    open=True,
                )
            )
            return
        if action == "MARK":
            if row.get("unrealized") is not None:
                self._marks.setdefault(slot, {})[row["symbol"]] = row["unrealized"]
            into.pnl.append(PnL(ts=ts, slot=slot, realized=realized, unrealized=self._unrealized(slot)))
            into.equity.append(EquityPoint(ts=ts, equity=self._equity()))
            return

        symbol: str = row.get("symbol") or self._slot_symbols.get(slot, slot)
        trade = Trade(ts=ts, symbol=symbol, side=row["trade_side"].lower(), price=row["trade_price"], qty=row["matched_volume"], slot=slot)
        into.trades.append(trade)
        into.add_price(symbol, PricePoint(ts=ts, price=row["trade_price"], trade=trade))

        if "outcome" in row:
            # The engine scores a round trip on exactly the fill that leaves the
            # slot flat across all its legs, so `outcome` doubles as the flat flag.
            self._flat[slot] = row["outcome"] is not None
        into.pnl.append(PnL(ts=ts, slot=slot, realized=realized, unrealized=self._unrealized(slot)))
        into.equity.append(EquityPoint(ts=ts, equity=self._equity()))

        if "outcome" in row:
            is_flat = self._flat[slot]
            if row["outcome"] == "win":
                self._slot_wins[slot] = self._slot_wins.get(slot, 0) + 1
            elif row["outcome"] == "loss":
                self._slot_losses[slot] = self._slot_losses.get(slot, 0) + 1
        else:
            # Older logs have no outcome column. `row["position"]` is the whole
            # lane's (every slot on that symbol), not this slot's, so assume the
            # size-1 single-leg strategies of that era: a round trip every 2 fills.
            fill_count = self._slot_fill_count.get(slot, 0) + 1
            self._slot_fill_count[slot] = fill_count
            is_flat = fill_count % 2 == 0
            if is_flat:
                delta = realized - self._slot_open_realized.get(slot, 0.0)
                if delta > 0:
                    self._slot_wins[slot] = self._slot_wins.get(slot, 0) + 1
                elif delta < 0:
                    self._slot_losses[slot] = self._slot_losses.get(slot, 0) + 1
                self._slot_open_realized[slot] = realized
        into.win_rates.append(
            WinRate(
                ts=ts, slot=slot,
                wins=self._slot_wins.get(slot, 0), losses=self._slot_losses.get(slot, 0),
                open=not is_flat,
            )
        )

        into.fills.append(Fills(ts=ts, slot=slot, count=1))

    def _equity(self) -> float:
        return sum(r + self._unrealized(s) for s, r in self._slot_realized.items())


@dataclass(frozen=True)
class _HistTotals:
    """One label-set's cumulative Prometheus histogram state, as carried in a
    `health_log.jsonl` line - counters since process start, not a windowed sample."""

    count: int
    sum: float
    buckets: list[tuple[float, int]]


def _reduce_key(family: str, labels: dict[str, Any]) -> str:
    """Collapses a histogram's label-set to the channel name the Latency tab
    groups by. `md_latency` is labelled by feed; `api_request` by endpoint
    (across every response code, since a per-code split would fragment one
    real channel into a dozen near-empty ones for little benefit)."""
    return labels.get("feed") or labels.get("endpoint") or family


def _merge_hist(a: _HistTotals, b: _HistTotals) -> _HistTotals:
    return _HistTotals(
        count=a.count + b.count,
        sum=a.sum + b.sum,
        buckets=[(le, ca + cb) for (le, ca), (_, cb) in zip(a.buckets, b.buckets)],
    )


def _bucket_percentile(buckets: list[tuple[float, int]], total: int, pct: float) -> float:
    """Prometheus's own `histogram_quantile` approach: linearly interpolate
    within the bucket where the cumulative count crosses the target rank."""
    if total <= 0 or not buckets:
        return 0.0
    rank = pct * total
    prev_le, prev_count = 0.0, 0
    for le, count in buckets:
        if count >= rank:
            span = count - prev_count
            return le if span <= 0 else prev_le + (rank - prev_count) / span * (le - prev_le)
        prev_le, prev_count = le, count
    # Rank spills past the last finite bucket, i.e. into the implicit +Inf
    # bucket `health_log.jsonl` doesn't carry - clamp to the last bound, which
    # is only a floor (see `_spills_past_buckets`), not an estimate.
    return prev_le


def _spills_past_buckets(buckets: list[tuple[float, int]], total: int, pct: float) -> bool:
    return total > 0 and bool(buckets) and buckets[-1][1] < pct * total


def _bucket_percentile_fast(les: list[float], counts: list[int], total: int, pct: float) -> float:
    """Prometheus's own `histogram_quantile` approach: binary-search the bucket
    where the cumulative count crosses the target rank and linearly interpolate."""
    if total <= 0 or not counts:
        return 0.0
    rank = pct * total
    idx = bisect.bisect_left(counts, rank)
    if idx >= len(counts):
        return les[-1]
    le = les[idx]
    count = counts[idx]
    prev_le = les[idx - 1] if idx > 0 else 0.0
    prev_count = counts[idx - 1] if idx > 0 else 0
    span = count - prev_count
    return le if span <= 0 else prev_le + (rank - prev_count) / span * (le - prev_le)


class RustleHealthLogAdapter(LogSourceAdapter):
    """Tails rustle's `health_log.jsonl` - a live/shadow-only, ~5s-cadence
    snapshot of the same in-process Prometheus histograms `/metrics` would
    scrape (`crates/tt-log/src/metrics.rs`), independent of whether anything
    is actually scraping.

    Each snapshot is *cumulative* since process start, so on its own it says
    nothing about recent latency - keep the previous cumulative totals per
    channel and diff consecutive snapshots to recover that interval's actual
    samples (mean, and p99/p999 interpolated from the delta bucket counts).
    """

    def __init__(self, path: Path, **kwargs: Any) -> None:
        super().__init__(path, **kwargs)
        self._previous: dict[str, tuple[int, float, list[int]]] = {}
        self._channel_les: dict[str, list[float]] = {}

    def parse_line(self, line: bytes, into: ParsedLog) -> None:
        text = line.strip()
        if not text:
            return
        if b'"md_latency":[]' in text and b'"api_request":[]' in text:
            return
        event: dict[str, Any] = json.loads(text)
        ts = event.get("ts_ms", 0) / 1000.0

        for family, prefix in (("md_latency", "md"), ("api_request", "api")):
            entries = event.get(family)
            if not entries:
                continue
            merged: dict[str, list[Any]] = {}
            for entry in entries:
                key = _reduce_key(family, entry.get("labels", {}))
                channel = f"{prefix}:{key}"
                buckets = entry["buckets"]
                if channel not in self._channel_les:
                    self._channel_les[channel] = [b["le"] for b in buckets]
                counts = [b["count"] for b in buckets]
                cur = merged.get(channel)
                if cur is None:
                    merged[channel] = [entry["count"], entry["sum"], counts]
                else:
                    cur[0] += entry["count"]
                    cur[1] += entry["sum"]
                    cur_c = cur[2]
                    for i, c in enumerate(counts):
                        cur_c[i] += c

            for channel, (tot_count, tot_sum, tot_counts) in merged.items():
                prior = self._previous.get(channel)
                self._previous[channel] = (tot_count, tot_sum, tot_counts)
                # A run's own restart resets the underlying counters to zero,
                # producing a negative delta here too - either way there's no
                # valid interval to report yet, just a new baseline to diff from.
                if prior is None or tot_count - prior[0] <= 0:
                    continue

                delta_count = tot_count - prior[0]
                delta_sum = tot_sum - prior[1]
                delta_counts = [c - pc for c, pc in zip(tot_counts, prior[2])]
                les = self._channel_les[channel]
                last_c = delta_counts[-1] if delta_counts else 0
                into.add_latency(
                    channel,
                    LatencySample(
                        ts=ts,
                        mean=(delta_sum / delta_count) * 1000,
                        p99=_bucket_percentile_fast(les, delta_counts, delta_count, 0.99) * 1000,
                        p999=_bucket_percentile_fast(les, delta_counts, delta_count, 0.999) * 1000,
                        p99_capped=delta_count > 0 and bool(delta_counts) and last_c < 0.99 * delta_count,
                        p999_capped=delta_count > 0 and bool(delta_counts) and last_c < 0.999 * delta_count,
                    ),
                )
