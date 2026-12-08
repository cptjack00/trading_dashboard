"""Broker API call counts from a run's `health_log.jsonl`.

Rustle writes it natively; TickTrader-para writes the same `api_request` scheme
(endpoint + HTTP code labels, cumulative since process start). Each snapshot is
diffed against the previous one to get calls per second per (category, code).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CATEGORIES = ("order_replace", "order_place", "order_cancel", "order_status")
OTHER = "other"

_cache: dict[Path, tuple[tuple[int, int], dict[str, Any]]] = {}


def _category(endpoint: str) -> str:
    return endpoint if endpoint in CATEGORIES else OTHER


def api_call_series(path: Path) -> dict[str, Any]:
    """`{"totals": {cat: {code: n}}, "series": {cat: {code: [[ts, per_s], ...]}}}`.

    A counter that goes backwards means the process restarted: that snapshot's
    value is then the delta itself (counters start again from zero).
    """
    try:
        st = path.stat()
    except OSError:
        return {"totals": {}, "series": {}}
    sig = (st.st_size, st.st_mtime_ns)
    cached = _cache.get(path)
    if cached is not None and cached[0] == sig:
        return cached[1]

    totals: dict[str, dict[str, int]] = {}
    series: dict[str, dict[str, list[list[float]]]] = {}
    prev: dict[tuple[str, str], int] = {}
    prev_ts: float | None = None
    # ponytail: re-parses the whole file when it changes; a full day is ~5k lines.
    with path.open("rb") as f:
        for raw in f:
            try:
                event = json.loads(raw)
            except ValueError:
                continue  # torn last line while the run is writing
            ts = event.get("ts_ms", 0) / 1000.0
            cur: dict[tuple[str, str], int] = {}
            for entry in event.get("api_request") or []:
                labels = entry.get("labels", {})
                key = (_category(labels.get("endpoint", "")), str(labels.get("code", "")))
                cur[key] = cur.get(key, 0) + int(entry.get("count", 0))
            restarted = any(n < prev.get(k, 0) for k, n in cur.items())
            dt = ts - prev_ts if prev_ts is not None else 0.0
            for key, n in cur.items():
                delta = n if restarted else n - prev.get(key, 0)
                cat, code = key
                totals.setdefault(cat, {})
                totals[cat][code] = totals[cat].get(code, 0) + delta
                if prev_ts is not None and dt > 0:
                    series.setdefault(cat, {}).setdefault(code, []).append([ts, delta / dt])
            prev, prev_ts = cur, ts

    result = {"totals": totals, "series": series}
    _cache[path] = (sig, result)
    return result
