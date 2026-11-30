from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from signal_deck.runs import discover_all_runs, discover_rustle_runs, discover_ticktrader_runs
from signal_deck.sources.base import LogSourceAdapter


def _write_manifest(run_dir: Path, **fields) -> None:
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps(fields))


def _filled_row(slot: str, timestamp: str, pnl: float) -> str:
    return json.dumps(
        {
            "slot_id": slot,
            "timestamp": timestamp,
            "type": "CONTROL",
            "best_bid": 10.0,
            "best_ask": 10.2,
            "spread": 0.2,
            "trade_price": 10.1,
            "trade_side": "BUY",
            "matched_volume": 1,
            "position": 1,
            "action": "FILLED",
            "pnl": pnl,
        }
    )


def test_discover_rustle_runs_reads_manifest_and_totals_pnl(tmp_path: Path):
    root = tmp_path / "rustle-runs"
    run_dir = root / "run-1"
    _write_manifest(
        run_dir,
        run_id="run-1",
        run_type="live",
        state="live",
        started_at=1000.0,
        ended_at=None,
    )
    (run_dir / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _filled_row("s1", "09:00:00.000", 10.0),
                _filled_row("s1", "09:00:01.000", 12.5),
                _filled_row("s2", "09:00:02.000", 5.0),
            ]
        )
        + "\n"
    )

    [run] = discover_rustle_runs(root)

    assert run.run_id == "run-1"
    assert run.project == "rustle"
    assert run.status == "live"
    assert run.pnl == 12.5 + 5.0  # latest snapshot per slot, not summed deltas


def test_discover_rustle_runs_skips_dirs_without_manifest(tmp_path: Path):
    root = tmp_path / "rustle-runs"
    (root / "not-a-run").mkdir(parents=True)

    assert discover_rustle_runs(root) == []


def test_discover_rustle_runs_missing_root_returns_empty(tmp_path: Path):
    assert discover_rustle_runs(tmp_path / "does-not-exist") == []


def test_discover_rustle_runs_skips_malformed_manifest(tmp_path: Path):
    root = tmp_path / "rustle-runs"
    (root / "bad-json").mkdir(parents=True)
    (root / "bad-json" / "run.json").write_text("{not valid json")

    (root / "missing-fields").mkdir(parents=True)
    (root / "missing-fields" / "run.json").write_text(json.dumps({"run_id": "x"}))

    good_dir = root / "good"
    _write_manifest(
        good_dir, run_id="good", run_type="live", state="live", started_at=1.0, ended_at=None
    )

    assert [r.run_id for r in discover_rustle_runs(root)] == ["good"]


def test_discover_ticktrader_runs_reads_manifest_and_trade_log(tmp_path: Path):
    root = tmp_path / "tt-runs"
    run_dir = root / "run-2"
    _write_manifest(
        run_dir,
        run_id="run-2",
        run_type="backtest",
        state="stopped",
        started_at=2000.0,
        ended_at=2600.0,
        symbol="XYZ-PERP",
    )
    (run_dir / "trade_log.csv").write_text(
        "\n".join(
            [
                "timestamp,type,trade_price,trade_side,matched_volume,pnl,unrealized_pnl",
                "09:00:00.000,TICK,,,,0.0,0.0",
                "09:00:01.000,TRADE,100.1,BUY,5,2.0,0.0",
            ]
        )
        + "\n"
    )

    [run] = discover_ticktrader_runs(root)

    assert run.run_id == "run-2"
    assert run.project == "ticktrader"
    assert run.status == "backtest"
    assert run.pnl == 2.0


def _tt_csv(*pnls: float) -> str:
    rows = [f"09:00:{i:02d}.000,TRADE,100.0,BUY,1,{pnl},0.0" for i, pnl in enumerate(pnls)]
    return "\n".join(["timestamp,type,trade_price,trade_side,matched_volume,pnl,unrealized_pnl", *rows]) + "\n"


def test_discover_ticktrader_runs_merges_multi_strategy_children_into_main(tmp_path: Path):
    # TickTrader-para's multi-strategy launch convention: a "main" session dir
    # (config.toml, runner.pid - its own trade_log.csv is header-only) plus one
    # `{main}-{strategy}` sibling per strategy holding the real trades.
    root = tmp_path / "tt-runs"
    main_dir = root / "ticktrader-20260827-095011"
    main_dir.mkdir(parents=True)
    (main_dir / "trade_log.csv").write_text(_tt_csv())  # header only, no fills
    (main_dir / "runner.pid").write_text(str(os.getpid()))

    for strategy, pnl in [("comeback_v9", 10.0), ("gap_capture_v1", 2.0), ("spread_v2", 5.0)]:
        child_dir = root / f"ticktrader-20260827-095011-{strategy}"
        child_dir.mkdir(parents=True)
        (child_dir / "trade_log.csv").write_text(_tt_csv(pnl))

    runs = discover_ticktrader_runs(root)

    assert [r.run_id for r in runs] == ["ticktrader-20260827-095011"]
    assert runs[0].status == "live"
    assert runs[0].pnl == 17.0


def test_discover_ticktrader_runs_standalone_run_is_unaffected(tmp_path: Path):
    root = tmp_path / "tt-runs"
    run_dir = root / "ticktrader-multi-20260827-084701"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.csv").write_text(_tt_csv(9.0))

    [run] = discover_ticktrader_runs(root)

    assert run.run_id == "ticktrader-multi-20260827-084701"
    assert run.pnl == 9.0


def test_backtest_status_wins_over_state():
    from signal_deck.runs import _status

    assert _status(run_type="backtest", state="live") == "backtest"
    assert _status(run_type="live", state="crashed") == "crashed"
    assert _status(run_type="live", state="live") == "live"


def test_discover_rustle_runs_with_encrypted_log_lists_run_with_zero_pnl(tmp_path: Path):
    root = tmp_path / "rustle-runs"
    run_dir = root / "run-1"
    _write_manifest(run_dir, run_id="run-1", run_type="live", state="live", started_at=1.0, ended_at=None)
    (run_dir / "trade_log.jsonl").write_bytes(LogSourceAdapter.MAGIC_HEADER + b"\nnot-json-or-anything\n")

    [run] = discover_rustle_runs(root)  # must not raise despite unparseable ciphertext

    assert run.status == "live"
    assert run.pnl == 0.0


def test_discover_all_runs_combines_both_projects_and_ignores_unset_roots(tmp_path: Path):
    rustle_root = tmp_path / "rustle-runs"
    _write_manifest(
        rustle_root / "run-1",
        run_id="run-1",
        run_type="live",
        state="live",
        started_at=1.0,
        ended_at=None,
    )
    (rustle_root / "run-1" / "trade_log.jsonl").write_text("")

    runs = discover_all_runs(rustle_root, None)

    assert [r.run_id for r in runs] == ["run-1"]


def test_discover_rustle_runs_finds_manifestless_run_at_real_nesting_depth(tmp_path: Path):
    # rustle's real on-disk convention: <runs_root>/<mode>_<config-stem>/<date>/trade_log.jsonl
    root = tmp_path / "rustle-runs"
    run_dir = root / "live_straddle_v1_test" / "20260826"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.jsonl").write_text(_filled_row("s1", "09:00:00.000", 3.0) + "\n")
    (run_dir / "runner.pid").write_text(str(os.getpid()))

    [run] = discover_rustle_runs(root)

    assert run.run_id == "live_straddle_v1_test__20260826"
    assert run.status == "live"  # runner.pid present and alive
    assert run.pnl == 3.0


def test_discover_ticktrader_runs_finds_manifestless_run_at_real_nesting_depth(tmp_path: Path):
    # ticktrader's real on-disk convention: <runs_root>/<prefix>-<timestamp>/trade_log.csv
    root = tmp_path / "tt-runs"
    run_dir = root / "ticktrader-20260827-084630"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.csv").write_text(
        "\n".join(
            [
                "timestamp,type,trade_price,trade_side,matched_volume,pnl,unrealized_pnl",
                "09:00:01.000,TRADE,100.1,BUY,5,2.0,0.0",
            ]
        )
        + "\n"
    )

    [run] = discover_ticktrader_runs(root)

    assert run.run_id == "ticktrader-20260827-084630"
    assert run.status == "unknown"  # no runner.pid at all
    assert run.pnl == 2.0


ORDERS_FIXTURE = Path(__file__).parent / "fixtures" / "ticktrader_multi_orders.jsonl"


def test_discover_ticktrader_multi_symbol_run_takes_pnl_from_slot_round_trips(tmp_path: Path):
    # A multi-symbol run's trade_log.csv keys rows by symbol, so its `pnl`
    # column is one average-cost position per symbol shared by every slot -
    # wrong whenever slots share a leg. The run's realized PnL must come from
    # orders.txt's per-slot round trips instead.
    root = tmp_path / "tt-runs"
    run_dir = root / "ticktrader-multi-20261112-090445"
    run_dir.mkdir(parents=True)
    (run_dir / "config.toml").write_text(
        'fee_per_order = 0.1\n[multi_symbol]\nstrategy = "s"\nsymbols = ["MAIN", "FA", "FB"]\n'
    )
    (run_dir / "trade_log.csv").write_text(
        "slot_id,timestamp,type,trade_price,trade_side,matched_volume,pnl\n"
        "MAIN,02:00:02.200,FILL,200.5,BUY,1,9.99\n"  # per-symbol pnl: must be ignored
    )
    (run_dir / "orders.txt").write_bytes(ORDERS_FIXTURE.read_bytes())

    [run] = discover_ticktrader_runs(root)

    assert run.pnl == pytest.approx(0.1)


def test_live_multi_symbol_session_realizes_trip_carried_overnight(tmp_path: Path):
    # A live restart opens a fresh session dir but keeps yesterday's position.
    # Today's closing fills must realize against the carried legs' cost basis
    # (from the strategy's own restore line), not read as a new trip that never
    # goes flat (PnL stuck at 0).
    from signal_deck.runs import make_ticktrader_orders_adapter

    run_dir = tmp_path / "ticktrader-multi-20261112-090000"
    run_dir.mkdir()
    (run_dir / "config.toml").write_text('fee_per_order = 0.1\n[multi_symbol]\nstrategy = "s"\n')
    (run_dir / "live.log").write_text(
        "2026-11-12 09:00:00,000 - INFO - ticktrader.memory.runtime: restored multi-symbol slot runtime"
        " checkpoint slot_id=s_a position=None pending_workflow=None mid_history_points=0 dbg=None"
        " reports=FA:1,MAIN:1 carry_positions=FA:BUY:1.0@100.0,MAIN:SELL:1.0@200.0 open_orders=None\n"
    )
    closes = ORDERS_FIXTURE.read_text().splitlines(keepends=True)[14:]  # s_a's exit + hedge
    (run_dir / "orders.txt").write_text("".join(closes))

    pnl = make_ticktrader_orders_adapter(run_dir / "orders.txt", {"run_type": "live"}).tail().pnl

    assert pnl[-1].slot == "s_a"
    assert pnl[-1].realized == pytest.approx(0.5 - 2 * 0.1)  # entry fees were paid yesterday


def test_find_run_wires_up_manifestless_ticktrader_run_dir_config_toml(tmp_path: Path):
    # A manifest-less ticktrader session still writes its own `config.toml`
    # (its traded `symbol`) into the run dir - without wiring it into the
    # synthesized manifest's `config_path`, the Market tab can never resolve
    # which `data/{symbol}/tick_data/` file to tail for these runs.
    from signal_deck.runs import find_run

    root = tmp_path / "tt-runs"
    run_dir = root / "ticktrader-20260827-084630"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.csv").write_text("timestamp,type,trade_price\n")
    (run_dir / "config.toml").write_text('symbol = "41I1G9000"\n')

    found = find_run(None, root, "ticktrader", "ticktrader-20260827-084630")

    assert found is not None
    _, manifest = found
    assert manifest["config_path"] == str(run_dir / "config.toml")


def test_find_run_guesses_manifestless_rustle_config_path_from_run_dir_name(tmp_path: Path):
    # A production rustle launch (outside the dashboard) writes no run.json
    # and drops no config into its own run dir - only a "{run_type}_{config
    # stem}" mode_config dir name (rustle's real two-level
    # `<mode>_<config>/<date>/` nesting) pointing back at the cwd's configs/
    # tree. Without wiring that guess into config_path, the Market tab never
    # resolves symbols for these runs.
    from signal_deck.runs import find_run

    root = tmp_path / "rustle-runs"
    run_dir = root / "live_prod_sectech_414_subset3" / "20260903"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.jsonl").write_text("")

    cwd = tmp_path / "rustle-cwd"
    config_path = cwd / "configs" / "prod_sectech_414_subset3.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("")

    found = find_run(root, None, "rustle", "live_prod_sectech_414_subset3__20260903", cwd=cwd)

    assert found is not None
    _, manifest = found
    assert manifest["config_path"] == str(config_path)


def test_find_run_leaves_manifestless_rustle_config_path_unset_without_match(tmp_path: Path):
    from signal_deck.runs import find_run

    root = tmp_path / "rustle-runs"
    run_dir = root / "live_prod_sectech_414_subset3" / "20260903"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.jsonl").write_text("")

    found = find_run(
        root, None, "rustle", "live_prod_sectech_414_subset3__20260903", cwd=tmp_path / "rustle-cwd"
    )

    assert found is not None
    _, manifest = found
    assert "config_path" not in manifest


def test_discover_ticktrader_runs_manifestless_backtest_dir_is_tagged_backtest(tmp_path: Path):
    # ticktrader-para's own convention for a manually-run backtest: no
    # runner.pid (nothing to stop), session dir named `backtest-<strategy>-<date>`.
    root = tmp_path / "tt-runs"
    run_dir = root / "backtest-momentum-20260827"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.csv").write_text(
        "\n".join(
            [
                "timestamp,type,trade_price,trade_side,matched_volume,pnl,unrealized_pnl",
                "09:00:01.000,TRADE,100.1,BUY,5,2.0,0.0",
            ]
        )
        + "\n"
    )

    [run] = discover_ticktrader_runs(root)

    assert run.run_id == "backtest-momentum-20260827"
    assert run.run_type == "backtest"
    assert run.status == "backtest"
    assert run.pnl == 2.0


def test_discover_rustle_runs_manifestless_run_with_dead_pid_is_unknown(tmp_path: Path):
    root = tmp_path / "rustle-runs"
    run_dir = root / "live_x" / "20260826"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.jsonl").write_text(_filled_row("s1", "09:00:00.000", 1.0) + "\n")
    # A PID essentially guaranteed to not be alive.
    (run_dir / "runner.pid").write_text("999999")

    [run] = discover_rustle_runs(root)

    assert run.status == "unknown"


def test_discover_rustle_runs_ignores_dirs_with_neither_manifest_nor_trade_log(tmp_path: Path):
    root = tmp_path / "rustle-runs"
    (root / "some_mode_config" / "20260826").mkdir(parents=True)
    (root / "some_mode_config" / "20260826" / "app.log").write_text("not a run")

    assert discover_rustle_runs(root) == []


def test_discover_rustle_runs_manifest_takes_precedence_over_manifestless_scan(tmp_path: Path):
    root = tmp_path / "rustle-runs"
    run_dir = root / "run-1"
    _write_manifest(run_dir, run_id="run-1", run_type="live", state="stopped", started_at=1.0, ended_at=2.0)
    (run_dir / "trade_log.jsonl").write_text(_filled_row("s1", "09:00:00.000", 1.0) + "\n")

    [run] = discover_rustle_runs(root)

    assert run.status == "stopped"  # from the manifest, not re-derived from runner.pid


def test_discover_rustle_runs_stops_descent_at_first_run_dir_found(tmp_path: Path):
    # A run dir nested inside another run dir (shouldn't happen in practice, but
    # descent must stop at the first trade log found either way) is not
    # double-discovered as two separate runs.
    root = tmp_path / "rustle-runs"
    outer = root / "live_x" / "20260826"
    outer.mkdir(parents=True)
    (outer / "trade_log.jsonl").write_text(_filled_row("s1", "09:00:00.000", 1.0) + "\n")
    inner = outer / "nested_run"
    inner.mkdir()
    (inner / "trade_log.jsonl").write_text(_filled_row("s1", "09:00:00.000", 2.0) + "\n")

    runs = discover_rustle_runs(root)

    assert [r.run_id for r in runs] == ["live_x__20260826"]


def test_discover_rustle_runs_excludes_stale_manifestless_run(tmp_path: Path):
    # A completed run from days ago shouldn't be discovered at all - large
    # historical production logs would otherwise get re-parsed for PnL on
    # every /api/runs poll, at real production log volumes (tens/hundreds of
    # MB each, potentially hundreds of them) that's a severe perf regression.
    root = tmp_path / "rustle-runs"
    run_dir = root / "straddle_v11" / "20260722"
    run_dir.mkdir(parents=True)
    log_path = run_dir / "trade_log.jsonl"
    log_path.write_text(_filled_row("s1", "09:00:00.000", 1.0) + "\n")
    old = time.time() - 3 * 86400
    os.utime(log_path, (old, old))

    assert discover_rustle_runs(root) == []


def test_discover_rustle_runs_keeps_stale_mtime_run_if_still_alive(tmp_path: Path):
    # A genuinely still-running session shouldn't get excluded just because
    # it's been quiet (no new fills) since before local midnight.
    root = tmp_path / "rustle-runs"
    run_dir = root / "live_x" / "20260826"
    run_dir.mkdir(parents=True)
    log_path = run_dir / "trade_log.jsonl"
    log_path.write_text(_filled_row("s1", "09:00:00.000", 1.0) + "\n")
    old = time.time() - 3 * 86400
    os.utime(log_path, (old, old))
    (run_dir / "runner.pid").write_text(str(os.getpid()))

    [run] = discover_rustle_runs(root)

    assert run.status == "live"


def test_discover_rustle_runs_excludes_old_manifestless_run_even_if_pid_alive(tmp_path: Path, monkeypatch):
    # is_pid_alive is just os.kill(pid, 0) - it can't tell a PID number reused
    # by an unrelated process from the original one. A run older than 24h
    # must not resurrect as "live" just because something else now holds
    # that PID.
    root = tmp_path / "rustle-runs"
    run_dir = root / "live_x" / "20260826"
    run_dir.mkdir(parents=True)
    log_path = run_dir / "trade_log.jsonl"
    log_path.write_text(_filled_row("s1", "09:00:00.000", 1.0) + "\n")
    old = time.time() - 3 * 86400
    os.utime(log_path, (old, old))
    (run_dir / "runner.pid").write_text(str(os.getpid()))  # alive, but stale
    monkeypatch.setattr("signal_deck.runs._run_started_at", lambda _run_dir: old)

    assert discover_rustle_runs(root) == []


def test_find_run_locates_manifestless_run(tmp_path: Path):
    from signal_deck.runs import find_run

    root = tmp_path / "rustle-runs"
    run_dir = root / "live_x" / "20260826"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.jsonl").write_text(_filled_row("s1", "09:00:00.000", 1.0) + "\n")

    found = find_run(root, None, "rustle", "live_x__20260826")

    assert found is not None
    found_dir, manifest = found
    assert found_dir == run_dir
    assert manifest["run_id"] == "live_x__20260826"


def test_run_names_come_from_config_and_folder_date_not_folder_path(tmp_path: Path):
    started = datetime(2026, 11, 9, 11, 46).timestamp()
    rustle_root = tmp_path / "rustle-runs"
    # live: <mode>_<config>/<date>/ - mode prefix dropped, ctime supplies HH:MM on the same day
    live = rustle_root / "live_wall_v1_test4" / "20261109"
    # backtest sweep: dir created days after the traded date, so no time
    sweep = rustle_root / "wall_v1_B2" / "20261027"
    for run_dir in (live, sweep):
        run_dir.mkdir(parents=True)
        (run_dir / "trade_log.jsonl").write_text("")
        (run_dir / "runner.pid").write_text(str(os.getpid()))
    tt_root = tmp_path / "tt-runs"
    session = tt_root / "ticktrader-multi-20261112-090118"
    session.mkdir(parents=True)
    (session / "trade_log.csv").write_text("timestamp,type\n")
    (session / "config_metadata.json").write_text(json.dumps({"source_path": "/x/prod_config/spread_mm_v2.toml"}))
    launched = tt_root / "backtest-0123456789"
    _write_manifest(launched, run_id="backtest-0123456789", run_type="backtest", state="stopped",
                    started_at=started, config_path="/x/configs/trend_close_1h.toml")
    (launched / "trade_log.csv").write_text("timestamp,type\n")
    twin = tt_root / "backtest-abcdef0123"
    _write_manifest(twin, run_id="backtest-abcdef0123", run_type="backtest", state="stopped",
                    started_at=started + 30, config_path="/y/trend_close_1h.toml")
    (twin / "trade_log.csv").write_text("timestamp,type\n")
    for path in (live, sweep, session):
        os.utime(path, (started, started))

    with patch("signal_deck.runs._run_started_at", return_value=started):
        names = {r.run_id: r.name for r in discover_all_runs(rustle_root, tt_root)}

    assert names == {
        "live_wall_v1_test4__20261109": "wall_v1_test4 · 1109-1146",
        "wall_v1_B2__20261027": "wall_v1_B2 · 1027",
        "ticktrader-multi-20261112-090118": "spread_mm_v2 · 1112-0901",
        "backtest-0123456789": "trend_close_1h · 1109-1146",
        "backtest-abcdef0123": "trend_close_1h · 1109-1146 #2",
    }


def test_discover_runs_with_target_date_finds_historical_manifestless_and_manifest_runs(tmp_path: Path):
    from signal_deck.runs import find_run, normalize_date_filter

    assert normalize_date_filter("2026-11-20") == "20261120"
    assert normalize_date_filter("20261120") == "20261120"

    rustle_root = tmp_path / "rustle-runs"
    # Historical manifest-less run from Friday 2026-11-20 with old mtime
    fri_dir = rustle_root / "live_wall_v1" / "20261120"
    fri_dir.mkdir(parents=True)
    fri_log = fri_dir / "trade_log.jsonl"
    fri_log.write_text(_filled_row("s1", "09:00:00.000", 4.25) + "\n")
    old = time.time() - 5 * 86400
    os.utime(fri_log, (old, old))

    # Another historical run from Thursday 2026-11-19
    thu_dir = rustle_root / "live_wall_v1" / "20261119"
    thu_dir.mkdir(parents=True)
    thu_log = thu_dir / "trade_log.jsonl"
    thu_log.write_text(_filled_row("s1", "09:00:00.000", 1.5) + "\n")
    os.utime(thu_log, (old, old))

    # Default discovery (today only) skips both old manifest-less runs
    assert discover_all_runs(rustle_root, None) == []

    # Filtering by 2026-11-20 surfaces only Friday's run
    fri_runs = discover_all_runs(rustle_root, None, target_date="20261120")
    assert [r.run_id for r in fri_runs] == ["live_wall_v1__20261120"]
    assert fri_runs[0].pnl == 4.25

    # Direct lookup via find_run works for historical runs regardless of mtime
    found = find_run(rustle_root, None, "rustle", "live_wall_v1__20261120")
    assert found is not None
    assert found[0] == fri_dir


def test_find_run_guesses_manifestless_rustle_configs_in_prod_and_bare_or_bt_dirs(tmp_path: Path):
    from signal_deck.runs import find_run

    root = tmp_path / "rustle-runs"
    cwd = tmp_path / "rustle-cwd"
    (cwd / "configs" / "prod").mkdir(parents=True)
    prod_cfg = cwd / "configs" / "prod" / "wall_v1_live_test11.toml"
    prod_cfg.write_text("")
    bare_cfg = cwd / "configs" / "spread_mm_v2_live2.toml"
    bare_cfg.write_text("")

    for rel in ("live_wall_v1_live_test11/20261118", "bt_wall_v1_live_test11/20261118", "spread_mm_v2_live2/20260401"):
        d = root / rel
        d.mkdir(parents=True)
        (d / "trade_log.jsonl").write_text("")

    _, live_m = find_run(root, None, "rustle", "live_wall_v1_live_test11__20261118", cwd=cwd)
    assert live_m["config_path"] == str(prod_cfg)
    assert live_m["run_type"] == "live"

    _, bt_m = find_run(root, None, "rustle", "bt_wall_v1_live_test11__20261118", cwd=cwd)
    assert bt_m["config_path"] == str(prod_cfg)
    assert bt_m["run_type"] == "backtest"

    _, bare_m = find_run(root, None, "rustle", "spread_mm_v2_live2__20260401", cwd=cwd)
    assert bare_m["config_path"] == str(bare_cfg)


def test_find_run_guesses_manifestless_ticktrader_backtest_config_from_backtest_log(tmp_path: Path):
    from signal_deck.runs import find_run

    root = tmp_path / "tt-runs"
    cwd = tmp_path / "tt-cwd"
    cwd.mkdir(parents=True)
    cfg = cwd / "spread_zscore_v2_midprice_v2.toml"
    cfg.write_text('[multi_symbol]\nsymbols = ["41I1GC000", "41I1H1000"]\n')

    run_dir = root / "backtest-multi-20261118-20261120"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.csv").write_text("timestamp,type,trade_price\n")
    (run_dir / "backtest.log").write_text(
        "2026-11-22 11:52:57,685 - INFO - ticktrader.multi_symbol.strategies.spread_zscore_v2_midprice_v2: TRIGGER\n"
    )

    _, manifest = find_run(None, root, "ticktrader", "backtest-multi-20261118-20261120", cwd=cwd)
    assert manifest["config_path"] == str(cfg)


def test_find_run_and_discover_support_rustle_shadow_dirs(tmp_path: Path):
    from signal_deck.pnl_report import PnLReportManager
    from signal_deck.runs import _config_label, find_run

    root = tmp_path / "rustle-runs"
    cwd = tmp_path / "rustle-cwd"
    (cwd / "configs").mkdir(parents=True)
    cfg = cwd / "configs" / "bar_portfolio_v3_lowpbo.toml"
    cfg.write_text('from_date = "20260317"\n')

    run_dir = root / "shadow_bar_portfolio_v3_lowpbo" / "20261130"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.jsonl").write_text(_filled_row("s1", "09:30:00.000", 2.5) + "\n")

    found = find_run(root, None, "rustle", "shadow_bar_portfolio_v3_lowpbo__20261130", cwd=cwd)
    assert found is not None
    found_dir, manifest = found
    assert found_dir == run_dir
    assert manifest["run_type"] == "shadow"
    assert manifest["config_path"] == str(cfg)
    assert _config_label(run_dir, root, manifest, "rustle") == "shadow_bar_portfolio_v3_lowpbo"

    runs = discover_all_runs(root, None, target_date="20261130")
    assert [r.run_id for r in runs] == ["shadow_bar_portfolio_v3_lowpbo__20261130"]
    assert runs[0].run_type == "shadow"
    assert runs[0].status == "unknown"
    assert runs[0].name.startswith("shadow_bar_portfolio_v3_lowpbo")

    # An active shadow run with runner.pid keeps status == "live" so SSE/live-tailing works,
    # while preserving run_type == "shadow".
    (run_dir / "runner.pid").write_text(str(os.getpid()))
    active_runs = discover_all_runs(root, None, target_date="20261130")
    assert len(active_runs) == 1
    assert active_runs[0].run_type == "shadow"
    assert active_runs[0].status == "live"

    mgr = PnLReportManager(reports_file=tmp_path / "reports.json", rustle_root=root, rustle_cwd=cwd)
    assert mgr._resolve_config_file("shadow_bar_portfolio_v3_lowpbo", {}) == cfg


def test_manifestless_rustle_fwd_dir_is_tagged_backtest(tmp_path: Path):
    from signal_deck.runs import find_run

    root = tmp_path / "rustle-runs"
    for rel in (
        "bar_portfolio_v3_lowpbo_fwd/20261130",
        "live_foo_fwd/20261130",
        "shadow_foo_fwd/20261130",
    ):
        d = root / rel
        d.mkdir(parents=True)
        (d / "trade_log.jsonl").write_text(_filled_row("s1", "09:30:00.000", 1.0) + "\n")

    _, fwd_m = find_run(root, None, "rustle", "bar_portfolio_v3_lowpbo_fwd__20261130")
    assert fwd_m["run_type"] == "backtest"

    _, live_m = find_run(root, None, "rustle", "live_foo_fwd__20261130")
    assert live_m["run_type"] == "live"

    _, shadow_m = find_run(root, None, "rustle", "shadow_foo_fwd__20261130")
    assert shadow_m["run_type"] == "shadow"

    runs = {r.run_id: r for r in discover_all_runs(root, None, target_date="20261130")}
    assert runs["bar_portfolio_v3_lowpbo_fwd__20261130"].run_type == "backtest"
    assert runs["bar_portfolio_v3_lowpbo_fwd__20261130"].status == "backtest"
    assert runs["live_foo_fwd__20261130"].run_type == "live"
    assert runs["shadow_foo_fwd__20261130"].run_type == "shadow"


