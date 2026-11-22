"""Adapter for the independent market-data collector's per-symbol tick files.

`tt-collect` (rustle) and `collect_mqtt_data_v4.py` (ticktrader) run outside
this dashboard entirely, each writing `{cwd}/data/{symbol}/tick_data/
{YYYYMMDD}.txt` - one line per trade: `HH:MM:SS.mmm {"price":<p>,...}` (same
format for both). Tailing this instead of a strategy's own trade log gives
one real price series per instrument, independent of how many strategy slots
(or none at all) happen to be trading it right now.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import LogSourceAdapter, ParsedLog, PricePoint

_PRICE_RE = re.compile(rb'"price"\s*:\s*([-\d.eE]+)')


def _day_epoch(day_yyyymmdd: str) -> float | None:
    try:
        return datetime.strptime(day_yyyymmdd, "%Y%m%d").timestamp()
    except ValueError:
        return None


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
