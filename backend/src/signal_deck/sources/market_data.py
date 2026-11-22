"""Adapter for the independent market-data collector's per-symbol tick files.

`tt-collect` (rustle) and `collect_mqtt_data_v4.py` (ticktrader) run outside
this dashboard entirely, each writing `{cwd}/data/{symbol}/tick_data/
{YYYYMMDD}.txt` - one line per trade: `HH:MM:SS.mmm {"price":<p>,...}` (same
format for both). Tailing this instead of a strategy's own trade log gives
one real price series per instrument, independent of how many strategy slots
(or none at all) happen to be trading it right now.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .base import LogSourceAdapter, ParsedLog, PricePoint

_PRICE_RE = re.compile(rb'"price"\s*:\s*([-\d.eE]+)')
_ALIAS_UNDERLYINGS = {"VN30F": "41I1", "VN100F": "41I2"}
_ALIAS_RE = re.compile(r"^(?P<root>VN30F|VN100F)(?P<rank>[12])(?P<kind>[MQ])$")
_MONTH_LETTERS = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "A", 11: "B", 12: "C"}
_YEAR_ANCHOR_LETTER = "G"
_YEAR_ANCHOR = 2026

# VN public holidays (2025..2030) from tt-core/src/contracts/vn_holidays.rs so
# third-Thursday delivery dates step back over Tet/holidays identically to both
# trading engines without requiring an external `holidays` package.
_VN_HOLIDAYS: frozenset[date] = frozenset(
    date(y, m, d)
    for y, m, d in (
        (2025, 1, 1), (2025, 1, 27), (2025, 1, 28), (2025, 1, 29), (2025, 1, 30), (2025, 1, 31),
        (2025, 2, 1), (2025, 4, 7), (2025, 4, 30), (2025, 5, 1), (2025, 9, 1), (2025, 9, 2),
        (2026, 1, 1), (2026, 2, 16), (2026, 2, 17), (2026, 2, 18), (2026, 2, 19), (2026, 2, 20),
        (2026, 4, 26), (2026, 4, 27), (2026, 4, 30), (2026, 5, 1), (2026, 9, 1), (2026, 9, 2),
        (2027, 1, 1), (2027, 2, 4), (2027, 2, 5), (2027, 2, 6), (2027, 2, 7), (2027, 2, 8),
        (2027, 2, 9), (2027, 2, 10), (2027, 4, 16), (2027, 4, 30), (2027, 5, 1), (2027, 5, 3),
        (2027, 9, 2), (2027, 9, 3),
        (2028, 1, 1), (2028, 1, 3), (2028, 1, 24), (2028, 1, 25), (2028, 1, 26), (2028, 1, 27),
        (2028, 1, 28), (2028, 1, 29), (2028, 4, 4), (2028, 4, 30), (2028, 5, 1), (2028, 5, 2),
        (2028, 9, 1), (2028, 9, 2), (2028, 9, 4),
        (2029, 1, 1), (2029, 2, 12), (2029, 2, 13), (2029, 2, 14), (2029, 2, 15), (2029, 2, 16),
        (2029, 4, 23), (2029, 4, 30), (2029, 5, 1), (2029, 9, 2), (2029, 9, 3), (2029, 9, 4),
        (2030, 1, 1), (2030, 1, 31), (2030, 2, 1), (2030, 2, 2), (2030, 2, 3), (2030, 2, 4),
        (2030, 2, 5), (2030, 2, 6), (2030, 4, 12), (2030, 4, 30), (2030, 5, 1), (2030, 9, 2),
        (2030, 9, 3),
    )
)


def _delivery_date(year: int, month: int) -> date:
    first = date(year, month, 1)
    day = first + timedelta(days=(3 - first.weekday()) % 7 + 14)
    while day.weekday() >= 5 or day in _VN_HOLIDAYS:
        day -= timedelta(days=1)
    return day


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def resolve_futures_alias(symbol: str, day_yyyymmdd: str) -> str | None:
    """Resolve an index-futures alias (`VN30F1M`, `VN100F2Q`, ...) to its
    contract code (`41I1GC000`, ...) on `day_yyyymmdd`, or None if `symbol` is
    not an alias."""
    match = _ALIAS_RE.match(symbol.strip().upper())
    if match is None:
        return None
    try:
        trading_day = datetime.strptime(day_yyyymmdd, "%Y%m%d").date()
    except ValueError:
        return None
    year, month = trading_day.year, trading_day.month
    if trading_day > _delivery_date(year, month):
        year, month = _next_month(year, month)
    f1m = (year, month)
    f2m = _next_month(*f1m)
    quarters: list[tuple[int, int]] = []
    ym = f2m
    while len(quarters) < 2:
        ym = _next_month(*ym)
        if ym[1] % 3 == 0:
            quarters.append(ym)
    chain = (f1m, f2m, *quarters)
    index = (0 if match.group("kind") == "M" else 2) + int(match.group("rank")) - 1
    c_year, c_month = chain[index]
    letter = chr(ord(_YEAR_ANCHOR_LETTER) + c_year - _YEAR_ANCHOR)
    underlying = _ALIAS_UNDERLYINGS[match.group("root")]
    return f"{underlying}{letter}{_MONTH_LETTERS[c_month]}000"


def _day_epoch(day_yyyymmdd: str) -> float | None:
    try:
        return datetime.strptime(day_yyyymmdd, "%Y%m%d").timestamp()
    except ValueError:
        return None


_MAX_MARKET_SNAPSHOT_CACHE = 64
_market_snapshot_cache: "OrderedDict[tuple[Path, str, int], tuple[tuple[int, int], list[PricePoint]]]" = OrderedDict()


def read_bucketed_market_prices(
    path: Path, *, symbol: str, day: str, bucket_seconds: int = 1
) -> list[PricePoint]:
    """Read a full day's market tick file and collapse it to one `PricePoint`
    per `bucket_seconds` window (keeping the latest trade price in each bucket),
    cached by `(path, day, bucket_seconds)` and invalidated whenever the file's
    `(st_size, st_mtime_ns)` changes.

    When `bucket_seconds == 1`, lines sharing the same `HH:MM:SS` prefix are
    deduplicated before regex/float parsing so a 13.5 MB (~132k-line) tick file
    parses in ~45 ms instead of ~250 ms while producing the exact same points
    `lightweight-charts` renders."""
    try:
        st = path.stat()
    except OSError:
        return []
    sig = (st.st_size, st.st_mtime_ns)
    cache_key = (path, day, bucket_seconds)
    cached = _market_snapshot_cache.get(cache_key)
    if cached is not None and cached[0] == sig:
        _market_snapshot_cache.move_to_end(cache_key)
        return list(cached[1])

    day_epoch = _day_epoch(day)
    points: list[PricePoint] = []
    if bucket_seconds == 1 and day_epoch is not None:
        lines_by_hms: dict[bytes, bytes] = {}
        fallback = False
        try:
            with path.open("rb") as f:
                for line in f:
                    raw = line.lstrip()
                    if not raw:
                        continue
                    if len(raw) >= 12 and raw[2] == 58 and raw[5] == 58:
                        if b'"price"' in raw:
                            lines_by_hms[raw[:8]] = raw
                    else:
                        fallback = True
                        break
        except OSError:
            return []
        if not fallback:
            by_sec: dict[int, PricePoint] = {}
            for hms, raw in lines_by_hms.items():
                _, _, payload = raw.partition(b" ")
                if not payload:
                    continue
                price_val: float | None = None
                m = _PRICE_RE.search(payload)
                if m is not None and payload.lstrip().startswith(b"{") and payload.rstrip().endswith(b"}"):
                    try:
                        price_val = float(m.group(1))
                    except ValueError:
                        price_val = None
                if price_val is None:
                    try:
                        row = json.loads(payload)
                        if row.get("price") is not None:
                            price_val = float(row["price"])
                    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError):
                        continue
                if price_val is None:
                    continue
                try:
                    ts_bytes = raw.partition(b" ")[0]
                    ts = (
                        day_epoch
                        + int(hms[0:2]) * 3600
                        + int(hms[3:5]) * 60
                        + float(ts_bytes[6:])
                    )
                except ValueError:
                    continue
                by_sec[int(ts // bucket_seconds)] = PricePoint(ts=ts, price=price_val)
            points = [by_sec[k] for k in sorted(by_sec)]
        else:
            raw_points = MarketTickAdapter(path, symbol=symbol, day=day).tail().symbol_prices.get(symbol, [])
            by_sec = {int(p.ts // bucket_seconds): p for p in raw_points}
            points = [by_sec[k] for k in sorted(by_sec)]
    else:
        raw_points = MarketTickAdapter(path, symbol=symbol, day=day).tail().symbol_prices.get(symbol, [])
        if bucket_seconds > 0:
            by_sec = {int(p.ts // bucket_seconds): p for p in raw_points}
            points = [by_sec[k] for k in sorted(by_sec)]
        else:
            points = raw_points

    _market_snapshot_cache[cache_key] = (sig, points)
    while len(_market_snapshot_cache) > _MAX_MARKET_SNAPSHOT_CACHE:
        _market_snapshot_cache.popitem(last=False)
    return list(points)


class MarketTickAdapter(LogSourceAdapter):
    def __init__(self, path: Path, *, symbol: str, day: str, tail_lines_limit: int | None = None, **kwargs: Any) -> None:
        super().__init__(path, **kwargs)
        self._symbol = symbol
        self._day = day
        self._day_epoch = _day_epoch(day)
        if tail_lines_limit is not None and tail_lines_limit > 0:
            # One-shot snapshot reads only ever keep the last `tail_lines_limit`
            # points (e.g. PRICE_HISTORY_LIMIT = 500) - seek near EOF instead of
            # parsing all 14 MB (~150k lines) from byte 0 and discarding 99.7%.
            try:
                size = path.stat().st_size
                approx_bytes = tail_lines_limit * 256
                if size > approx_bytes:
                    with path.open("rb") as f:
                        f.seek(size - approx_bytes)
                        f.readline()  # advance past any partial line
                        self._offset = f.tell()
                    self._header_checked = True
            except OSError:
                pass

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
        dt = datetime.strptime(f"{self._day} {timestamp}", "%Y%m%d %H:%M:%S.%f")
        return dt.timestamp()

    def parse_line(self, line: bytes, into: ParsedLog) -> None:
        raw = line.strip()
        if not raw:
            return
        ts_bytes, _, payload = raw.partition(b" ")
        if not payload:
            return
        # Fast regex path if payload is valid JSON object containing "price";
        # validate with json.loads when payload looks malformed.
        m = _PRICE_RE.search(payload)
        if m is not None and payload.startswith(b"{") and payload.endswith(b"}"):
            try:
                price_val = float(m.group(1))
                ts_str = ts_bytes.decode("ascii", errors="replace")
                into.add_price(self._symbol, PricePoint(ts=self._epoch(ts_str), price=price_val))
                return
            except ValueError:
                pass
        try:
            row: dict[str, Any] = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        price = row.get("price")
        if price is None:
            return
        into.add_price(self._symbol, PricePoint(ts=self._epoch(ts_bytes.decode("utf-8", errors="replace")), price=float(price)))
