"""Deterministic, programmatic Live vs Backtest PnL comparison & report builder
for `rustle` runs (replacing the headless Claude CLI spawn).

Supports:
1. Single or multi-segment (joined) comparisons across a trading day:
   - Given 1..N `rustle` live (or backtest) runs on a date, orders them
     chronologically by their active order-event window `[start, end]`.
   - For each live or shadow segment `live_<stem>/<date>` (or `shadow_<stem>/<date>`),
     automatically resolves its counterpart backtest `<stem>_fwd/<date>` (where
     `bar_forward_report.py` stores EOD checkpointed forward replays),
     `bt_<stem>/<date>`, `<stem>/<date>`, or `backtest_<stem>/<date>`. If the
     backtest log is missing, generates a safe, checkpoint-free throwaway
     backtest config (`bt_<stem>.toml` with `[multi_symbol.slots.config.memory]`
     stripped and `from_date = to_date = <date>`) in a temporary scratch
     directory outside `configs/` and runs `rustle_backtest_cmd` (`tt-replay`).
2. Windowing & multi-window stitch / join:
   - Each segment `i` is evaluated over its comparison window `[w_start_i, w_end_i]`
     (in `auto` mode, the intersection of Live_i and Backtest_i active windows,
     clipped so consecutive joined segments never overlap in time).
   - Within each segment, per-slot PnL deltas (`end - pre_window_baseline`) are
     computed for both Live and Backtest, preventing the cumulative-PnL trap.
   - Across joined segments, cumulative PnL curves and per-slot PnL/fills are
     stitched additively into one continuous Live line and one continuous
     Backtest line across the trading day.
3. Persistent dashboard reports filterable by date:
   - Saved in `pnl_reports.json` (or `settings.pnl_reports_file`) so reports
     appear directly inside Signal Deck, filterable by `date` (`YYYYMMDD` or
     `YYYY-MM-DD`).
"""

from __future__ import annotations

import copy
import json
import math
import re
import shlex
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .runs import _config_label, find_run, normalize_date_filter, ticktrader_run_date
from .sources.base import LogSourceAdapter, is_locked
from .sources.sealed import SealedDecoder

MEMORY_HEADER = re.compile(r"^\s*\[multi_symbol\.slots\.config\.memory\]\s*(#.*)?$")
ANY_HEADER = re.compile(r"^\s*\[")
COMMENTED_MEMORY_HEADER = re.compile(r"^\s*#\s*\[multi_symbol\.slots\.config\.memory\]")
COMMENTED_HEADER = re.compile(r"^\s*#\s*\[")
CLOCK_RE = re.compile(r"^\d{2}:\d{2}:\d{2}(\.\d+)?$")


def to_seconds(ts: str) -> float:
    """'HH:MM:SS.mmm' -> seconds since midnight."""
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def fmt_clock(sec: float) -> str:
    total = int(round(sec))
    h = (total // 3600) % 24
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def strip_memory(lines: list[str]) -> list[str]:
    """Remove `[multi_symbol.slots.config.memory]` blocks and commented copies."""
    out: list[str] = []
    skipping = False
    commented = False
    for line in lines:
        if MEMORY_HEADER.match(line):
            skipping, commented = True, False
            continue
        if COMMENTED_MEMORY_HEADER.match(line):
            skipping, commented = True, True
            continue
        if skipping and commented:
            if not line.lstrip().startswith("#") or COMMENTED_HEADER.match(line):
                skipping = False
        elif skipping and ANY_HEADER.match(line):
            skipping = False
        if not skipping:
            out.append(line)
    return out


def pin_top_level(lines: list[str], key: str, value: str) -> list[str]:
    """Pin or insert a top-level TOML string key before the first `[table]` header."""
    first_table = next((i for i, line in enumerate(lines) if ANY_HEADER.match(line)), len(lines))
    pat = re.compile(rf"^{re.escape(key)}\s*=")
    for i in range(first_table):
        if pat.match(lines[i]):
            lines[i] = f'{key} = "{value}"\n'
            return lines
    return lines[:first_table] + [f'{key} = "{value}"\n'] + lines[first_table:]


def normalized_slots(doc: dict) -> list[dict]:
    """Return deep-copied `multi_symbol.slots` with `config.memory` removed."""
    slots = copy.deepcopy(doc.get("multi_symbol", {}).get("slots", []))
    for slot in slots:
        cfg = slot.get("config")
        if isinstance(cfg, dict):
            cfg.pop("memory", None)
    return slots


def make_throwaway_backtest_config(
    *,
    source_config: Path,
    run_date: str,
    data_dir: Path,
    out_dir: Path,
    rustle_cwd: Path | None = None,
) -> Path:
    """Create a checkpoint-free `bt_<stem>.toml` in `out_dir` (never under `configs/`)."""
    if not source_config.is_file():
        raise FileNotFoundError(f"Live config not found: {source_config}")
    if not re.fullmatch(r"\d{8}", run_date):
        raise ValueError(f"run_date must be YYYYMMDD (got {run_date!r})")

    out_dir_resolved = out_dir.resolve()
    if rustle_cwd is not None:
        configs_dir = (rustle_cwd / "configs").resolve()
        if out_dir_resolved == configs_dir or configs_dir in out_dir_resolved.parents:
            raise ValueError(f"Refusing to write throwaway backtest config inside {configs_dir}")

    src_text = source_config.read_text(encoding="utf-8")
    lines = strip_memory(src_text.splitlines(keepends=True))
    data_dir_str = str(data_dir.resolve())
    for key, value in (("data_dir", data_dir_str), ("from_date", run_date), ("to_date", run_date)):
        lines = pin_top_level(lines, key, value)
    text = "".join(lines)

    orig = tomllib.loads(src_text)
    new = tomllib.loads(text)
    o_slots = orig.get("multi_symbol", {}).get("slots", [])
    n_slots = new.get("multi_symbol", {}).get("slots", [])
    if len(o_slots) != len(n_slots):
        raise ValueError(f"Slot count changed ({len(o_slots)} -> {len(n_slots)})")
    for orig_slot, new_slot in zip(o_slots, n_slots):
        orig_copy = copy.deepcopy(orig_slot)
        if isinstance(orig_copy.get("config"), dict):
            orig_copy["config"].pop("memory", None)
        if orig_copy != new_slot:
            raise ValueError(f"Slot {orig_copy.get('slot_label')!r} changed beyond memory")
        if isinstance(new_slot.get("config"), dict) and "memory" in new_slot["config"]:
            raise ValueError(f"memory survived in slot {new_slot.get('slot_label')!r}")
    leftover = re.search(r"^.*(config\.memory|checkpoint_key).*$", text, re.M)
    if leftover:
        raise ValueError(f"Checkpoint section survived: {leftover.group(0)!r}")

    out_dir_resolved.mkdir(parents=True, exist_ok=True)
    stem = (
        source_config.stem.removeprefix("live_")
        .removeprefix("shadow_")
        .removeprefix("bt_")
        .removeprefix("backtest_")
    )
    generated = out_dir_resolved / f"bt_{stem}.toml"
    generated.write_text(text, encoding="utf-8")
    return generated


def check_configs_slots_identical(configs: list[Path]) -> tuple[bool, list[str]]:
    """Return `(identical, differences)` across 1..N config files, ignoring `config.memory`."""
    valid_paths = [p for p in configs if p is not None and p.is_file()]
    if not valid_paths:
        return True, []
    try:
        base_doc = tomllib.loads(valid_paths[0].read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return False, [f"Could not parse {valid_paths[0].name}: {exc}"]

    base_slots = normalized_slots(base_doc)
    if not base_slots:
        return False, [f"{valid_paths[0].name} defines no [[multi_symbol.slots]]"]

    diffs: list[str] = []
    for other_path in valid_paths[1:]:
        try:
            other_doc = tomllib.loads(other_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            diffs.append(f"Could not parse {other_path.name}: {exc}")
            continue
        other_slots = normalized_slots(other_doc)
        if len(base_slots) != len(other_slots):
            diffs.append(
                f"Slot count differs between {valid_paths[0].name} ({len(base_slots)}) "
                f"and {other_path.name} ({len(other_slots)})"
            )
            continue
        if base_slots != other_slots:
            diffs.append(f"Slot parameters differ between {valid_paths[0].name} and {other_path.name}")
    return len(diffs) == 0, diffs


_TS_ACTION_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)".*?"action"\s*:\s*"([^"]+)"')


def read_trade_log_fills(
    log_path: Path,
) -> tuple[list[tuple[str, str, float]], tuple[str, str]]:
    """Read `(fills, active_window)` from a plaintext or `#SIGNAL-DECK-ENC-V1` sealed
    rustle `trade_log.jsonl`.

    `fills` is a list of `(slot_id, timestamp_str, cumulative_pnl)` for `action == "FILLED"`.
    `active_window` is `(first_timestamp, last_timestamp)` across any order-action row.

    Streams line-by-line rather than reading the entire file into memory at once,
    and avoids `json.loads` on the 99% non-FILLED rows (`OPEN`/`REPLACED`/`CANCELLED`)
    by extracting `timestamp` + `action` via a compiled byte regex, only calling
    `json.loads` when `b'"FILLED"'` is present.
    """
    if not log_path.is_file():
        raise FileNotFoundError(f"trade_log.jsonl not found at {log_path}")
    if is_locked(log_path):
        raise PermissionError(
            f"{log_path} is encrypted (#SIGNAL-DECK-ENC-V1) and cannot be decrypted "
            "(check SIGNAL_DECK_LOG_IDENTITY)"
        )

    decoder = SealedDecoder()
    fills: list[tuple[str, str, float]] = []
    first: str | None = None
    last: str | None = None

    with log_path.open("rb") as f:
        first_line = f.readline()
        if not first_line:
            raise ValueError(f"Empty log file: {log_path}")
        encrypted = first_line.startswith(LogSourceAdapter.MAGIC_HEADER)

        def _process_raw(raw_line: bytes) -> None:
            nonlocal first, last
            raw_stripped = raw_line.rstrip(b"\r\n")
            if not raw_stripped:
                return
            decoded = decoder(raw_stripped, None, encrypted)
            if not decoded:
                return
            if b'"FILLED"' in decoded:
                d = json.loads(decoded)
                action = d.get("action")
                if action and action not in ("MARK", "OPEN_MARK"):
                    ts = str(d["timestamp"])
                    if first is None or ts < first:
                        first = ts
                    if last is None or ts > last:
                        last = ts
                if action == "FILLED":
                    fills.append((str(d["slot_id"]), str(d["timestamp"]), float(d["pnl"])))
            else:
                m = _TS_ACTION_RE.search(decoded)
                if m is not None:
                    act_bytes = m.group(2)
                    if act_bytes not in (b"MARK", b"OPEN_MARK"):
                        ts = m.group(1).decode("ascii", errors="replace")
                        if first is None or ts < first:
                            first = ts
                        if last is None or ts > last:
                            last = ts

        if not encrypted:
            _process_raw(first_line)
        for line in f:
            _process_raw(line)

    if not fills or first is None or last is None:
        raise ValueError(f"No FILLED events found in {log_path}")
    return fills, (first, last)


def own_window(fills: list[tuple[str, str, float]]) -> tuple[str, str]:
    timestamps = [ts for _, ts, _ in fills]
    return min(timestamps), max(timestamps)


def window_deltas(
    fills: list[tuple[str, str, float]], start: str, end: str
) -> dict[str, dict[str, float | int]]:
    """Per-slot PnL delta (`end - pre_window_baseline`) and fill count in `[start, end]`."""
    last_before: dict[str, float] = {}
    last_through_end: dict[str, float] = {}
    fills_in_window: dict[str, int] = {}
    for slot, ts, pnl in fills:
        if ts < start:
            last_before[slot] = pnl
        if ts <= end:
            last_through_end[slot] = pnl
        if start <= ts <= end:
            fills_in_window[slot] = fills_in_window.get(slot, 0) + 1

    slots = sorted(set(last_through_end) | set(fills_in_window))
    per_slot: dict[str, dict[str, float | int]] = {}
    for slot in slots:
        base = last_before.get(slot, 0.0)
        end_val = last_through_end.get(slot, base)
        per_slot[slot] = {
            "pnl": round(end_val - base, 4),
            "fills": fills_in_window.get(slot, 0),
        }
    return per_slot


def win_loss_deltas(fills: list[tuple[str, str, float]], start: str, end: str) -> list[float]:
    """Per-fill realized deltas within `[start, end]`, matching `window_deltas` baselines."""
    last: dict[str, float] = {}
    deltas: list[float] = []
    for slot, ts, pnl in fills:
        prev = last.get(slot, 0.0)
        if start <= ts <= end:
            deltas.append(pnl - prev)
        last[slot] = pnl
    return deltas


def segment_chart_points(
    fills: list[tuple[str, str, float]],
    start: str,
    end: str,
    pnl_offset: float = 0.0,
) -> list[dict[str, float | str]]:
    """Chronological `{sec, clock, pnl}` points within `[start, end]`, shifted by `pnl_offset`."""
    baseline: dict[str, float] = {}
    for slot, ts, pnl in fills:
        if ts < start:
            baseline[slot] = pnl
    current = dict(baseline)
    in_window = sorted((ts, slot, pnl) for slot, ts, pnl in fills if start <= ts <= end)
    series: list[dict[str, float | str]] = [
        {"sec": round(to_seconds(start), 3), "clock": start[:8], "pnl": round(pnl_offset, 4)}
    ]
    for ts, slot, pnl in in_window:
        current[slot] = pnl
        seg_total = sum(current[s] - baseline.get(s, 0.0) for s in current)
        series.append(
            {
                "sec": round(to_seconds(ts), 3),
                "clock": ts[:8],
                "pnl": round(pnl_offset + seg_total, 4),
            }
        )
    end_pnl = series[-1]["pnl"] if series else round(pnl_offset, 4)
    if not series or float(series[-1]["sec"]) < round(to_seconds(end), 3):
        series.append({"sec": round(to_seconds(end), 3), "clock": end[:8], "pnl": end_pnl})
    return series


def summarize_side(
    per_slot: dict[str, dict[str, float | int]],
    deltas: list[float],
    total_pnl: float,
) -> dict[str, float | int]:
    wins = [d for d in deltas if d > 0]
    losses = [d for d in deltas if d < 0]
    total_fills = sum(int(s["fills"]) for s in per_slot.values())
    out: dict[str, float | int] = {
        "fills": total_fills,
        "pnl": round(total_pnl, 4),
        "wins": len(wins),
        "losses": len(losses),
        "avg_win": round(sum(wins) / len(wins), 4) if wins else 0.0,
        "max_win": round(max(wins), 4) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else 0.0,
        "max_loss": round(min(losses), 4) if losses else 0.0,
    }
    return out


def parse_segment_window(
    spec: str,
    fills_live: list[tuple[str, str, float]],
    fills_bt: list[tuple[str, str, float]],
    active_live: tuple[str, str],
    active_bt: tuple[str, str],
) -> tuple[str, str]:
    if spec == "full":
        sl, el = own_window(fills_live)
        sb, eb = own_window(fills_bt)
        return min(sl, sb), max(el, eb)
    if spec == "auto":
        (sl, el), (sb, eb) = active_live, active_bt
        start, end = max(sl, sb), min(el, eb)
        if start > end:
            raise ValueError(f"Live ({sl}..{el}) and Backtest ({sb}..{eb}) windows do not overlap")
        return start, end
    if "-" not in spec:
        raise ValueError(f"window must be auto, full, or HH:MM:SS-HH:MM:SS (got {spec!r})")
    start, end = spec.split("-", 1)
    if not CLOCK_RE.match(start) or not CLOCK_RE.match(end):
        raise ValueError(f"window bounds must be HH:MM:SS[.fff] (got {spec!r})")
    if "." not in end:
        end = end + ".999999"
    if start > end:
        raise ValueError(f"window start ({start}) is after end ({end})")
    return start, end


def draft_findings(
    *,
    label_live: str,
    label_bt: str,
    summary_live: dict[str, float | int],
    summary_bt: dict[str, float | int],
    slots: dict[str, dict[str, float | int]] | None,
    segments: list[dict[str, Any]],
) -> list[str]:
    """Generate data-grounded analytical paragraphs from the comparison metrics."""
    paragraphs: list[str] = []
    pnl_live = float(summary_live["pnl"])
    pnl_bt = float(summary_bt["pnl"])
    gap = round(pnl_live - pnl_bt, 4)
    fills_live = int(summary_live["fills"])
    fills_bt = int(summary_bt["fills"])
    fill_diff = fills_live - fills_bt
    fill_pct = ((fills_live - fills_bt) / fills_bt * 100.0) if fills_bt > 0 else 0.0

    avg_win_live = float(summary_live.get("avg_win", 0.0))
    avg_win_bt = float(summary_bt.get("avg_win", 0.0))
    avg_loss_live = abs(float(summary_live.get("avg_loss", 0.0)))
    avg_loss_bt = abs(float(summary_bt.get("avg_loss", 0.0)))

    seg_intro = (
        f"Across {len(segments)} joined session windows"
        if len(segments) > 1
        else f"Over window {segments[0]['window_start'][:8]}..{segments[0]['window_end'][:8]}"
    )

    p1 = (
        f"{seg_intro}, Live ({label_live}) realized {pnl_live:+.2f} across {fills_live} fills "
        f"versus Backtest ({label_bt}) at {pnl_bt:+.2f} across {fills_bt} fills "
        f"(Live − Backtest gap: {gap:+.2f}, fill count delta: {fill_diff:+d} / {fill_pct:+.1f}%)."
    )
    if avg_win_bt > 0 or avg_loss_bt > 0:
        loss_inflation = ((avg_loss_live - avg_loss_bt) / avg_loss_bt * 100.0) if avg_loss_bt > 0 else 0.0
        win_diff_pct = ((avg_win_live - avg_win_bt) / avg_win_bt * 100.0) if avg_win_bt > 0 else 0.0
        p1 += (
            f" Average winning fill is {avg_win_live:.3f} live vs {avg_win_bt:.3f} backtest ({win_diff_pct:+.1f}%), "
            f"while average losing fill magnitude is {avg_loss_live:.3f} live vs {avg_loss_bt:.3f} backtest "
            f"({loss_inflation:+.1f}%)."
        )
    paragraphs.append(p1)

    if len(segments) > 1:
        seg_notes = [
            f"{s['config_name']} ({s['window_start'][:8]}..{s['window_end'][:8]}): "
            f"Live {s['pnl_live']:+.2f} vs BT {s['pnl_bt']:+.2f} (gap {s['gap_live_minus_bt']:+.2f})"
            for s in segments
        ]
        paragraphs.append("Per-window breakdown: " + " · ".join(seg_notes) + ".")

    if slots:
        ranked = sorted(slots.items(), key=lambda kv: float(kv[1]["gap_live_minus_bt"]))
        worst = [item for item in ranked[:3] if float(item[1]["gap_live_minus_bt"]) < -0.05]
        best = [item for item in reversed(ranked) if float(item[1]["gap_live_minus_bt"]) > 0.05][:2]
        parts: list[str] = []
        if worst:
            worst_str = ", ".join(f"{name} ({float(row['gap_live_minus_bt']):+.2f})" for name, row in worst)
            parts.append(f"Underperformance concentrates in {worst_str}")
        if best:
            best_str = ", ".join(f"{name} ({float(row['gap_live_minus_bt']):+.2f})" for name, row in best)
            parts.append(f"Live outperformed Backtest on {best_str}")
        if parts:
            paragraphs.append(". ".join(parts) + ".")

    return paragraphs


@dataclass
class PnLComparisonReport:
    report_id: str
    date: str  # YYYYMMDD
    title: str
    status: str  # "running" | "succeeded" | "failed"
    created_at: float
    ended_at: float | None = None
    window_spec: str = "auto"
    run_ids: list[str] = field(default_factory=list)
    config_names: list[str] = field(default_factory=list)
    symbol: str | None = None
    identical_slots: bool = False
    slot_differences: list[str] = field(default_factory=list)
    segments: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    chart: dict[str, list[dict[str, float | str]]] = field(default_factory=dict)
    slots: dict[str, dict[str, float | int]] | None = None
    snapshots: list[dict[str, float | str]] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str | None = None


class PnLReportManager:
    def __init__(
        self,
        *,
        reports_file: Path,
        rustle_root: Path | None,
        rustle_cwd: Path | None,
        rustle_backtest_cmd: str | None = None,
        ticktrader_cwd: Path | None = None,
    ) -> None:
        self._reports_file = reports_file
        self._rustle_root = rustle_root
        self._rustle_cwd = rustle_cwd
        self._rustle_backtest_cmd = rustle_backtest_cmd
        self._ticktrader_cwd = ticktrader_cwd
        self._lock = threading.Lock()
        self._reports: dict[str, PnLComparisonReport] = self._load_from_disk()

    def _load_from_disk(self) -> dict[str, PnLComparisonReport]:
        if not self._reports_file.is_file():
            return {}
        try:
            raw = json.loads(self._reports_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, list):
            return {}
        loaded: dict[str, PnLComparisonReport] = {}
        for item in raw:
            if isinstance(item, dict) and "report_id" in item:
                try:
                    loaded[item["report_id"]] = PnLComparisonReport(**item)
                except TypeError:
                    continue
        return loaded

    def _save_to_disk(self) -> None:
        self._reports_file.parent.mkdir(parents=True, exist_ok=True)
        ordered = sorted(self._reports.values(), key=lambda r: r.created_at, reverse=True)
        self._reports_file.write_text(
            json.dumps([asdict(r) for r in ordered], indent=2),
            encoding="utf-8",
        )

    def list_reports(self, *, date: str | None = None) -> list[dict[str, Any]]:
        target_date = normalize_date_filter(date)
        with self._lock:
            items = list(self._reports.values())
        if target_date is not None:
            items = [r for r in items if r.date == target_date]
        items.sort(key=lambda r: r.created_at, reverse=True)
        return [asdict(r) for r in items]

    def get_report(self, report_id: str) -> dict[str, Any] | None:
        with self._lock:
            rep = self._reports.get(report_id)
            return asdict(rep) if rep is not None else None

    def delete_report(self, report_id: str) -> bool:
        with self._lock:
            if report_id not in self._reports:
                return False
            del self._reports[report_id]
            self._save_to_disk()
            return True

    def create_report(
        self,
        *,
        run_ids: list[str],
        window: str = "auto",
        date: str | None = None,
        run_async: bool = True,
    ) -> dict[str, Any]:
        if not run_ids:
            raise ValueError("At least one rustle run_id is required")
        if self._rustle_root is None:
            raise RuntimeError("SIGNAL_DECK_RUSTLE_RUNS_DIR is not configured")

        resolved_runs: list[tuple[str, Path, dict, str, str]] = []
        for rid in run_ids:
            found = find_run(self._rustle_root, None, "rustle", rid, cwd=self._rustle_cwd)
            if found is None:
                raise LookupError(f"Rustle run not found: {rid}")
            run_dir, manifest = found
            cfg_name = _config_label(run_dir, self._rustle_root, manifest, "rustle") or rid
            r_date = ticktrader_run_date(run_dir, manifest)
            resolved_runs.append((rid, run_dir, manifest, cfg_name, r_date))

        report_date = normalize_date_filter(date) or resolved_runs[0][4]
        config_names = [c for _, _, _, c, _ in resolved_runs]
        title = (
            f"{' + '.join(config_names)} · Live vs Backtest ({len(config_names)} joined windows)"
            if len(config_names) > 1
            else f"{config_names[0]} · Live vs Backtest"
        )

        report = PnLComparisonReport(
            report_id=f"rep-{uuid.uuid4().hex[:10]}",
            date=report_date,
            title=title,
            status="running",
            created_at=time.time(),
            window_spec=window or "auto",
            run_ids=list(run_ids),
            config_names=config_names,
        )

        with self._lock:
            self._reports[report.report_id] = report
            self._save_to_disk()

        if run_async:
            thread = threading.Thread(
                target=self._execute_report,
                args=(report, resolved_runs),
                daemon=True,
            )
            thread.start()
        else:
            self._execute_report(report, resolved_runs)

        with self._lock:
            return asdict(report)

    def _resolve_config_file(self, config_name: str, manifest: dict) -> Path | None:
        if manifest.get("config_path"):
            p = Path(manifest["config_path"])
            if p.is_file():
                return p
        if self._rustle_cwd is None:
            return None
        stem = (
            config_name.removeprefix("live_")
            .removeprefix("shadow_")
            .removeprefix("bt_")
            .removeprefix("backtest_")
        )
        for candidate in (
            self._rustle_cwd / "configs" / "prod" / f"{stem}.toml",
            self._rustle_cwd / "configs" / f"{stem}.toml",
        ):
            if candidate.is_file():
                return candidate
        return None

    def _resolve_or_replay_backtest_log(
        self,
        *,
        config_name: str,
        run_date: str,
        run_dir: Path,
        manifest: dict,
        notes: list[str],
    ) -> Path:
        assert self._rustle_root is not None
        stem = (
            config_name.removeprefix("live_")
            .removeprefix("shadow_")
            .removeprefix("bt_")
            .removeprefix("backtest_")
        )

        # Check existing backtest log directories first (prefer _fwd EOD forward
        # replays over stale throwaway bt_ replays if both exist).
        candidates = [
            self._rustle_root / f"{stem}_fwd" / run_date / "trade_log.jsonl",
            self._rustle_root / f"bt_{stem}" / run_date / "trade_log.jsonl",
            self._rustle_root / stem / run_date / "trade_log.jsonl",
            self._rustle_root / f"backtest_{stem}" / run_date / "trade_log.jsonl",
        ]
        # If the user selected a backtest run directly, check if a live counterpart exists
        for cand in candidates:
            if cand.is_file() and cand.resolve() != (run_dir / "trade_log.jsonl").resolve():
                return cand

        # Not found on disk -> generate throwaway config and run tt-replay
        src_cfg = self._resolve_config_file(stem, manifest)
        if src_cfg is None:
            raise FileNotFoundError(
                f"No existing backtest log at logs/{stem}_fwd/{run_date}/trade_log.jsonl "
                f"or logs/bt_{stem}/{run_date}/trade_log.jsonl "
                f"and could not find source config configs/prod/{stem}.toml to replay"
            )
        if not self._rustle_backtest_cmd or self._rustle_cwd is None:
            raise RuntimeError(
                f"Backtest log logs/{stem}_fwd/{run_date}/trade_log.jsonl or "
                f"logs/bt_{stem}/{run_date}/trade_log.jsonl does not exist yet, "
                "and SIGNAL_DECK_RUSTLE_BACKTEST_CMD / SIGNAL_DECK_RUSTLE_CWD is not configured to replay it"
            )

        # Replay against the data the live run read: its own `data_dir`
        # (relative paths resolve against rustle's cwd, where tt-replay runs).
        # Only configs without one fall back to TickTrader-para's shared tree.
        cfg_data_dir = tomllib.loads(src_cfg.read_text(encoding="utf-8")).get("data_dir")
        if isinstance(cfg_data_dir, str) and cfg_data_dir:
            data_dir = self._rustle_cwd / cfg_data_dir  # absolute cfg path wins in `/`
        else:
            data_dir = (
                self._ticktrader_cwd / "data"
                if self._ticktrader_cwd is not None
                else Path.home() / "Documents" / "TickTrader-para" / "data"
            )
        with tempfile.TemporaryDirectory(prefix=f"sd_bt_{stem}_") as tmp_dir:
            gen_cfg = make_throwaway_backtest_config(
                source_config=src_cfg,
                run_date=run_date,
                data_dir=data_dir,
                out_dir=Path(tmp_dir),
                rustle_cwd=self._rustle_cwd,
            )
            argv = shlex.split(self._rustle_backtest_cmd) + [str(gen_cfg)]
            proc = subprocess.run(
                argv,
                cwd=self._rustle_cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
                raise RuntimeError(f"tt-replay failed for {gen_cfg.name}: {err}")

        expected = self._rustle_root / f"bt_{stem}" / run_date / "trade_log.jsonl"
        if not expected.is_file():
            raise FileNotFoundError(f"tt-replay finished, but {expected} was not produced")
        notes.append(f"Generated checkpoint-free backtest replay for {stem} on {run_date}.")
        return expected

    def _execute_report(
        self,
        report: PnLComparisonReport,
        resolved_runs: list[tuple[str, Path, dict, str, str]],
    ) -> None:
        try:
            notes: list[str] = []
            raw_segments: list[dict[str, Any]] = []
            config_paths: list[Path] = []
            symbol: str | None = None

            for rid, run_dir, manifest, cfg_name, r_date in resolved_runs:
                live_log = run_dir / "trade_log.jsonl"
                bt_log = self._resolve_or_replay_backtest_log(
                    config_name=cfg_name,
                    run_date=r_date,
                    run_dir=run_dir,
                    manifest=manifest,
                    notes=notes,
                )
                cfg_path = self._resolve_config_file(cfg_name, manifest)
                if cfg_path is not None:
                    config_paths.append(cfg_path)
                    if symbol is None:
                        try:
                            doc = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                            syms = doc.get("multi_symbol", {}).get("symbols", [])
                            if syms and isinstance(syms[0], str):
                                symbol = syms[0]
                        except (OSError, tomllib.TOMLDecodeError):
                            pass

                fills_live, active_live = read_trade_log_fills(live_log)
                fills_bt, active_bt = read_trade_log_fills(bt_log)
                w_start, w_end = parse_segment_window(
                    report.window_spec,
                    fills_live,
                    fills_bt,
                    active_live,
                    active_bt,
                )
                bt_label = (
                    bt_log.parent.parent.name
                    if bt_log.parent.parent != self._rustle_root
                    else bt_log.parent.name
                )
                raw_segments.append(
                    {
                        "run_id": rid,
                        "config_name": cfg_name,
                        "bt_label": bt_label,
                        "date": r_date,
                        "live_log": str(live_log),
                        "bt_log": str(bt_log),
                        "fills_live": fills_live,
                        "fills_bt": fills_bt,
                        "active_live": active_live,
                        "active_bt": active_bt,
                        "window_start": w_start,
                        "window_end": w_end,
                    }
                )

            # Sort segments chronologically by their window_start
            raw_segments.sort(key=lambda s: s["window_start"])

            # Ensure consecutive joined segments never overlap in clock time
            for idx in range(1, len(raw_segments)):
                prev_end = raw_segments[idx - 1]["window_end"]
                cur_start = raw_segments[idx]["window_start"]
                if cur_start < prev_end:
                    notes.append(
                        f"Segment {raw_segments[idx]['config_name']} start ({cur_start[:8]}) "
                        f"clipped to previous segment end ({prev_end[:8]}) to avoid overlap."
                    )
                    raw_segments[idx]["window_start"] = prev_end

            identical_slots, slot_diffs = check_configs_slots_identical(config_paths)
            if not identical_slots and slot_diffs:
                notes.append("Per-slot table omitted because configs differ: " + "; ".join(slot_diffs))

            cum_pnl_live = 0.0
            cum_pnl_bt = 0.0
            stitched_live_chart: list[dict[str, float | str]] = []
            stitched_bt_chart: list[dict[str, float | str]] = []
            all_deltas_live: list[float] = []
            all_deltas_bt: list[float] = []
            combined_slots_live: dict[str, dict[str, float | int]] = {}
            combined_slots_bt: dict[str, dict[str, float | int]] = {}
            segment_summaries: list[dict[str, Any]] = []

            for seg in raw_segments:
                w_start = seg["window_start"]
                w_end = seg["window_end"]
                fills_live = seg["fills_live"]
                fills_bt = seg["fills_bt"]

                per_slot_live = window_deltas(fills_live, w_start, w_end)
                per_slot_bt = window_deltas(fills_bt, w_start, w_end)
                deltas_live = win_loss_deltas(fills_live, w_start, w_end)
                deltas_bt = win_loss_deltas(fills_bt, w_start, w_end)

                seg_pnl_live = round(sum(float(s["pnl"]) for s in per_slot_live.values()), 4)
                seg_pnl_bt = round(sum(float(s["pnl"]) for s in per_slot_bt.values()), 4)
                seg_fills_live = sum(int(s["fills"]) for s in per_slot_live.values())
                seg_fills_bt = sum(int(s["fills"]) for s in per_slot_bt.values())

                pts_live = segment_chart_points(fills_live, w_start, w_end, pnl_offset=cum_pnl_live)
                pts_bt = segment_chart_points(fills_bt, w_start, w_end, pnl_offset=cum_pnl_bt)
                stitched_live_chart.extend(pts_live)
                stitched_bt_chart.extend(pts_bt)

                cum_pnl_live = round(cum_pnl_live + seg_pnl_live, 4)
                cum_pnl_bt = round(cum_pnl_bt + seg_pnl_bt, 4)
                all_deltas_live.extend(deltas_live)
                all_deltas_bt.extend(deltas_bt)

                for slot, vals in per_slot_live.items():
                    cur = combined_slots_live.setdefault(slot, {"pnl": 0.0, "fills": 0})
                    cur["pnl"] = round(float(cur["pnl"]) + float(vals["pnl"]), 4)
                    cur["fills"] = int(cur["fills"]) + int(vals["fills"])

                for slot, vals in per_slot_bt.items():
                    cur = combined_slots_bt.setdefault(slot, {"pnl": 0.0, "fills": 0})
                    cur["pnl"] = round(float(cur["pnl"]) + float(vals["pnl"]), 4)
                    cur["fills"] = int(cur["fills"]) + int(vals["fills"])

                segment_summaries.append(
                    {
                        "run_id": seg["run_id"],
                        "config_name": seg["config_name"],
                        "date": seg["date"],
                        "window_start": w_start,
                        "window_end": w_end,
                        "start_sec": round(to_seconds(w_start), 3),
                        "end_sec": round(to_seconds(w_end), 3),
                        "fills_live": seg_fills_live,
                        "pnl_live": seg_pnl_live,
                        "fills_bt": seg_fills_bt,
                        "pnl_bt": seg_pnl_bt,
                        "gap_live_minus_bt": round(seg_pnl_live - seg_pnl_bt, 4),
                    }
                )

            summary_live = summarize_side(combined_slots_live, all_deltas_live, cum_pnl_live)
            summary_bt = summarize_side(combined_slots_bt, all_deltas_bt, cum_pnl_bt)

            slots_table: dict[str, dict[str, float | int]] | None = None
            if identical_slots:
                all_slot_names = sorted(set(combined_slots_live) | set(combined_slots_bt))
                slots_table = {}
                for slot in all_slot_names:
                    sl = combined_slots_live.get(slot, {"pnl": 0.0, "fills": 0})
                    sb = combined_slots_bt.get(slot, {"pnl": 0.0, "fills": 0})
                    slots_table[slot] = {
                        "fills_live": int(sl["fills"]),
                        "pnl_live": round(float(sl["pnl"]), 4),
                        "fills_bt": int(sb["fills"]),
                        "pnl_bt": round(float(sb["pnl"]), 4),
                        "gap_live_minus_bt": round(float(sl["pnl"]) - float(sb["pnl"]), 4),
                    }

            # Build 2-minute snapshots across the overall span
            overall_start_sec = float(segment_summaries[0]["start_sec"])
            overall_end_sec = float(segment_summaries[-1]["end_sec"])
            dur = max(overall_end_sec - overall_start_sec, 1.0)
            snap_step = 120.0 if dur >= 120.0 else max(round(dur / 6.0, 1), 1.0)

            def _lookup_at(points: list[dict[str, float | str]], sec: float) -> float:
                val = 0.0
                for pt in points:
                    if float(pt["sec"]) <= sec + 1e-6:
                        val = float(pt["pnl"])
                    else:
                        break
                return val

            snapshots: list[dict[str, float | str]] = []
            t_cur = overall_start_sec
            while t_cur < overall_end_sec:
                vl = _lookup_at(stitched_live_chart, t_cur)
                vb = _lookup_at(stitched_bt_chart, t_cur)
                snapshots.append(
                    {
                        "sec": round(t_cur, 1),
                        "clock": fmt_clock(t_cur),
                        "pnl_live": round(vl, 4),
                        "pnl_bt": round(vb, 4),
                        "gap_live_minus_bt": round(vl - vb, 4),
                    }
                )
                t_cur += snap_step
            vl_end = _lookup_at(stitched_live_chart, overall_end_sec)
            vb_end = _lookup_at(stitched_bt_chart, overall_end_sec)
            snapshots.append(
                {
                    "sec": round(overall_end_sec, 1),
                    "clock": fmt_clock(overall_end_sec),
                    "pnl_live": round(vl_end, 4),
                    "pnl_bt": round(vb_end, 4),
                    "gap_live_minus_bt": round(vl_end - vb_end, 4),
                }
            )

            label_live = " + ".join(
                s["config_name"] if s["config_name"].startswith(("live_", "shadow_")) else f"live_{s['config_name']}"
                for s in segment_summaries
            )
            label_bt = " + ".join(s["bt_label"] for s in raw_segments)
            findings = draft_findings(
                label_live=label_live,
                label_bt=label_bt,
                summary_live=summary_live,
                summary_bt=summary_bt,
                slots=slots_table,
                segments=segment_summaries,
            )

            with self._lock:
                report.symbol = symbol
                report.identical_slots = identical_slots
                report.slot_differences = slot_diffs
                report.segments = segment_summaries
                report.summary = {
                    "label_live": label_live,
                    "label_bt": label_bt,
                    "live": summary_live,
                    "bt": summary_bt,
                    "gap_live_minus_bt": round(cum_pnl_live - cum_pnl_bt, 4),
                    "start_clock": segment_summaries[0]["window_start"][:8],
                    "end_clock": segment_summaries[-1]["window_end"][:8],
                    "duration_sec": round(overall_end_sec - overall_start_sec, 1),
                }
                report.chart = {
                    "live": stitched_live_chart,
                    "bt": stitched_bt_chart,
                }
                report.slots = slots_table
                report.snapshots = snapshots
                report.findings = findings
                report.notes = notes
                report.status = "succeeded"
                report.ended_at = time.time()
                self._save_to_disk()
        except Exception as exc:
            with self._lock:
                report.status = "failed"
                report.error = str(exc)
                report.ended_at = time.time()
                self._save_to_disk()
