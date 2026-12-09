from __future__ import annotations

import json
import stat
import tomllib
from pathlib import Path

from signal_deck.pnl_report import (
    PnLReportManager,
    check_configs_slots_identical,
    make_throwaway_backtest_config,
)


def _row(slot: str, ts: str, action: str, pnl: float) -> str:
    return json.dumps(
        {
            "slot_id": slot,
            "timestamp": ts,
            "type": "CONTROL",
            "best_bid": 100.0,
            "best_ask": 100.2,
            "spread": 0.2,
            "trade_price": 100.1,
            "trade_side": "BUY",
            "matched_volume": 1,
            "position": 0,
            "action": action,
            "pnl": pnl,
        }
    )


def _write_prod_config(path: Path, *, symbol: str = "41I1GC000", with_memory: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mem_block = (
        '\n[multi_symbol.slots.config.memory]\ncheckpoint_key = "live_slot_1"\n'
        if with_memory
        else ""
    )
    path.write_text(
        f'data_dir = "data"\nfrom_date = "20261101"\nto_date = "20261101"\n'
        f'[multi_symbol]\nsymbols = ["{symbol}"]\n'
        f'[[multi_symbol.slots]]\nslot_label = "s1"\n'
        f'[multi_symbol.slots.config]\nsymbol = "{symbol}"\nentry_offset = 6\n'
        f"{mem_block}"
        f'[[multi_symbol.slots]]\nslot_label = "s2"\n'
        f'[multi_symbol.slots.config]\nsymbol = "{symbol}"\nentry_offset = 7\n'
    )


def test_make_throwaway_backtest_config_strips_memory_and_pins_date(tmp_path: Path):
    rustle_cwd = tmp_path / "rustle"
    prod_cfg = rustle_cwd / "configs" / "prod" / "wall_v1_live_test12.toml"
    _write_prod_config(prod_cfg, with_memory=True)

    out_dir = tmp_path / "scratch"
    data_dir = tmp_path / "data"
    generated = make_throwaway_backtest_config(
        source_config=prod_cfg,
        run_date="20261120",
        data_dir=data_dir,
        out_dir=out_dir,
        rustle_cwd=rustle_cwd,
    )

    assert generated.name == "bt_wall_v1_live_test12.toml"
    text = generated.read_text()
    assert "checkpoint_key" not in text
    assert "config.memory" not in text
    assert 'from_date = "20261120"' in text
    assert 'to_date = "20261120"' in text

    identical, diffs = check_configs_slots_identical([prod_cfg, generated])
    assert identical is True
    assert diffs == []


def test_single_and_joined_multi_window_live_vs_backtest_report(tmp_path: Path):
    rustle_cwd = tmp_path / "rustle"
    rustle_root = rustle_cwd / "logs"

    # Two configs sharing identical slots (morning session test11, afternoon session test12)
    _write_prod_config(rustle_cwd / "configs" / "prod" / "wall_v1_live_test11.toml")
    _write_prod_config(rustle_cwd / "configs" / "prod" / "wall_v1_live_test12.toml")

    # Segment 1 (morning: 09:00..11:30)
    live11 = rustle_root / "live_wall_v1_live_test11" / "20261120"
    live11.mkdir(parents=True)
    (live11 / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:30:00.000", "FILLED", 2.0),
                _row("s2", "10:15:00.000", "FILLED", -0.5),
                _row("s1", "11:29:00.000", "FILLED", 3.5),
            ]
        )
        + "\n"
    )
    bt11 = rustle_root / "bt_wall_v1_live_test11" / "20261120"
    bt11.mkdir(parents=True)
    (bt11 / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:30:00.000", "FILLED", 2.5),
                _row("s2", "10:15:00.000", "FILLED", 0.5),
                _row("s1", "11:29:00.000", "FILLED", 4.5),
            ]
        )
        + "\n"
    )

    # Segment 2 (afternoon: 13:00..14:30)
    # Note: bt12 ran full day (has morning fills before 13:00), while live12 started at 13:00!
    # The window delta baseline must subtract bt12's pre-13:00 cumulative PnL automatically.
    live12 = rustle_root / "live_wall_v1_live_test12" / "20261120"
    live12.mkdir(parents=True)
    (live12 / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "13:00:00.000", "OPEN", 0.0),
                _row("s1", "13:20:00.000", "FILLED", 1.5),
                _row("s2", "14:10:00.000", "FILLED", 1.0),
            ]
        )
        + "\n"
    )
    bt12 = rustle_root / "bt_wall_v1_live_test12" / "20261120"
    bt12.mkdir(parents=True)
    (bt12 / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "10:00:00.000", "FILLED", 10.0),  # pre-13:00 baseline = 10.0
                _row("s1", "13:20:00.000", "FILLED", 12.0),  # afternoon delta = +2.0
                _row("s2", "14:10:00.000", "FILLED", 1.5),   # afternoon delta = +1.5
            ]
        )
        + "\n"
    )

    mgr = PnLReportManager(
        reports_file=tmp_path / "pnl_reports.json",
        rustle_root=rustle_root,
        rustle_cwd=rustle_cwd,
    )

    # Pass afternoon before morning to verify chronological sorting & stitching
    rep = mgr.create_report(
        run_ids=[
            "live_wall_v1_live_test12__20261120",
            "live_wall_v1_live_test11__20261120",
        ],
        window="auto",
        run_async=False,
    )

    assert rep["status"] == "succeeded", rep.get("error")
    assert rep["date"] == "20261120"
    assert rep["identical_slots"] is True
    assert len(rep["segments"]) == 2
    assert rep["segments"][0]["config_name"] == "wall_v1_live_test11"
    assert rep["segments"][1]["config_name"] == "wall_v1_live_test12"

    # Morning Live: s1=+3.5, s2=-0.5 -> +3.0; Afternoon Live: s1=+1.5, s2=+1.0 -> +2.5; Total Live = +5.5
    # Morning BT: s1=+4.5, s2=+0.5 -> +5.0; Afternoon BT: s1=+(12-10)=+2.0, s2=+1.5 -> +3.5; Total BT = +8.5
    assert rep["summary"]["live"]["pnl"] == 5.5
    assert rep["summary"]["bt"]["pnl"] == 8.5
    assert rep["summary"]["gap_live_minus_bt"] == -3.0

    # Slot breakdown combines both windows accurately
    assert rep["slots"]["s1"]["pnl_live"] == 5.0
    assert rep["slots"]["s1"]["pnl_bt"] == 6.5
    assert rep["slots"]["s2"]["pnl_live"] == 0.5
    assert rep["slots"]["s2"]["pnl_bt"] == 2.0

    # Stitched chart ends at cumulative totals
    assert rep["chart"]["live"][-1]["pnl"] == 5.5
    assert rep["chart"]["bt"][-1]["pnl"] == 8.5

    # Filtering by date returns the saved report
    assert len(mgr.list_reports(date="2026-11-20")) == 1
    assert len(mgr.list_reports(date="2026-11-19")) == 0


def test_auto_replay_when_backtest_log_missing(tmp_path: Path):
    rustle_cwd = tmp_path / "rustle"
    rustle_root = rustle_cwd / "logs"
    _write_prod_config(rustle_cwd / "configs" / "prod" / "wall_v1_live_test99.toml")

    live99 = rustle_root / "live_wall_v1_live_test99" / "20261120"
    live99.mkdir(parents=True)
    (live99 / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:10:00.000", "FILLED", 1.25),
            ]
        )
        + "\n"
    )

    # Fake tt-replay binary that reads the generated bt_wall_v1_live_test99.toml and writes bt log
    fake_replay = tmp_path / "fake-replay.sh"
    bt_out_dir = rustle_root / "bt_wall_v1_live_test99" / "20261120"
    fake_replay.write_text(
        "#!/bin/sh\n"
        f'cp "$1" "{tmp_path}/seen.toml"\n'
        f'mkdir -p "{bt_out_dir}"\n'
        f"cat << 'EOF' > \"{bt_out_dir}/trade_log.jsonl\"\n"
        f'{_row("s1", "09:00:00.000", "OPEN", 0.0)}\n'
        f'{_row("s1", "09:10:00.000", "FILLED", 2.0)}\n'
        "EOF\n"
    )
    fake_replay.chmod(fake_replay.stat().st_mode | stat.S_IEXEC)

    mgr = PnLReportManager(
        reports_file=tmp_path / "pnl_reports.json",
        rustle_root=rustle_root,
        rustle_cwd=rustle_cwd,
        rustle_backtest_cmd=str(fake_replay),
        ticktrader_cwd=tmp_path,
    )

    rep = mgr.create_report(
        run_ids=["live_wall_v1_live_test99__20261120"],
        window="auto",
        run_async=False,
    )
    assert rep["status"] == "succeeded", rep.get("error")
    assert rep["summary"]["live"]["pnl"] == 1.25
    assert rep["summary"]["bt"]["pnl"] == 2.0
    assert any("Generated checkpoint-free backtest replay" in n for n in rep["notes"])
    # The replay reads the live config's own data_dir ("data" under rustle's
    # cwd), not TickTrader-para's tree from ticktrader_cwd.
    seen = tomllib.loads((tmp_path / "seen.toml").read_text())
    assert seen["data_dir"] == str((rustle_cwd / "data").resolve())


def test_shadow_bar_portfolio_resolves_fwd_replay_without_throwaway_replay(tmp_path: Path):
    rustle_cwd = tmp_path / "rustle"
    rustle_root = rustle_cwd / "logs"
    _write_prod_config(rustle_cwd / "configs" / "bar_portfolio_v3_lowpbo.toml")

    shadow_dir = rustle_root / "shadow_bar_portfolio_v3_lowpbo" / "20261127"
    shadow_dir.mkdir(parents=True)
    (shadow_dir / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:30:00.000", "FILLED", 3.5),
            ]
        )
        + "\n"
    )

    fwd_dir = rustle_root / "bar_portfolio_v3_lowpbo_fwd" / "20261127"
    fwd_dir.mkdir(parents=True)
    (fwd_dir / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:30:00.000", "FILLED", 4.0),
            ]
        )
        + "\n"
    )

    mgr = PnLReportManager(
        reports_file=tmp_path / "pnl_reports.json",
        rustle_root=rustle_root,
        rustle_cwd=rustle_cwd,
        rustle_backtest_cmd=None,
    )

    rep = mgr.create_report(
        run_ids=["shadow_bar_portfolio_v3_lowpbo__20261127"],
        window="auto",
        run_async=False,
    )
    assert rep["status"] == "succeeded", rep.get("error")
    assert rep["summary"]["live"]["pnl"] == 3.5
    assert rep["summary"]["bt"]["pnl"] == 4.0
    assert rep["summary"]["label_live"] == "shadow_bar_portfolio_v3_lowpbo"
    assert rep["summary"]["label_bt"] == "bar_portfolio_v3_lowpbo_fwd"
    assert not any("Generated checkpoint-free backtest replay" in n for n in rep["notes"])


def test_fwd_replay_takes_precedence_over_stale_bt_replay(tmp_path: Path):
    rustle_cwd = tmp_path / "rustle"
    rustle_root = rustle_cwd / "logs"
    _write_prod_config(rustle_cwd / "configs" / "bar_portfolio_v3_lowpbo.toml")

    shadow_dir = rustle_root / "shadow_bar_portfolio_v3_lowpbo" / "20261127"
    shadow_dir.mkdir(parents=True)
    (shadow_dir / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:30:00.000", "FILLED", 3.5),
            ]
        )
        + "\n"
    )

    fwd_dir = rustle_root / "bar_portfolio_v3_lowpbo_fwd" / "20261127"
    fwd_dir.mkdir(parents=True)
    (fwd_dir / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:30:00.000", "FILLED", 4.0),
            ]
        )
        + "\n"
    )

    bt_dir = rustle_root / "bt_bar_portfolio_v3_lowpbo" / "20261127"
    bt_dir.mkdir(parents=True)
    (bt_dir / "trade_log.jsonl").write_text(
        "\n".join(
            [
                _row("s1", "09:00:00.000", "OPEN", 0.0),
                _row("s1", "09:30:00.000", "FILLED", 99.0),
            ]
        )
        + "\n"
    )

    mgr = PnLReportManager(
        reports_file=tmp_path / "pnl_reports.json",
        rustle_root=rustle_root,
        rustle_cwd=rustle_cwd,
        rustle_backtest_cmd=None,
    )

    rep = mgr.create_report(
        run_ids=["shadow_bar_portfolio_v3_lowpbo__20261127"],
        window="auto",
        run_async=False,
    )
    assert rep["status"] == "succeeded", rep.get("error")
    assert rep["summary"]["bt"]["pnl"] == 4.0
    assert rep["summary"]["label_bt"] == "bar_portfolio_v3_lowpbo_fwd"
