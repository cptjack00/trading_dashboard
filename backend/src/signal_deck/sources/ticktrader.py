"""Adapters for TickTrader-para's trade and latency logs.

Byte-offset tailing and marker/decoder handling live in `LogSourceAdapter`;
these classes only map decoded, complete lines onto the shared model.
Re-implemented from TickTrader-para's `dashboard/reader.py` incremental CSV
reading and JSONL latency reading, not imported as a dependency.
"""

from __future__ import annotations

import bisect
import csv
import json
import math
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import (
    EquityPoint,
    Fills,
    LatencySample,
    LogSourceAdapter,
    ParsedLog,
    PnL,
    PricePoint,
    Trade,
    WinRate,
)

def _parse_iso(text: str) -> float:
    return datetime.fromisoformat(text).timestamp() if text else 0.0


def _percentile(ordered: list[float], pct: float) -> float:
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return ordered[idx]


class TickTraderTradeLogAdapter(LogSourceAdapter):
    """Reads a per-slot `trade_log.csv`. Column order/set varies across
    strategy versions, so rows are looked up by header name, not position.
    """

    def __init__(
        self, path: Path, *, symbol: str, default_slot: str = "default", run_date: str | None = None, **kwargs: Any
    ) -> None:
        super().__init__(path, **kwargs)
        self._symbol = symbol
        self._default_slot = default_slot
        self._columns: list[str] | None = None
        self._slot_total: dict[str, float] = {}  # latest realized+unrealized per slot
        # trade_log.csv's timestamps are bare HH:MM:SS.mmm, no date - `run_date`
        # anchors them to a real epoch time so the frontend's time-axis charts
        # and time-of-day formatting show something meaningful. Falls back to
        # today (wrong calendar date for a run started on an earlier day, but
        # keeps relative time ordering correct) when the caller has no better
        # source (e.g. the run dir's own `YYYYMMDD`-stamped name).
        self._run_date = run_date or datetime.now().strftime("%Y%m%d")

    def _epoch(self, timestamp: str) -> float:
        if not timestamp:
            return 0.0
        # ponytail: some rows omit the fractional-second suffix; fall back to a
        # whole-second format instead of crashing the whole run-discovery scan.
        fmt = "%Y%m%d %H:%M:%S.%f" if "." in timestamp else "%Y%m%d %H:%M:%S"
        dt = datetime.strptime(f"{self._run_date} {timestamp}", fmt)
        return dt.timestamp()

    def parse_line(self, line: bytes, into: ParsedLog) -> None:
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            return
        values = next(csv.reader([text]))
        if self._columns is None:
            self._columns = values
            return
        if len(values) != len(self._columns):
            return
        self._handle_row(dict(zip(self._columns, values)), into)

    def _handle_row(self, row: dict[str, str], into: ParsedLog) -> None:
        ts = self._epoch(row.get("timestamp", ""))
        slot = row.get("slot_id") or self._default_slot

        # Emitted on every row that carries a pnl value, not just trades, so this
        # is a live per-slot equity curve rather than only per-trade deltas.
        pnl_str = row.get("pnl")
        if pnl_str:
            realized = float(pnl_str)
            unrealized = float(row.get("unrealized_pnl") or 0.0)
            into.pnl.append(PnL(ts=ts, slot=slot, realized=realized, unrealized=unrealized))
            # Overview's equity curve is the account's total mark-to-market value
            # over time - the sum of every slot's latest realized+unrealized, not
            # just this one slot's own delta.
            self._slot_total[slot] = realized + unrealized
            into.equity.append(EquityPoint(ts=ts, equity=sum(self._slot_total.values())))

        # ponytail: trade_log.csv carries no independent quote/tick stream, only
        # TRADE/FILL rows - so every matched-price point this adapter emits also
        # comes from a row that's a candidate trade marker (see `is_execution`
        # below); add a quote-tick handler here if trade_log.csv ever gains one.
        trade_price = row.get("trade_price")
        if row.get("type") in ("TRADE", "FILL") and trade_price:
            # A bare `type=="TRADE"` row is TickTrader-para's own public market-trade
            # print (pinetree_stream.py: "Trade (match) event - pinetree does not
            # report trade side", hence `trade_side` always "UNKNOWN" and `pnl` always
            # unchanged) - not an own-account fill. Only `type=="FILL"` or a populated
            # `action` (BUY/SELL/FILLED) means this row is our own execution.
            action = (row.get("action") or "").strip().upper()
            is_execution = row.get("type") == "FILL" or action in ("BUY", "SELL") or "FILLED" in action
            price = float(trade_price)
            trade = None
            if is_execution:
                qty = float(row.get("matched_volume") or 0.0)
                trade = Trade(
                    ts=ts,
                    symbol=self._symbol,
                    side=(row.get("trade_side") or "").lower(),
                    price=price,
                    qty=qty,
                    slot=slot,
                )
                into.trades.append(trade)
                if qty:
                    into.fills.append(Fills(ts=ts, slot=slot, count=int(qty)))
            into.add_price(self._symbol, PricePoint(ts=ts, price=price, trade=trade))


_SLOT_REASON = re.compile(r"slot:([^:]+):")
_FILL_STATUSES = ("PARTIALLY_FILLED", "FILLED")


class TickTraderOrdersAdapter(LogSourceAdapter):
    """Reads a multi-symbol run's `orders.txt` and realizes PnL per slot.

    A multi-symbol `trade_log.csv` keys rows by *symbol*, and its `pnl` column
    is one average-cost position per symbol shared by every slot trading it.
    When slots share a leg (spread_mm's main leg, spread_zscore's both legs)
    that books one slot's open position against another's fills, so the run's
    "realized" PnL can even flip sign. Here each fill is attributed to its slot
    and PnL is realized only when that slot's legs are all flat again.

    Attribution: a PLACE intent carries `reason: "slot:<id>:..."` and the
    REPORT written right after it carries the new order id. Fill reports carry
    the *incremental* qty and its own avg price (partials included). Live fill
    reports come off the broker stream stamped with utcnow(); everything else,
    and every backtest line, is local time - hence `fills_utc`.

    A live restart opens a fresh session dir but keeps its open positions;
    `carry` (see `runs.ticktrader_carry`) seeds each slot's carried legs, their
    cost basis and its still-resting order ids, so a carried trip realizes here
    instead of looking like a new position that never goes flat.
    """

    def __init__(
        self,
        path: Path,
        *,
        run_date: str,
        fee_per_contract: float = 0.0,
        slot_fees: dict[str, float] | None = None,
        fills_utc: bool = False,
        carry: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(path, **kwargs)
        self._run_date = run_date
        self._fee = fee_per_contract
        self._slot_fees = slot_fees or {}
        self._fills_utc = fills_utc
        self._place_intent: dict[str, Any] | None = None
        self._owner: dict[str, str] = {}  # order id -> slot
        self._side: dict[str, str] = {}  # order id -> BUY/SELL, for fill reports without one
        self._pos: dict[str, dict[str, float]] = {}  # slot -> symbol -> net qty
        self._cash: dict[str, float] = {}  # slot -> open round trip's cash flow, fees included
        self._realized: dict[str, float] = {}
        self._wins: Counter[str] = Counter()
        self._losses: Counter[str] = Counter()
        if carry:
            self._owner.update(carry["owner"])
            self._pos.update({slot: dict(legs) for slot, legs in carry["pos"].items()})
            self._cash.update(carry["cash"])

    def _epoch(self, timestamp: str, *, utc: bool) -> float:
        fmt = "%Y%m%d %H:%M:%S.%f" if "." in timestamp else "%Y%m%d %H:%M:%S"
        dt = datetime.strptime(f"{self._run_date} {timestamp}", fmt)
        return (dt.replace(tzinfo=timezone.utc) if utc else dt).timestamp()

    def parse_line(self, line: bytes, into: ParsedLog) -> None:
        # orders.txt runs to hundreds of MB, mostly quote modifies and status
        # echoes; skip those before paying for json.loads.
        if self._place_intent is None and b'"INTENT"' not in line and b'FILLED"' not in line:
            return
        text = line.strip()
        if not text:
            return
        row: dict[str, Any] = json.loads(text)
        intent, self._place_intent = self._place_intent, None
        if row.get("event") == "INTENT":
            if row.get("action") == "PLACE":
                self._place_intent = row
            return
        order_id = str(row.get("order_id") or "")
        if not order_id:
            return
        if row.get("side"):
            self._side.setdefault(order_id, row["side"])
        if intent is not None and row.get("price") == intent.get("price") and row.get("side") == intent.get("side"):
            match = _SLOT_REASON.match(intent.get("reason") or "")
            if match:
                self._owner.setdefault(order_id, match.group(1))
        qty = float(row.get("filled_qty") or 0.0)
        if row.get("status") in _FILL_STATUSES and qty > 0 and row.get("avg_price") is not None:
            self._fill(row, order_id, qty, into)

    def _fill(self, row: dict[str, Any], order_id: str, qty: float, into: ParsedLog) -> None:
        symbol = str(row.get("slot_id") or "")  # orders.txt's slot_id column is the symbol
        # ponytail: an order placed outside an intent (none seen so far) would
        # land here; keep it visible under its symbol rather than drop it.
        slot = self._owner.get(order_id, f"unattributed:{symbol}")
        side = (row.get("side") or self._side.get(order_id) or "").upper()
        price = float(row["avg_price"])
        signed = qty if side == "BUY" else -qty
        ts = self._epoch(str(row.get("ts") or ""), utc=self._fills_utc)

        pos = self._pos.setdefault(slot, {})
        pos[symbol] = pos.get(symbol, 0.0) + signed
        fee = self._slot_fees.get(slot, self._fee) * qty
        self._cash[slot] = self._cash.get(slot, 0.0) - signed * price - fee
        flat = all(abs(v) < 1e-9 for v in pos.values())
        if flat:
            trip = self._cash.pop(slot)
            self._realized[slot] = self._realized.get(slot, 0.0) + trip
            (self._wins if trip > 0 else self._losses)[slot] += 1

        trade = Trade(ts=ts, symbol=symbol, side=side.lower(), price=price, qty=qty, slot=slot, fee=fee)
        into.trades.append(trade)
        into.fills.append(Fills(ts=ts, slot=slot, count=int(qty)))
        into.pnl.append(PnL(ts=ts, slot=slot, realized=self._realized.get(slot, 0.0)))
        into.win_rates.append(
            WinRate(ts=ts, slot=slot, wins=self._wins[slot], losses=self._losses[slot], open=not flat)
        )
        into.equity.append(EquityPoint(ts=ts, equity=sum(self._realized.values())))


class TickTraderLatencyAdapter(LogSourceAdapter):
    """Reads a `*_latency.jsonl` file (one raw `duration_ms` sample per line)
    and emits a running mean/p99/p999 for `channel` on every new sample.

    ponytail: keeps every raw sample in memory (fine for a single trading-day
    session - tens of thousands of samples, not millions) but inserts each new
    sample into an already-sorted list (`bisect.insort`) and keeps a running
    sum, rather than resorting/resumming the full history on every line - a
    real multi-strategy session's ~32k-sample api_latency.jsonl made the old
    full-resort-per-line approach take minutes, not the seconds the comment
    here used to assume.
    """

    def __init__(self, path: Path, *, channel: str, **kwargs: Any) -> None:
        super().__init__(path, **kwargs)
        self._channel = channel
        self._durations: list[float] = []
        self._sum: float = 0.0

    def parse_line(self, line: bytes, into: ParsedLog) -> None:
        text = line.strip()
        if not text:
            return
        event: dict[str, Any] = json.loads(text)
        duration = event.get("duration_ms")
        if duration is None:
            return
        value = float(duration)
        bisect.insort(self._durations, value)
        self._sum += value
        into.add_latency(
            self._channel,
            LatencySample(
                ts=_parse_iso(event.get("ts", "")),
                mean=self._sum / len(self._durations),
                p99=_percentile(self._durations, 0.99),
                p999=_percentile(self._durations, 0.999),
            ),
        )
