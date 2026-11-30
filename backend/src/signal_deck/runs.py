"""Run discovery for the unified run list.

Scans a root directory per project for run subdirectories. Each run
subdirectory carries a small `run.json` manifest (run_id, run_type, state,
started_at, ended_at, ...) alongside that project's log files.

ponytail: the manifest schema is trusted, not validated against a formal
contract. #9's process-start registry (`process_control.py`) writes and
updates it directly. Malformed/incomplete manifests are skipped rather than
raising, so one bad run (e.g. caught mid-write) can't take down the rest of
the list.

Alongside that, `iter_runs` also picks up runs the dashboard never launched
itself: a directory with a trade log but no `run.json` (an operator ran
rustle/ticktrader by hand). Those get a synthesized stand-in manifest so
every other consumer (discovery, `find_run`, live-tracking) keeps working
against one shape.
"""

from __future__ import annotations

import json
import re
import time
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from .process_control import is_pid_alive
from .sources.base import PnL, is_locked
from .sources.rustle import RustleAdapter
from .sources.ticktrader import TickTraderOrdersAdapter, TickTraderTradeLogAdapter

MANIFEST_NAME = "run.json"
PID_FILE_NAME = "runner.pid"
_TRADE_LOG_NAMES = {"rustle": "trade_log.jsonl", "ticktrader": "trade_log.csv"}


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    project: str
    run_type: str
    status: str
    started_at: float
    ended_at: float | None
    pnl: float
    # Display label, `<config> · MMDD-HHMM` (see `run_name`); `run_id` stays the
    # stable key for URLs/streams.
    name: str = ""


def _status(*, run_type: str, state: str) -> str:
    return "backtest" if run_type == "backtest" else state


def _latest_pnl_total(pnl: list[PnL]) -> float:
    latest: dict[str, PnL] = {}
    for point in pnl:
        latest[point.slot] = point
    return sum(point.realized + point.unrealized for point in latest.values())


_REQUIRED_MANIFEST_FIELDS = ("run_id", "run_type", "state", "started_at")


def _load_manifest(run_dir: Path) -> dict | None:
    manifest_path = run_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict) or not all(f in manifest for f in _REQUIRED_MANIFEST_FIELDS):
        return None
    return manifest


def _run_dirs(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def iter_manifests(root: Path) -> list[tuple[Path, dict]]:
    """(run_dir, manifest) for every run directory under `root` with a valid
    manifest; malformed/missing manifests are skipped, not raised."""
    pairs = ((run_dir, _load_manifest(run_dir)) for run_dir in _run_dirs(root))
    return [(run_dir, manifest) for run_dir, manifest in pairs if manifest is not None]


def _read_runner_pid(run_dir: Path) -> int | None:
    pid_path = run_dir / PID_FILE_NAME
    if not pid_path.is_file():
        return None
    try:
        return int(pid_path.read_text().strip())
    except (OSError, ValueError):
        return None


def _manifestless_status(run_dir: Path) -> str:
    """`unknown` is a fourth status alongside live/stopped/crashed/backtest: a
    manifest-less run this process never launched has no exit code and no
    operator-stop record to tell "stopped" from "crashed" apart, so a dead (or
    never-recorded) PID reports `unknown` rather than guessing either."""
    pid = _read_runner_pid(run_dir)
    if pid is not None and is_pid_alive(pid):
        return "live"
    return "unknown"


def _find_manifestless_run_dirs(root: Path, log_name: str) -> list[Path]:
    """Depth-agnostic scan for directories holding `log_name` with no `run.json`
    sibling - rustle nests two levels deep (`<mode>_<config>/<date>/`), ticktrader
    one (`<prefix>-<timestamp>/`), so this walks until it finds a run rather than
    assuming a fixed depth. Descent stops the moment a run dir is identified -
    no nested runs-within-runs."""
    if not root.is_dir():
        return []
    found: list[Path] = []

    def _walk(current: Path) -> None:
        try:
            if (current / MANIFEST_NAME).is_file():
                return
            if (current / log_name).is_file():
                found.append(current)
                return
            children = sorted(p for p in current.iterdir() if p.is_dir())
        except PermissionError:
            # ponytail: skip dirs we can't read (e.g. root-owned build output
            # under a runs root) instead of taking down /api/runs.
            return
        for child in children:
            _walk(child)

    try:
        top = sorted(p for p in root.iterdir() if p.is_dir())
    except PermissionError:
        return []
    for child in top:
        _walk(child)
    return found


def _run_started_at(run_dir: Path) -> float:
    try:
        return run_dir.stat().st_ctime
    except OSError:
        return 0.0


_BACKTEST_STRATEGY_LOG_RE = re.compile(
    r"(?:ticktrader\.multi_symbol\.strategies\.([A-Za-z0-9_]+)|Starting ([A-Za-z0-9_]+) backtest)"
)


def _guess_ticktrader_backtest_config(run_dir: Path, cwd: Path) -> Path | None:
    """Resolve a manifest-less ticktrader backtest dir's source config when
    `run_dir` has no `config.toml` copy of its own (`backtest-<strategy>-<date>`
    or `backtest-multi-<date>`)."""
    stems: list[str] = []
    m = re.match(r"^backtest-(?!multi-)(.+)-\d{8}(?:-\d{8})?$", run_dir.name)
    if m:
        stems.append(m.group(1))
    backtest_log = run_dir / "backtest.log"
    if backtest_log.is_file():
        try:
            with backtest_log.open(errors="replace") as f:
                for _, line in zip(range(50), f):
                    match = _BACKTEST_STRATEGY_LOG_RE.search(line)
                    if match:
                        strategy = match.group(1) or match.group(2)
                        if strategy and strategy not in stems:
                            stems.append(strategy)
                        break
        except OSError:
            pass
    for stem in stems:
        for rel in (f"{stem}.toml", f"prod_config/{stem}.toml", f"test_config/{stem}.toml"):
            candidate = cwd / rel
            if candidate.is_file():
                return candidate
    return None


def _guess_rustle_config(run_dir: Path, root: Path, cwd: Path) -> Path | None:
    """Resolve a manifest-less rustle run dir back to its config TOML under
    `{cwd}/configs/` or `{cwd}/configs/prod/`, whether the parent folder is
    prefixed (`live_<stem>`, `shadow_<stem>`, `backtest_<stem>`, `bt_<stem>`) or bare (`<stem>`)."""
    folder = run_dir.parent.name if run_dir.parent != root else run_dir.name
    stripped = re.sub(r"^(live|shadow|backtest|bt)_", "", folder)
    for stem in dict.fromkeys((folder, stripped)):
        if not stem:
            continue
        for sub in ("configs", "configs/prod"):
            candidate = cwd / sub / f"{stem}.toml"
            if candidate.is_file():
                return candidate
    return None


def _synthesize_manifest(run_dir: Path, root: Path, *, project: str, cwd: Path | None = None) -> dict:
    run_id = str(run_dir.relative_to(root)).replace("/", "__")
    started_at = _run_started_at(run_dir)
    # ponytail: run_type is otherwise unknowable without a manifest -
    # dashboard-launched backtests always carry one (they go through
    # `--out`/StartRunRequest), so a manifest-less run defaults to "live".
    # ticktrader-para names a manually-run backtest's own session dir
    # `backtest-<strategy>-<date>` (never `runner.pid`-bearing like its
    # `ticktrader[-multi]-<date>-<time>` live sessions); rustle backtest dirs
    # use `bt_<config>`, `backtest_<config>`, or `<config>_fwd` (EOD forward
    # replays written by `bar_forward_report.py`), while `shadow_<config>` dirs
    # are paper-shadow runs (`run_type = "shadow"`).
    rustle_parent = run_dir.parent.name if run_dir.parent != root else run_dir.name
    is_shadow = project == "rustle" and rustle_parent.startswith("shadow_")
    is_backtest = (
        (project == "ticktrader" and run_dir.name.startswith("backtest-"))
        or (
            project == "rustle"
            and not is_shadow
            and not rustle_parent.startswith("live_")
            and (rustle_parent.startswith(("backtest_", "bt_")) or rustle_parent.endswith("_fwd"))
        )
    )
    run_type = "backtest" if is_backtest else "shadow" if is_shadow else "live"
    manifest = {
        "run_id": run_id,
        "run_type": run_type,
        "state": _manifestless_status(run_dir),
        "started_at": started_at,
        "ended_at": None,
    }
    # A manifest-less ticktrader session writes its own `config.toml` (and/or
    # `config_metadata.json`) into `run_dir`; backtest dirs without one fall
    # back to matching the strategy name in `cwd`.
    if project == "ticktrader":
        if (run_dir / "config.toml").is_file():
            manifest["config_path"] = str(run_dir / "config.toml")
        else:
            try:
                source = json.loads((run_dir / "config_metadata.json").read_text()).get("source_path")
            except (OSError, ValueError, AttributeError):
                source = None
            if isinstance(source, str) and source and Path(source).is_file():
                manifest["config_path"] = source
            elif cwd is not None:
                guessed = _guess_ticktrader_backtest_config(run_dir, cwd)
                if guessed is not None:
                    manifest["config_path"] = str(guessed)
    elif project == "rustle" and cwd is not None:
        guessed = _guess_rustle_config(run_dir, root, cwd)
        if guessed is not None:
            manifest["config_path"] = str(guessed)
    return manifest


def _start_of_today() -> float:
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))


_MAX_LIVE_AGE_SECONDS = 24 * 3600
_DATE_TOKEN_RE = re.compile(r"^\d{8}$")


def normalize_date_filter(date_str: str | None) -> str | None:
    """Normalize an optional `YYYY-MM-DD` or `YYYYMMDD` query string into `YYYYMMDD`."""
    if not date_str:
        return None
    cleaned = date_str.strip().replace("-", "")
    if not _DATE_TOKEN_RE.match(cleaned):
        raise ValueError(f"invalid date filter {date_str!r}; expected YYYY-MM-DD or YYYYMMDD")
    return cleaned


def run_effective_date(run_dir: Path, manifest: dict) -> str:
    """Best-effort `YYYYMMDD` date for a run: folder date token (`YYYYMMDD` in
    `run_dir.name`) if present for manifest-less runs, otherwise the manifest's
    `started_at` local calendar date."""
    return ticktrader_run_date(run_dir, manifest)


def _matches_date(run_dir: Path, log_path: Path, target_date: str) -> bool:
    """Whether a manifest-less run belongs to `target_date` (`YYYYMMDD`), checked
    cheaply via folder name or log mtime before any log parsing."""
    match = _FOLDER_WHEN_RE.search(run_dir.name)
    if match is not None:
        return match.group(1) == target_date
    try:
        mtime = log_path.stat().st_mtime
    except OSError:
        return False
    return datetime.fromtimestamp(mtime).strftime("%Y%m%d") == target_date


def _is_worth_tracking(run_dir: Path, log_path: Path, *, target_date: str | None = None) -> bool:
    """A manifest-less run only surfaces if it's from today (or `target_date`
    when filtering by a specific date), or it's under 24h old and still alive.

    A project's runs root can hold months of completed runs (production trade
    logs run tens to hundreds of MB each); without this filter every one of
    them would be discovered and have its PnL re-parsed from scratch on every
    `/api/runs` poll (~every 5s from the frontend) - fine for a handful of
    dashboard-launched runs, not for real production log volumes. This check
    is deliberately cheap (a stat + a pid check) so it never touches the
    expensive log-parsing path for a run it's about to skip anyway.

    The 24h cap on the "still alive" branch exists because `is_pid_alive` is
    just `os.kill(pid, 0)` - it can't tell a PID number that got reused by an
    unrelated process from the original one. Without a ceiling, a run whose
    `runner.pid` PID happens to get reused days later would resurrect as
    "live" forever.
    """
    if target_date is not None:
        return _matches_date(run_dir, log_path, target_date)
    try:
        if log_path.stat().st_mtime >= _start_of_today():
            return True
    except OSError:
        return False
    if time.time() - _run_started_at(run_dir) > _MAX_LIVE_AGE_SECONDS:
        return False
    return _manifestless_status(run_dir) == "live"


def iter_runs(
    root: Path,
    project: str,
    *,
    cwd: Path | None = None,
    target_date: str | None = None,
    include_all_dates: bool = False,
) -> list[tuple[Path, dict]]:
    """(run_dir, manifest) for every run under `root`: manifest-backed
    (`iter_manifests`) plus manifest-less ones discovered by trade-log presence -
    the latter filtered to today-or-still-live (or `target_date` when set, or
    unfiltered when `include_all_dates=True` for direct run-id lookup), see
    `_is_worth_tracking`.

    `cwd`, when given, is that project's independent-collector working
    directory - passed through to `_synthesize_manifest` for its
    manifest-less config_path guess (see there); omitted call sites just
    keep today's behavior (no symbols for manifest-less rustle runs)."""
    pairs = iter_manifests(root)
    if target_date is not None:
        pairs = [(d, m) for d, m in pairs if run_effective_date(d, m) == target_date]
    seen_ids = {manifest["run_id"] for _, manifest in pairs}
    log_name = _TRADE_LOG_NAMES[project]
    for run_dir in _find_manifestless_run_dirs(root, log_name):
        if not include_all_dates and not _is_worth_tracking(run_dir, run_dir / log_name, target_date=target_date):
            continue
        manifest = _synthesize_manifest(run_dir, root, project=project, cwd=cwd)
        if manifest["run_id"] in seen_ids:
            continue
        pairs.append((run_dir, manifest))
    return pairs


_MODE_PREFIX_RE = re.compile(r"^(live|backtest)_")
_TICKTRADER_NOISE_RE = re.compile(r"^(ticktrader|backtest)-|(^|-)multi(-|$)|-?\d{6,8}")


def _config_label(run_dir: Path, root: Path, manifest: dict, project: str) -> str:
    """What was run: the launch config's stem when the manifest names one,
    else whatever each project's folder convention encodes - rustle's
    `<mode>_<config>/<date>/` parent dir, ticktrader's `config_metadata.json`
    source config, its config.toml strategy, or its `backtest-<strategy>-<date>`
    dir name. Empty when nothing matches."""
    folder = run_dir.parent if run_dir.parent != root else run_dir
    config_path = manifest.get("config_path")
    if config_path and not (project == "ticktrader" and Path(config_path).parent == run_dir):
        stem = Path(config_path).stem
        if project == "rustle" and folder.name.startswith("shadow_") and not stem.startswith("shadow_"):
            return f"shadow_{stem}"
        return stem
    if project == "rustle":
        return _MODE_PREFIX_RE.sub("", folder.name)
    try:
        source = json.loads((run_dir / "config_metadata.json").read_text()).get("source_path")
    except (OSError, ValueError, AttributeError):
        source = None
    if isinstance(source, str) and source:
        return Path(source).stem
    config = _load_toml(run_dir / "config.toml")
    strategy = config.get("multi_symbol", {}).get("strategy") or config.get("strategy")
    if isinstance(strategy, str) and strategy:
        return strategy
    return _TICKTRADER_NOISE_RE.sub("", run_dir.name).strip("-_")


_FOLDER_WHEN_RE = re.compile(r"(\d{8})(?:-(\d{4})\d{2})?")


def _run_when(run_dir: Path, manifest: dict) -> str:
    """`MMDD-HHMM`. A manifest-less run's `started_at` is only the dir's ctime
    (a backtest sweep's `<config>/20261027/` is created long after that trading
    day), so its folder's own date - and `-HHMMSS`, when ticktrader encodes
    one - wins; ctime only supplies the time when it falls on that same day,
    otherwise the time is left off."""
    started = datetime.fromtimestamp(manifest["started_at"])
    match = None if (run_dir / MANIFEST_NAME).is_file() else _FOLDER_WHEN_RE.search(run_dir.name)
    if match is None:
        return started.strftime("%m%d-%H%M")
    day, hhmm = match.groups()
    if hhmm is None and started.strftime("%Y%m%d") == day:
        hhmm = started.strftime("%H%M")
    return f"{day[4:]}-{hhmm}" if hhmm else day[4:]


def run_name(run_dir: Path, root: Path, manifest: dict, project: str) -> str:
    """`<config> · MMDD-HHMM`, falling back to the run_id for the config part."""
    label = _config_label(run_dir, root, manifest, project) or manifest["run_id"]
    return f"{label} · {_run_when(run_dir, manifest)}"


def _dedupe_names(runs: list[RunSummary]) -> list[RunSummary]:
    """Same config started in the same minute: oldest keeps the bare name,
    later ones get `#2`, `#3`, ..."""
    seen: dict[str, int] = {}
    out = []
    for run in sorted(runs, key=lambda r: (r.started_at, r.project, r.run_id)):
        seen[run.name] = seen.get(run.name, 0) + 1
        out.append(run if seen[run.name] == 1 else replace(run, name=f"{run.name} #{seen[run.name]}"))
    return out


def _pnl_or_locked(log_path: Path, adapter) -> list[PnL]:
    # An encrypted log with no key configured is never fed to an adapter -
    # `parse_line` expects plaintext and would raise on raw ciphertext bytes.
    if not log_path.is_file() or is_locked(log_path):
        return []
    return adapter.tail().pnl


# path -> ((size, mtime_ns), pnl). Completed trade logs (rustle trade_log.jsonl,
# ticktrader trade_log.csv, multi-symbol orders.txt) can run to hundreds of MB
# across dozens of runs; re-read a file only when its size or mtime changes.
_log_pnl_cache: dict[Path, tuple[tuple[int, int], float]] = {}


def _cached_log_pnl(log_path: Path, make_adapter) -> float:
    try:
        st = log_path.stat()
    except OSError:
        return 0.0
    if is_locked(log_path):
        return 0.0
    signature = (st.st_size, st.st_mtime_ns)
    cached = _log_pnl_cache.get(log_path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    pnl = _latest_pnl_total(_pnl_or_locked(log_path, make_adapter()))
    _log_pnl_cache[log_path] = (signature, pnl)
    return pnl


def discover_rustle_runs(
    root: Path,
    *,
    live_pnl: dict[tuple[str, str], float] | None = None,
    target_date: str | None = None,
) -> list[RunSummary]:
    live_pnl = live_pnl or {}
    summaries = []
    for run_dir, manifest in iter_runs(root, "rustle", target_date=target_date):
        run_id = manifest["run_id"]
        cached_pnl = live_pnl.get(("rustle", run_id))
        if cached_pnl is not None:
            pnl_total = cached_pnl
        else:
            log_path = run_dir / "trade_log.jsonl"
            config_path = manifest.get("config_path")
            pnl_total = _cached_log_pnl(
                log_path,
                lambda lp=log_path, cp=config_path: RustleAdapter(
                    lp, config_path=Path(cp) if cp else None
                ),
            )
        summaries.append(
            RunSummary(
                run_id=run_id,
                project="rustle",
                run_type=manifest["run_type"],
                status=_status(run_type=manifest["run_type"], state=manifest["state"]),
                started_at=manifest["started_at"],
                ended_at=manifest.get("ended_at"),
                pnl=pnl_total,
                name=run_name(run_dir, root, manifest, "rustle"),
            )
        )
    return summaries


def _group_ticktrader_children(run_dirs: list[Path]) -> dict[Path, list[Path]]:
    """TickTrader-para's own convention (mirrored from its dashboard's
    `reader.py`, `_find_session_csvs`): a multi-strategy launch writes one
    "main" session dir (`config.toml`, `runner.pid`, session-level telemetry -
    its own `trade_log.csv` is just a header row, no fills) plus one
    `{main}-{strategy}` sibling dir per strategy slot holding the actual
    trades. Group each child dir under its main dir's Path, so a launch shows
    as one run-list entry (with pnl summed across the family) instead of one
    entry per strategy - a single-strategy launch has no such siblings and is
    unaffected."""
    by_name = {d.name: d for d in run_dirs}
    children_by_parent: dict[Path, list[Path]] = {}
    for name, path in by_name.items():
        if "-" not in name:
            continue
        parent = by_name.get(name.rsplit("-", 1)[0])
        if parent is not None:
            children_by_parent.setdefault(parent, []).append(path)
    return children_by_parent


def ticktrader_log_paths(run_dir: Path) -> list[Path]:
    """Every `trade_log.csv` backing `run_dir`: its own file, or - for a
    multi-strategy launch - each `{run_dir.name}-{strategy}` sibling's file
    instead (see `_group_ticktrader_children`; the main dir's own log is
    header-only when siblings exist), for run-detail (Overview/Performance/
    Market) consumers that need to tail the run's real trade data."""
    root = run_dir.parent
    siblings = [p for p in root.iterdir() if p.is_dir()] if root.is_dir() else []
    children = _group_ticktrader_children(siblings).get(run_dir, [])
    if children:
        return sorted(c / "trade_log.csv" for c in children)
    return [run_dir / "trade_log.csv"]


_TICKTRADER_DATE_RE = re.compile(r"(\d{8})")


def ticktrader_run_date(run_dir: Path, manifest: dict) -> str:
    """Best-effort `YYYYMMDD` for a ticktrader run, to anchor its trade log's
    bare `HH:MM:SS.mmm` timestamps to a real date. TickTrader-para's own
    directory convention embeds it directly (`ticktrader-YYYYMMDD-HHMMSS`,
    optionally `-strategy`-suffixed); a dashboard-launched run's manifest
    `started_at` is the fallback, then today."""
    match = _TICKTRADER_DATE_RE.search(run_dir.name)
    if match:
        return match.group(1)
    started_at = manifest.get("started_at")
    if isinstance(started_at, (int, float)):
        return datetime.fromtimestamp(started_at).strftime("%Y%m%d")
    return datetime.now().strftime("%Y%m%d")


def _ticktrader_pnl(log_path: Path, run_date: str) -> float:
    return _cached_log_pnl(
        log_path,
        lambda lp=log_path, rd=run_date: TickTraderTradeLogAdapter(lp, symbol="", run_date=rd),
    )


def _load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def ticktrader_orders_path(run_dir: Path) -> Path | None:
    """`orders.txt` when `run_dir` is a multi-symbol run, else None. Such a run's
    PnL, trades and fills must come from there - see `TickTraderOrdersAdapter`."""
    orders = run_dir / "orders.txt"
    if orders.is_file() and isinstance(_load_toml(run_dir / "config.toml").get("multi_symbol"), dict):
        return orders
    return None


def make_ticktrader_orders_adapter(orders_path: Path, manifest: dict) -> TickTraderOrdersAdapter:
    """Fees from the run's own `config.toml` copy: run-level `fee_per_order`,
    overridden per slot by `[multi_symbol.slots.config].fee_per_order`."""
    run_dir = orders_path.parent
    config = _load_toml(run_dir / "config.toml")
    slots = config.get("multi_symbol", {}).get("slots", [])
    slot_fees = {
        str(slot["slot_id"]): float(slot["config"]["fee_per_order"])
        for slot in slots
        if "slot_id" in slot and "fee_per_order" in slot.get("config", {})
    }
    return TickTraderOrdersAdapter(
        orders_path,
        run_date=ticktrader_run_date(run_dir, manifest),
        fee_per_contract=float(config.get("fee_per_order", 0.0)),
        slot_fees=slot_fees,
        fills_utc=manifest.get("run_type") == "live",
        carry=ticktrader_carry(run_dir / "live.log") if manifest.get("run_type") == "live" else None,
    )


_RESTORED_SLOT_RE = re.compile(
    r"restored multi-symbol slot runtime checkpoint slot_id=(\S+) .*?carry_positions=(\S+) open_orders=(\S+)"
)
_CARRY_LEG_RE = re.compile(r"([^:,]+):(BUY|SELL):([\d.]+)@([\d.]+)")


def ticktrader_carry(live_log: Path) -> dict | None:
    """What each slot carried into this live session, from the strategy's own
    checkpoint-restore lines at the top of `live.log`: open legs
    (`carry_positions=SYM:SIDE:QTY@AVG,...`), their cash at avg cost, and the
    still-resting order ids (`open_orders=SYM:ID:STATUS:...,ID:...;SYM:...`).
    ponytail: carried legs' entry fees were paid last session, so a carried
    trip realizes without them; reads only the first 2000 lines."""
    carry: dict = {"pos": {}, "cash": {}, "owner": {}}
    try:
        with live_log.open(errors="replace") as f:
            for _, line in zip(range(2000), f):
                match = _RESTORED_SLOT_RE.search(line)
                if match is None:
                    continue
                slot, legs, orders = match.groups()
                for sym, side, qty, px in _CARRY_LEG_RE.findall(legs):
                    signed = float(qty) if side == "BUY" else -float(qty)
                    carry["pos"].setdefault(slot, {})[sym] = signed
                    carry["cash"][slot] = carry["cash"].get(slot, 0.0) - signed * float(px)
                for group in orders.split(";") if orders != "None" else []:
                    for item in group.split(":", 1)[-1].split(","):
                        carry["owner"][item.split(":", 1)[0]] = slot
    except OSError:
        return None
    return carry if carry["pos"] or carry["owner"] else None


# path -> ((size, mtime_ns), pnl). A finished multi-symbol run's orders.txt is
# hundreds of MB and /api/runs re-lists every few seconds; re-read it only when
# it changes. ponytail: unbounded, but holds one float per multi-symbol run.
_orders_pnl_cache: dict[Path, tuple[tuple[int, int], float]] = {}


def _ticktrader_orders_pnl(orders_path: Path, manifest: dict) -> float:
    st = orders_path.stat()
    signature = (st.st_size, st.st_mtime_ns)
    cached = _orders_pnl_cache.get(orders_path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    pnl = _latest_pnl_total(_pnl_or_locked(orders_path, make_ticktrader_orders_adapter(orders_path, manifest)))
    _orders_pnl_cache[orders_path] = (signature, pnl)
    return pnl


def discover_ticktrader_runs(
    root: Path,
    *,
    live_pnl: dict[tuple[str, str], float] | None = None,
    target_date: str | None = None,
) -> list[RunSummary]:
    live_pnl = live_pnl or {}
    pairs = iter_runs(root, "ticktrader", target_date=target_date)
    children_by_parent = _group_ticktrader_children([run_dir for run_dir, _ in pairs])
    child_dirs = {child for kids in children_by_parent.values() for child in kids}

    summaries = []
    for run_dir, manifest in pairs:
        if run_dir in child_dirs:
            continue
        run_id = manifest["run_id"]
        cached_pnl = live_pnl.get(("ticktrader", run_id))
        orders_path = ticktrader_orders_path(run_dir)
        if cached_pnl is not None:
            pnl_total = cached_pnl
        elif orders_path is not None:
            pnl_total = _ticktrader_orders_pnl(orders_path, manifest)
        else:
            run_date = ticktrader_run_date(run_dir, manifest)
            pnl_total = _ticktrader_pnl(run_dir / "trade_log.csv", run_date)
            for child_dir in children_by_parent.get(run_dir, []):
                pnl_total += _ticktrader_pnl(child_dir / "trade_log.csv", run_date)
        summaries.append(
            RunSummary(
                run_id=run_id,
                project="ticktrader",
                run_type=manifest["run_type"],
                status=_status(run_type=manifest["run_type"], state=manifest["state"]),
                started_at=manifest["started_at"],
                ended_at=manifest.get("ended_at"),
                pnl=pnl_total,
                name=run_name(run_dir, root, manifest, "ticktrader"),
            )
        )
    return summaries


def discover_all_runs(
    rustle_root: Path | None,
    ticktrader_root: Path | None,
    *,
    live_pnl: dict[tuple[str, str], float] | None = None,
    target_date: str | None = None,
) -> list[RunSummary]:
    runs: list[RunSummary] = []
    if rustle_root is not None:
        runs.extend(discover_rustle_runs(rustle_root, live_pnl=live_pnl, target_date=target_date))
    if ticktrader_root is not None:
        runs.extend(discover_ticktrader_runs(ticktrader_root, live_pnl=live_pnl, target_date=target_date))
    return _dedupe_names(runs)


def find_run(
    rustle_root: Path | None,
    ticktrader_root: Path | None,
    project: str,
    run_id: str,
    *,
    cwd: Path | None = None,
) -> tuple[Path, dict] | None:
    """Locate a run's directory and manifest by project + run_id, for run-detail
    endpoints that need the underlying log path rather than a `RunSummary`.
    """
    root = {"rustle": rustle_root, "ticktrader": ticktrader_root}.get(project)
    if root is None or not root.is_dir():
        return None
    # Fast path: `run_id` is almost always either a direct child directory name
    # or `relative_path.replace("/", "__")` for manifest-less nested runs.
    # Resolve directly to avoid walking every historical run directory on disk.
    log_name = _TRADE_LOG_NAMES.get(project)
    if log_name and ".." not in run_id:
        for candidate in (root / run_id, root / run_id.replace("__", "/")):
            if not candidate.is_dir():
                continue
            manifest = _load_manifest(candidate)
            if manifest is not None and manifest.get("run_id") == run_id:
                return candidate, manifest
            if manifest is None and (candidate / log_name).is_file():
                synth = _synthesize_manifest(candidate, root, project=project, cwd=cwd)
                if synth["run_id"] == run_id:
                    return candidate, synth
    for run_dir, manifest in iter_runs(root, project, cwd=cwd, include_all_dates=True):
        if manifest["run_id"] == run_id:
            return run_dir, manifest
    return None
