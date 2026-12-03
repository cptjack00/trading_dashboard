"""Read-only view of rustle's `tt-md-gateway` (`{data_dir}/_gateway/`).

- `status.json`: rewritten atomically every ~2s with upstream/client state.
- `health_log_YYYYMMDD.jsonl`: same line schema as a rustle run's
  `health_log.jsonl`, so `RustleHealthLogAdapter` reads it unchanged and yields
  `md:dnse_md`, `md:pinetree_md`, `md:ssi_md`. YYYYMMDD is the VN date the
  gateway booted on (it is restarted daily).
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .sources.base import LatencySample
from .sources.rustle import RustleHealthLogAdapter

VN_TZ = timezone(timedelta(hours=7))

_cache: dict[Path, tuple[tuple[int, int], dict[str, list[LatencySample]]]] = {}


def vn_today() -> str:
    return datetime.now(VN_TZ).strftime("%Y%m%d")


def _latency(path: Path) -> dict[str, list[LatencySample]]:
    # ponytail: full re-parse whenever the file grows (~5k lines/day at 5s
    # cadence); keep the adapter between calls and tail incrementally if this shows up in profiles.
    try:
        st = path.stat()
    except OSError:
        return {}
    sig = (st.st_size, st.st_mtime_ns)
    cached = _cache.get(path)
    if cached is not None and cached[0] == sig:
        return cached[1]
    result = RustleHealthLogAdapter(path).tail().channel_latency
    _cache[path] = (sig, result)
    return result


def gateway_overview(gateway_dir: Path | None, date: str | None = None) -> dict:
    if gateway_dir is None or not gateway_dir.is_dir():
        return {"available": False}
    day = date or vn_today()
    status = None
    try:
        status = json.loads((gateway_dir / "status.json").read_text())
    except (OSError, ValueError):
        pass
    stale_ms = int(time.time() * 1000) - status["ts_ms"] if status and "ts_ms" in status else None
    latency = _latency(gateway_dir / f"health_log_{day}.jsonl")
    return {
        "available": True,
        "date": day,
        "status": status,
        "stale_ms": stale_ms,
        "channel_latency": {k: [asdict(s) for s in v] for k, v in latency.items()},
    }
