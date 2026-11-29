import json
import os
import signal
import stat
import time
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from signal_deck.app import create_app
from signal_deck.process_control import is_pid_alive


def make_client(settings, tmp_path: Path) -> TestClient:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>shell</html>")
    app = create_app(settings, frontend_dist=dist)
    return TestClient(app)


def login(client: TestClient) -> None:
    resp = client.post("/api/login", json={"password": "test-secret"})
    assert resp.status_code == 200


def test_session_requires_login_first(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/api/session")
    assert resp.status_code == 401


def test_login_with_wrong_password_rejected(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.post("/api/login", json={"password": "nope"})
    assert resp.status_code == 401
    assert "signal_deck_session" not in resp.cookies


def test_login_then_session_persists(settings, tmp_path):
    client = make_client(settings, tmp_path)
    login_resp = client.post("/api/login", json={"password": "test-secret"})
    assert login_resp.status_code == 200
    assert "signal_deck_session" in login_resp.cookies

    session_resp = client.get("/api/session")
    assert session_resp.status_code == 200
    assert session_resp.json() == {"authenticated": True}


def test_logout_clears_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    client.post("/api/login", json={"password": "test-secret"})
    client.post("/api/logout")
    resp = client.get("/api/session")
    assert resp.status_code == 401


def test_frontend_shell_served(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "shell" in resp.text


def test_frontend_spa_deep_links_serve_index_html(settings, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>shell</html>")
    (dist / "favicon.svg").write_text("<svg/>")
    app = create_app(settings, frontend_dist=dist)
    client = TestClient(app)

    for path in ("/artifacts", "/artifacts/2026-11-23-report", "/runs/rustle/live_demo"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "shell" in resp.text

    fav = client.get("/favicon.svg")
    assert fav.status_code == 200
    assert "<svg/>" in fav.text

    missing_api = client.get("/api/does-not-exist")
    assert missing_api.status_code == 404


def test_runs_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/api/runs")
    assert resp.status_code == 401


def test_runs_empty_when_no_roots_configured(settings, tmp_path):
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/runs")
    assert resp.status_code == 200
    assert resp.json() == []


def test_runs_aggregates_discovered_runs(settings, tmp_path):
    run_dir = tmp_path / "rustle-runs" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "run_type": "live",
                "state": "live",
                "started_at": 1000.0,
                "ended_at": None,
            }
        )
    )
    (run_dir / "trade_log.jsonl").write_text(
        json.dumps(
            {
                "slot_id": "s1",
                "timestamp": "09:00:00.000",
                "type": "CONTROL",
                "best_bid": 9.9,
                "best_ask": 10.1,
                "spread": 0.2,
                "trade_price": 10.0,
                "trade_side": "BUY",
                "matched_volume": 1,
                "position": 1,
                "action": "FILLED",
                "pnl": 3.5,
            }
        )
        + "\n"
    )
    settings.rustle_runs_dir = tmp_path / "rustle-runs"

    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/runs")

    assert resp.status_code == 200
    [run] = resp.json()
    assert run["run_id"] == "run-1"
    assert run["project"] == "rustle"
    assert run["status"] == "live"
    assert run["pnl"] == 3.5


def _write_bare_run(tmp_path: Path, *, run_id: str, state: str, started_at: float) -> Path:
    run_dir = tmp_path / "rustle-runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {"run_id": run_id, "run_type": "live", "state": state, "started_at": started_at, "ended_at": None}
        )
    )
    return run_dir


def test_runs_query_and_pagination(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    for i in range(3):
        _write_bare_run(tmp_path, run_id=f"live-{i}", state="live", started_at=float(i))
    _write_bare_run(tmp_path, run_id="stopped-0", state="stopped", started_at=10.0)

    client = make_client(settings, tmp_path)
    login(client)

    # newest-first ordering
    resp = client.get("/api/runs")
    assert [r["run_id"] for r in resp.json()] == ["stopped-0", "live-2", "live-1", "live-0"]
    assert resp.headers["X-Total-Count"] == "4"

    # status filter
    resp = client.get("/api/runs", params={"status": "live"})
    assert {r["run_id"] for r in resp.json()} == {"live-0", "live-1", "live-2"}
    assert resp.headers["X-Total-Count"] == "3"

    # substring query on run_id
    resp = client.get("/api/runs", params={"q": "stop"})
    assert [r["run_id"] for r in resp.json()] == ["stopped-0"]

    # pagination
    resp = client.get("/api/runs", params={"limit": 2, "offset": 0})
    assert [r["run_id"] for r in resp.json()] == ["stopped-0", "live-2"]
    resp = client.get("/api/runs", params={"limit": 2, "offset": 2})
    assert [r["run_id"] for r in resp.json()] == ["live-1", "live-0"]


def test_runs_unknown_project_query_is_404(settings, tmp_path):
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/runs", params={"project": "bogus"})
    assert resp.status_code == 404


def _write_run(tmp_path: Path, *, project: str, run_id: str, state: str) -> Path:
    root_name = "rustle-runs" if project == "rustle" else "tt-runs"
    run_dir = tmp_path / root_name / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({"run_id": run_id, "run_type": "live", "state": state, "started_at": 1.0, "ended_at": None})
    )
    log_name = "trade_log.jsonl" if project == "rustle" else "trade_log.csv"
    if project == "rustle":
        (run_dir / log_name).write_text(
            json.dumps(
                {
                    "slot_id": "s1",
                    "timestamp": "09:00:00.000",
                    "type": "CONTROL",
                    "best_bid": 9.9,
                    "best_ask": 10.1,
                    "spread": 0.2,
                    "trade_price": 10.0,
                    "trade_side": "BUY",
                    "matched_volume": 1,
                    "position": 1,
                    "action": "FILLED",
                    "pnl": 7.5,
                }
            )
            + "\n"
        )
    else:
        (run_dir / log_name).write_text(
            "timestamp,type,trade_price,trade_side,matched_volume,pnl,unrealized_pnl\n"
        )
    return run_dir


def test_run_overview_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/api/runs/rustle/run-1/overview")
    assert resp.status_code == 401


def test_run_overview_unknown_run_is_404(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/runs/rustle/nope/overview")
    assert resp.status_code == 404


def test_run_overview_live_run_after_a_poll_tick(settings, tmp_path):
    _write_run(tmp_path, project="rustle", run_id="run-1", state="live")
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)

    app = client.app
    app.state.live_manager.poll_once()

    resp = client.get("/api/runs/rustle/run-1/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "live"
    assert body["encrypted_locked"] is False
    [equity_point] = body["equity"]
    assert equity_point["equity"] == 7.5


def test_run_stream_requires_live_run(settings, tmp_path):
    _write_run(tmp_path, project="rustle", run_id="run-1", state="stopped")
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)

    resp = client.get("/api/runs/rustle/run-1/stream")
    assert resp.status_code == 404


def test_run_stream_subscribes_a_live_run(settings, tmp_path):
    _write_run(tmp_path, project="rustle", run_id="run-1", state="live")
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)

    manager = client.app.state.live_manager
    manager.poll_once()  # run now tracked as live; subscribe can succeed
    assert manager.subscribe("rustle", "run-1") is not None


def test_format_sse_delta_and_done():
    from signal_deck.app import _format_sse
    from signal_deck.live import Delta
    from signal_deck.sources.base import EquityPoint, LatencySample, Trade

    delta = Delta(
        equity=[EquityPoint(ts=2, equity=8.5)],
        trades=[Trade(ts=2, symbol="BTC", side="buy", price=1.0, qty=1.0)],
        channel_latency={"api": [LatencySample(ts=2, mean=1.0, p99=2.0, p999=3.0)]},
    )
    frame = _format_sse(delta)
    assert frame.startswith("data: ")
    assert frame.endswith("\n\n")
    assert '"equity": 8.5' in frame
    assert '"api"' in frame

    assert _format_sse(None) == "event: done\ndata: {}\n\n"


def test_config_roots_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/api/config-roots/rustle")
    assert resp.status_code == 401


def test_config_roots_unknown_project_is_404(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/config-roots/bogus")
    assert resp.status_code == 404


def test_config_roots_empty_before_any_added(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/config-roots/rustle")
    assert resp.status_code == 200
    assert resp.json() == {"roots": []}


def test_config_roots_add_persists_and_lists(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir()
    client = make_client(settings, tmp_path)
    login(client)

    resp = client.post("/api/config-roots/rustle", json={"root": str(configs_dir)})
    assert resp.status_code == 200
    assert resp.json() == {"roots": [str(configs_dir)]}

    resp = client.get("/api/config-roots/rustle")
    assert resp.json() == {"roots": [str(configs_dir)]}


def test_config_roots_add_rejects_non_directory(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    client = make_client(settings, tmp_path)
    login(client)

    resp = client.post("/api/config-roots/rustle", json={"root": str(tmp_path / "does-not-exist")})
    assert resp.status_code == 400


def test_config_scan_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/api/config-scan/rustle")
    assert resp.status_code == 401


def test_config_scan_finds_nested_configs_across_roots(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    root_a = tmp_path / "a"
    (root_a / "nested").mkdir(parents=True)
    (root_a / "top.toml").write_text("x = 1")
    (root_a / "nested" / "deep.toml").write_text("y = 2")

    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(root_a)})

    resp = client.get("/api/config-scan/rustle")
    assert resp.status_code == 200
    assert resp.json() == {
        "configs": sorted([str(root_a / "top.toml"), str(root_a / "nested" / "deep.toml")])
    }


def test_config_scan_empty_when_no_roots_configured(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/config-scan/ticktrader")
    assert resp.status_code == 200
    assert resp.json() == {"configs": []}


def test_run_overview_includes_performance_and_market_fields(settings, tmp_path):
    # This run has no health_log.jsonl (see test_live.py for that adapter), so
    # it only covers what trade_log.jsonl drives (pnl, win rate, fills) plus
    # the Market tab's price series, which comes from the independent
    # collector's own data/ tree, not from the trade log above.
    run_dir = tmp_path / "rustle-runs" / "run-1"
    run_dir.mkdir(parents=True)
    config_path = tmp_path / "run-1.toml"
    config_path.write_text(
        '[[multi_symbol.slots]]\nslot_label = "s1"\n[multi_symbol.slots.config]\nsymbol = "XYZ-PERP"\n'
    )
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": "run-1", "run_type": "live", "state": "live", "started_at": 1.0, "ended_at": None,
                "config_path": str(config_path),
            }
        )
    )
    (run_dir / "trade_log.jsonl").write_text(
        json.dumps(
            {
                "slot_id": "s1",
                "timestamp": "09:00:00.000",
                "type": "CONTROL",
                "best_bid": 0.9,
                "best_ask": 1.1,
                "spread": 0.2,
                "trade_price": 1.0,
                "trade_side": "BUY",
                "matched_volume": 1,
                "position": 0,
                "action": "FILLED",
                "pnl": 2.0,
            }
        )
        + "\n"
    )
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    settings.rustle_cwd = tmp_path / "rustle-cwd"
    day = datetime.now().strftime("%Y%m%d")
    tick_dir = settings.rustle_cwd / "data" / "XYZ-PERP" / "tick_data"
    tick_dir.mkdir(parents=True)
    (tick_dir / f"{day}.txt").write_text('09:00:00.500 {"price":1.25,"qty":1,"side":"buy"}\n')
    client = make_client(settings, tmp_path)
    login(client)
    client.app.state.live_manager.poll_once()

    resp = client.get("/api/runs/rustle/run-1/overview")
    body = resp.json()

    assert body["live_tracked"] is True
    [pnl] = body["pnl"]
    assert (pnl["slot"], pnl["realized"], pnl["unrealized"]) == ("s1", 2.0, 0.0)
    [win_rate] = body["win_rates"]
    # A single fill only opens a round trip (order size 1, flat -> flat over
    # 2 fills) - nothing scored as a win/loss yet.
    assert (win_rate["wins"], win_rate["losses"]) == (0, 0)
    assert body["fills"] == [{"ts": pnl["ts"], "slot": "s1", "count": 1}]
    # One chart for the real symbol every "s1"-labeled slot trades, sourced
    # from the collector's own tick file - not a per-slot fake "symbol".
    assert body["symbol_prices"]["XYZ-PERP"][0]["price"] == 1.25


def _filled_row_json(slot: str, timestamp: str, pnl: float) -> str:
    return json.dumps(
        {
            "slot_id": slot,
            "timestamp": timestamp,
            "type": "CONTROL",
            "best_bid": 9.9,
            "best_ask": 10.1,
            "spread": 0.2,
            "trade_price": 10.0,
            "trade_side": "BUY",
            "matched_volume": 1,
            "position": 1,
            "action": "FILLED",
            "pnl": pnl,
        }
    )


def _write_run_with_many_trades(tmp_path: Path, *, count: int) -> None:
    run_dir = tmp_path / "rustle-runs" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({"run_id": "run-1", "run_type": "live", "state": "live", "started_at": 1.0, "ended_at": None})
    )
    rows = [_filled_row_json("s1", f"09:{i:02d}:00.000", float(i)) for i in range(count)]
    (run_dir / "trade_log.jsonl").write_text("\n".join(rows) + "\n")


def test_trades_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/api/runs/rustle/run-1/trades")
    assert resp.status_code == 401


def test_trades_unknown_run_is_404(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/runs/rustle/nope/trades")
    assert resp.status_code == 404


def test_overview_trims_to_fifty_trades_but_full_history_is_pageable(settings, tmp_path):
    _write_run_with_many_trades(tmp_path, count=60)
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    client.app.state.live_manager.poll_once()

    overview = client.get("/api/runs/rustle/run-1/overview").json()
    assert len(overview["trades"]) == 50  # unchanged first-paint shape

    full_history = client.get("/api/runs/rustle/run-1/trades", params={"limit": 60}).json()
    latest_page = client.get("/api/runs/rustle/run-1/trades", params={"limit": 10}).json()
    assert len(full_history) == 60  # all 60 fills survive retention, not just the last 50
    assert latest_page == full_history[-10:]


def test_trades_endpoint_pages_before_a_timestamp(settings, tmp_path):
    _write_run_with_many_trades(tmp_path, count=60)
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    client.app.state.live_manager.poll_once()

    latest = client.get("/api/runs/rustle/run-1/trades", params={"limit": 60}).json()
    cutoff = latest[30]["ts"]

    page = client.get("/api/runs/rustle/run-1/trades", params={"before": cutoff, "limit": 10}).json()
    assert [t["ts"] for t in page] == [t["ts"] for t in latest[20:30]]


def _fake_binary(tmp_path: Path) -> Path:
    """A fake sleep/echo script standing in for the real trading binaries."""
    path = tmp_path / "fake-runner.sh"
    path.write_text("#!/bin/sh\ntrap 'exit 0' TERM\nsleep 30 &\nwait\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met before timeout")


def test_start_run_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.post("/api/runs", json={"project": "rustle", "run_type": "backtest", "config": "x"})
    assert resp.status_code == 401


def test_start_run_rejects_unconfigured_project(settings, tmp_path):
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.post("/api/runs", json={"project": "rustle", "run_type": "backtest", "config": "x"})
    assert resp.status_code == 400


def test_start_run_rejects_invalid_run_type(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.post("/api/runs", json={"project": "rustle", "run_type": "bogus", "config": "x"})
    assert resp.status_code == 400


def test_start_run_missing_config_rejected(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    settings.config_roots_file = tmp_path / "config_roots.json"
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir()
    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(configs_dir)})

    resp = client.post(
        "/api/runs", json={"project": "rustle", "run_type": "backtest", "config": str(configs_dir / "nope.toml")}
    )
    assert resp.status_code == 400


def test_start_run_rejects_config_outside_registered_roots(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    settings.config_roots_file = tmp_path / "config_roots.json"
    (tmp_path / "configs").mkdir()
    outside = tmp_path / "outside" / "strategy.toml"
    outside.parent.mkdir()
    outside.write_text("name = 'x'\n")

    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(tmp_path / "configs")})

    resp = client.post("/api/runs", json={"project": "rustle", "run_type": "backtest", "config": str(outside)})
    assert resp.status_code == 400
    assert "registered" in resp.json()["detail"]


def test_get_config_content_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.get("/api/config/rustle", params={"path": "x"})
    assert resp.status_code == 401


def test_get_config_content_rejects_unregistered_path(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    outside = tmp_path / "outside" / "strategy.toml"
    outside.parent.mkdir()
    outside.write_text("name = 'x'\n")
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.get("/api/config/rustle", params={"path": str(outside)})
    assert resp.status_code == 400


def test_get_config_content_returns_file_text(settings, tmp_path):
    settings.config_roots_file = tmp_path / "config_roots.json"
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir()
    config = configs_dir / "strategy.toml"
    config.write_text("name = 'x'\n")
    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(configs_dir)})

    resp = client.get("/api/config/rustle", params={"path": str(config)})
    assert resp.status_code == 200
    assert resp.json() == {"content": "name = 'x'\n"}


def test_start_run_rejects_invalid_edited_toml(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    settings.config_roots_file = tmp_path / "config_roots.json"
    config = tmp_path / "strategy.toml"
    config.write_text("name = 'x'\n")

    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(tmp_path)})

    resp = client.post(
        "/api/runs",
        json={"project": "rustle", "run_type": "backtest", "config": str(config), "config_content": "not [ toml"},
    )
    assert resp.status_code == 400
    assert "TOML" in resp.json()["detail"]
    assert config.read_text() == "name = 'x'\n"


def test_start_run_with_edited_config_leaves_source_untouched_by_default(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    settings.process_registry_file = tmp_path / "process_registry.json"
    settings.stop_log_file = tmp_path / "stop_events.log"
    settings.config_roots_file = tmp_path / "config_roots.json"
    config = tmp_path / "strategy.toml"
    config.write_text("name = 'x'\n")

    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(tmp_path)})

    resp = client.post(
        "/api/runs",
        json={
            "project": "rustle",
            "run_type": "backtest",
            "config": str(config),
            "config_content": "name = 'edited'\n",
        },
    )
    assert resp.status_code == 200
    run_id = resp.json()["run_id"]
    run_dir = settings.rustle_runs_dir / run_id
    assert (run_dir / "used_config.toml").read_text() == "name = 'edited'\n"
    assert config.read_text() == "name = 'x'\n"
    os.kill(client.app.state.process_registry._procs[f"rustle:{run_id}"].pid, signal.SIGKILL)


def test_start_run_with_save_to_source_overwrites_config_file(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    settings.process_registry_file = tmp_path / "process_registry.json"
    settings.stop_log_file = tmp_path / "stop_events.log"
    settings.config_roots_file = tmp_path / "config_roots.json"
    config = tmp_path / "strategy.toml"
    config.write_text("name = 'x'\n")

    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(tmp_path)})

    resp = client.post(
        "/api/runs",
        json={
            "project": "rustle",
            "run_type": "backtest",
            "config": str(config),
            "config_content": "name = 'edited'\n",
            "save_to_source": True,
        },
    )
    assert resp.status_code == 200
    assert config.read_text() == "name = 'edited'\n"
    run_id = resp.json()["run_id"]
    os.kill(client.app.state.process_registry._procs[f"rustle:{run_id}"].pid, signal.SIGKILL)


def test_start_run_spawns_process_and_appears_in_run_list(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    settings.process_registry_file = tmp_path / "process_registry.json"
    settings.stop_log_file = tmp_path / "stop_events.log"
    settings.config_roots_file = tmp_path / "config_roots.json"
    config = tmp_path / "strategy.toml"
    config.write_text("name = 'x'\n")

    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(tmp_path)})

    resp = client.post("/api/runs", json={"project": "rustle", "run_type": "live", "config": str(config)})
    assert resp.status_code == 200
    body = resp.json()
    assert body["project"] == "rustle"
    assert body["status"] == "live"

    runs_resp = client.get("/api/runs")
    [run] = runs_resp.json()
    assert run["run_id"] == body["run_id"]

    pid = client.app.state.process_registry._procs[f"rustle:{body['run_id']}"].pid
    try:
        client.post(f"/api/runs/rustle/{body['run_id']}/stop")
        _wait_until(lambda: client.app.state.process_registry.reconcile() or not is_pid_alive(pid))
    finally:
        if is_pid_alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_stop_run_requires_session(settings, tmp_path):
    client = make_client(settings, tmp_path)
    resp = client.post("/api/runs/rustle/run-1/stop")
    assert resp.status_code == 401


def test_stop_run_unknown_run_is_404(settings, tmp_path):
    client = make_client(settings, tmp_path)
    login(client)
    resp = client.post("/api/runs/rustle/nope/stop")
    assert resp.status_code == 404


def test_stop_run_sends_sigterm_and_appears_stopped_after_reconcile(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    _bin = str(_fake_binary(tmp_path))
    settings.rustle_cwd = tmp_path
    settings.rustle_backtest_cmd = _bin
    settings.rustle_live_cmd = _bin
    settings.process_registry_file = tmp_path / "process_registry.json"
    settings.stop_log_file = tmp_path / "stop_events.log"
    settings.config_roots_file = tmp_path / "config_roots.json"
    config = tmp_path / "strategy.toml"
    config.write_text("name = 'x'\n")

    client = make_client(settings, tmp_path)
    login(client)
    client.post("/api/config-roots/rustle", json={"root": str(tmp_path)})
    started = client.post("/api/runs", json={"project": "rustle", "run_type": "live", "config": str(config)}).json()
    run_id = started["run_id"]
    pid = client.app.state.process_registry._procs[f"rustle:{run_id}"].pid

    resp = client.post(f"/api/runs/rustle/{run_id}/stop")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}

    def stopped() -> bool:
        runs = {r["run_id"]: r for r in client.get("/api/runs").json()}
        return runs[run_id]["status"] == "stopped"

    try:
        _wait_until(stopped)
    finally:
        if is_pid_alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_trades_endpoint_filters_by_slot_and_overview_flags_low_fill_runs(settings, tmp_path):
    run_dir = tmp_path / "rustle-runs" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({"run_id": "run-1", "run_type": "live", "state": "live", "started_at": 1.0, "ended_at": None})
    )
    rows = [_filled_row_json(slot, f"09:{i:02d}:00.000", float(i)) for i, slot in enumerate(["s1", "s2", "s1"])]
    (run_dir / "trade_log.jsonl").write_text("\n".join(rows) + "\n")
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    client.app.state.live_manager.poll_once()

    assert client.get("/api/runs/rustle/run-1/overview").json()["slot_fills"] is True
    s1 = client.get("/api/runs/rustle/run-1/trades", params={"slot": "s1"}).json()
    assert [t["slot"] for t in s1] == ["s1", "s1"]


def test_claude_compare_endpoint_spawns_and_returns_artifact_link(settings, tmp_path):
    run_dir = tmp_path / "rustle-runs" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "run_type": "live",
                "state": "live",
                "started_at": 1763780000.0,
                "ended_at": None,
                "config_path": str(tmp_path / "configs" / "prod" / "wall_v1.toml"),
            }
        )
    )
    (run_dir / "trade_log.jsonl").write_text(_filled_row_json("s1", "09:00:00.000", 1.5) + "\n")

    fake_claude = tmp_path / "fake-claude.sh"
    fake_claude.write_text(
        "#!/bin/sh\n"
        'echo "Published artifact: https://claude.ai/code/artifact/non-private-123"\n'
    )
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IEXEC)

    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    settings.rustle_cwd = tmp_path
    settings.claude_cmd = str(fake_claude)

    client = make_client(settings, tmp_path)
    login(client)

    resp = client.post("/api/runs/rustle/run-1/claude-compare", json={"window": "auto"})
    assert resp.status_code == 200
    assert resp.json()["run_id"] == "run-1"

    def done() -> bool:
        r = client.get("/api/runs/rustle/run-1/claude-compare")
        return r.status_code == 200 and r.json()["status"] == "succeeded"

    _wait_until(done)
    final = client.get("/api/runs/rustle/run-1/claude-compare").json()
    assert final["artifact_url"] == "https://claude.ai/code/artifact/non-private-123"


def test_runs_date_filter_discovers_historical_day_and_rejects_bad_date(settings, tmp_path):
    rustle_root = tmp_path / "rustle-runs"
    fri_dir = rustle_root / "live_wall_v1" / "20261120"
    fri_dir.mkdir(parents=True)
    fri_log = fri_dir / "trade_log.jsonl"
    fri_log.write_text(_filled_row_json("s1", "09:00:00.000", 6.5) + "\n")
    old = time.time() - 5 * 86400
    os.utime(fri_log, (old, old))
    settings.rustle_runs_dir = rustle_root

    client = make_client(settings, tmp_path)
    login(client)

    assert client.get("/api/runs").json() == []

    resp = client.get("/api/runs", params={"date": "2026-11-20"})
    assert resp.status_code == 200
    [run] = resp.json()
    assert run["run_id"] == "live_wall_v1__20261120"
    assert run["pnl"] == 6.5

    # Detail overview also resolves the historical run
    ov = client.get("/api/runs/rustle/live_wall_v1__20261120/overview")
    assert ov.status_code == 200
    assert ov.json()["pnl"][0]["realized"] == 6.5

    bad = client.get("/api/runs", params={"date": "not-a-date"})
    assert bad.status_code == 400


def test_pnl_reports_endpoints_build_join_and_filter_by_date(settings, tmp_path):
    rustle_cwd = tmp_path / "rustle"
    rustle_root = rustle_cwd / "logs"
    settings.rustle_cwd = rustle_cwd
    settings.rustle_runs_dir = rustle_root
    settings.pnl_reports_file = tmp_path / "pnl_reports.json"

    for name in ("wall_v1_live_test11", "wall_v1_live_test12"):
        cfg = rustle_cwd / "configs" / "prod" / f"{name}.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            'data_dir = "data"\nfrom_date = "20261120"\nto_date = "20261120"\n'
            '[multi_symbol]\nsymbols = ["41I1GC000"]\n'
            '[[multi_symbol.slots]]\nslot_label = "s1"\n'
            '[multi_symbol.slots.config]\nsymbol = "41I1GC000"\n'
        )

    for folder, ts, pnl in [
        ("live_wall_v1_live_test11", "09:15:00.000", 2.0),
        ("bt_wall_v1_live_test11", "09:15:00.000", 2.5),
        ("live_wall_v1_live_test12", "13:15:00.000", 1.5),
        ("bt_wall_v1_live_test12", "13:15:00.000", 3.0),
    ]:
        d = rustle_root / folder / "20261120"
        d.mkdir(parents=True)
        (d / "trade_log.jsonl").write_text(_filled_row_json("s1", ts, pnl) + "\n")

    client = make_client(settings, tmp_path)
    login(client)

    resp = client.post(
        "/api/pnl-reports",
        json={
            "run_ids": [
                "live_wall_v1_live_test11__20261120",
                "live_wall_v1_live_test12__20261120",
            ],
            "window": "auto",
        },
    )
    assert resp.status_code == 200
    report_id = resp.json()["report_id"]

    def done() -> bool:
        r = client.get(f"/api/pnl-reports/{report_id}")
        return r.status_code == 200 and r.json()["status"] == "succeeded"

    _wait_until(done)
    rep = client.get(f"/api/pnl-reports/{report_id}").json()
    assert rep["summary"]["live"]["pnl"] == 3.5
    assert rep["summary"]["bt"]["pnl"] == 5.5
    assert rep["summary"]["gap_live_minus_bt"] == -2.0

    by_date = client.get("/api/pnl-reports", params={"date": "2026-11-20"}).json()
    assert [r["report_id"] for r in by_date] == [report_id]
    assert client.get("/api/pnl-reports", params={"date": "2026-11-19"}).json() == []

    del_resp = client.delete(f"/api/pnl-reports/{report_id}")
    assert del_resp.status_code == 200
    assert client.get(f"/api/pnl-reports/{report_id}").status_code == 404





def test_overview_turns_off_slot_fills_above_the_limit(settings, tmp_path, monkeypatch):
    monkeypatch.setattr("signal_deck.app.SLOT_FILLS_LIMIT", 10)
    _write_run_with_many_trades(tmp_path, count=11)
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    client.app.state.live_manager.poll_once()

    assert client.get("/api/runs/rustle/run-1/overview").json()["slot_fills"] is False


def test_run_market_endpoint_loads_full_day_separately_from_overview(settings, tmp_path):
    run_dir = tmp_path / "rustle-runs" / "spread_mm_v2_live2" / "20261120"
    run_dir.mkdir(parents=True)
    (run_dir / "trade_log.jsonl").write_text("")

    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    settings.rustle_cwd = tmp_path / "rustle-cwd"
    (settings.rustle_cwd / "configs").mkdir(parents=True)
    (settings.rustle_cwd / "configs" / "spread_mm_v2_live2.toml").write_text(
        '[multi_symbol]\nsymbols = ["VN30F1M"]\n'
    )
    tick_dir = settings.rustle_cwd / "data" / "41I1GC000" / "tick_data"
    tick_dir.mkdir(parents=True)
    (tick_dir / "20261120.txt").write_text(
        '09:00:00.100 {"price":1850.0,"qty":1,"side":"buy"}\n'
        '09:00:00.700 {"price":1850.5,"qty":2,"side":"sell"}\n'
        '14:29:00.000 {"price":1860.0,"qty":1,"side":"buy"}\n'
    )

    client = make_client(settings, tmp_path)
    login(client)

    ov_resp = client.get("/api/runs/rustle/spread_mm_v2_live2__20261120/overview?include_market=false")
    assert ov_resp.status_code == 200
    assert ov_resp.json()["symbol_prices"] == {}

    mkt_resp = client.get("/api/runs/rustle/spread_mm_v2_live2__20261120/market")
    assert mkt_resp.status_code == 200
    pts = mkt_resp.json()["symbol_prices"]["41I1GC000"]
    assert [p["price"] for p in pts] == [1850.5, 1860.0]
