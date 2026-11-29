from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from signal_deck.sources.ticktrader import (
    TickTraderLatencyAdapter,
    TickTraderOrdersAdapter,
    TickTraderTradeLogAdapter,
)

TRADE_FIXTURE = Path(__file__).parent / "fixtures" / "ticktrader_trade_log.csv"
LATENCY_FIXTURE = Path(__file__).parent / "fixtures" / "ticktrader_latency.jsonl"
ORDERS_FIXTURE = Path(__file__).parent / "fixtures" / "ticktrader_multi_orders.jsonl"


def _orders_adapter(tmp_path: Path, **kwargs) -> TickTraderOrdersAdapter:
    path = tmp_path / "orders.txt"
    path.write_bytes(ORDERS_FIXTURE.read_bytes())
    kwargs.setdefault("run_date", "20261112")
    kwargs.setdefault("fee_per_contract", 0.1)
    kwargs.setdefault("fills_utc", True)
    return TickTraderOrdersAdapter(path, **kwargs)


def test_orders_adapter_realizes_pnl_per_slot_round_trip(tmp_path: Path):
    # s_a and s_b share the MAIN leg. Realized PnL comes from each slot's own
    # flat-to-flat round trip, not from one average-cost position per symbol:
    # s_a's MAIN short (200.0) must not be blended with s_b's (200.5).
    result = _orders_adapter(tmp_path).tail()

    latest = {p.slot: p for p in result.pnl}
    assert latest["s_a"].realized == pytest.approx(0.5 - 4 * 0.1)
    assert latest["s_b"].realized == 0.0  # still open: nothing realized
    assert result.equity[-1].equity == pytest.approx(0.1)

    rates = {w.slot: w for w in result.win_rates}
    assert (rates["s_a"].wins, rates["s_a"].losses, rates["s_a"].open) == (1, 0, False)
    assert (rates["s_b"].wins, rates["s_b"].losses, rates["s_b"].open) == (0, 0, True)


def test_orders_adapter_labels_trades_by_slot_and_counts_partial_fills(tmp_path: Path):
    result = _orders_adapter(tmp_path).tail()

    by_slot = {}
    for trade in result.trades:
        by_slot.setdefault(trade.slot, []).append((trade.symbol, trade.side, trade.qty, trade.price))
    assert by_slot["s_a"] == [
        ("FA", "buy", 1.0, 100.0),
        ("MAIN", "sell", 1.0, 200.0),
        ("FA", "sell", 1.0, 101.0),
        ("MAIN", "buy", 1.0, 200.5),
    ]
    # A 2-lot order filled in two reports, each carrying its own increment.
    assert by_slot["s_b"] == [
        ("FB", "buy", 1.0, 50.0),
        ("FB", "buy", 1.0, 50.2),
        ("MAIN", "sell", 2.0, 200.5),
    ]
    assert sum(f.count for f in result.fills if f.slot == "s_b") == 4
    # Each fill carries its own fee, fee_per_contract x that fill's qty.
    assert [t.fee for t in result.trades if t.slot == "s_b"] == pytest.approx([0.1, 0.1, 0.2])


def test_orders_adapter_reads_live_fill_timestamps_as_utc(tmp_path: Path):
    # Live fill reports come off the broker stream stamped with utcnow().
    first_fill = _orders_adapter(tmp_path).tail().trades[0]
    assert first_fill.ts == datetime(2026, 11, 12, 2, 0, 0, 100000, tzinfo=timezone.utc).timestamp()

    backtest_fill = _orders_adapter(tmp_path, fills_utc=False).tail().trades[0]
    assert backtest_fill.ts == datetime(2026, 11, 12, 2, 0, 0, 100000).timestamp()


def test_orders_adapter_emits_carried_open_slots_before_any_fills(tmp_path: Path):
    path = tmp_path / "orders.txt"
    path.write_bytes(b"")
    carry = {
        "pos": {
            "slot_a": {"41I1GC000": 1.0, "41I1H1000": -1.0},
            "slot_b": {"41I1GC000": 1.0, "41I1H1000": -1.0},
            "slot_flat": {"41I1GC000": 0.0},
        },
        "cash": {"slot_a": -1.1, "slot_b": -0.5},
        "owner": {},
    }
    adapter = TickTraderOrdersAdapter(path, run_date="20261123", fills_utc=True, carry=carry)

    first = adapter.tail()
    assert [(w.slot, w.wins, w.losses, w.open) for w in first.win_rates] == [
        ("slot_a", 0, 0, True),
        ("slot_b", 0, 0, True),
    ]
    # Emitted once on first tail, not repeated on subsequent idle polls.
    assert adapter.tail().win_rates == []


def test_orders_adapter_carried_slot_closing_in_first_tail_ends_closed(tmp_path: Path):
    path = tmp_path / "orders.txt"
    closes = ORDERS_FIXTURE.read_text().splitlines(keepends=True)[14:]  # s_a's exit + hedge
    path.write_text("".join(closes))
    carry = {
        "pos": {
            "s_a": {"FA": 1.0, "MAIN": -1.0},
            "s_still_open": {"FA": 1.0, "MAIN": -1.0},
        },
        "cash": {"s_a": 100.0, "s_still_open": 100.0},
        "owner": {},
    }
    adapter = TickTraderOrdersAdapter(path, run_date="20261112", fee_per_contract=0.1, fills_utc=True, carry=carry)

    result = adapter.tail()
    latest = {w.slot: w for w in result.win_rates}
    assert (latest["s_a"].wins, latest["s_a"].losses, latest["s_a"].open) == (1, 0, False)
    assert (latest["s_still_open"].wins, latest["s_still_open"].losses, latest["s_still_open"].open) == (0, 0, True)


def test_normalizes_trade_and_pnl_rows(tmp_path: Path):
    path = tmp_path / "trade_log.csv"
    path.write_bytes(TRADE_FIXTURE.read_bytes())
    adapter = TickTraderTradeLogAdapter(path, symbol="XYZ-PERP", default_slot="slot_0")

    result = adapter.tail()

    assert len(result.trades) == 2
    buy, sell = result.trades
    assert buy.symbol == "XYZ-PERP"
    assert buy.side == "buy"
    assert buy.price == 100.1
    assert buy.qty == 5.0
    assert buy.slot == "slot_0"
    assert sell.side == "sell"
    assert sell.price == 100.3

    prices = result.symbol_prices["XYZ-PERP"]
    assert len(prices) == 2
    assert prices[0].trade == buy
    assert prices[1].trade == sell

    assert [p.realized for p in result.pnl] == [0.0, 0.0, 1.0]  # TICK row + 2 TRADE rows
    assert [f.count for f in result.fills] == [5, 5]
    assert [e.equity for e in result.equity] == [0.0, 0.0, 1.0]  # single slot, no unrealized in the fixture


def test_equity_sums_latest_realized_plus_unrealized_across_slots(tmp_path: Path):
    path = tmp_path / "trade_log.csv"
    path.write_text(
        "\n".join(
            [
                "slot_id,timestamp,type,trade_price,trade_side,matched_volume,pnl,unrealized_pnl",
                "s1,09:00:00.000,TRADE,100.0,BUY,1,2.0,0.5",
                "s2,09:00:01.000,TRADE,100.0,BUY,1,3.0,0.0",
                "s1,09:00:02.000,TRADE,100.0,SELL,1,4.0,0.0",  # s1 updates, s2's last value carries forward
            ]
        )
        + "\n"
    )
    adapter = TickTraderTradeLogAdapter(path, symbol="XYZ-PERP")

    result = adapter.tail()

    assert [e.equity for e in result.equity] == [2.5, 5.5, 7.0]


def test_fill_type_rows_are_normalized_like_trade_rows(tmp_path: Path):
    path = tmp_path / "trade_log.csv"
    header, tick, buy, _ = TRADE_FIXTURE.read_text().splitlines()
    fill_row = buy.replace("TRADE", "FILL", 1)
    path.write_text("\n".join([header, tick, fill_row]) + "\n")
    adapter = TickTraderTradeLogAdapter(path, symbol="XYZ-PERP")

    result = adapter.tail()

    assert len(result.trades) == 1
    assert [f.count for f in result.fills] == [5]


def test_malformed_row_with_wrong_column_count_is_skipped(tmp_path: Path):
    header, tick, buy, _ = TRADE_FIXTURE.read_text().splitlines()
    path = tmp_path / "trade_log.csv"
    path.write_text("\n".join([header, tick, "not,enough,columns", buy]) + "\n")
    adapter = TickTraderTradeLogAdapter(path, symbol="XYZ-PERP")

    result = adapter.tail()

    assert len(result.trades) == 1  # malformed row skipped, valid rows still parsed


def test_trade_log_chunked_feed_matches_single_feed(tmp_path: Path):
    content = TRADE_FIXTURE.read_bytes()

    whole_path = tmp_path / "whole.csv"
    whole_path.write_bytes(content)
    whole_result = TickTraderTradeLogAdapter(whole_path, symbol="XYZ-PERP").tail()

    chunked_path = tmp_path / "chunked.csv"
    chunked_path.write_bytes(b"")
    chunked_adapter = TickTraderTradeLogAdapter(chunked_path, symbol="XYZ-PERP")
    midpoint = len(content) // 2
    combined_trades = []
    for chunk in (content[:midpoint], content[midpoint:]):
        with chunked_path.open("ab") as f:
            f.write(chunk)
        combined_trades.extend(chunked_adapter.tail().trades)

    assert combined_trades == whole_result.trades


def test_trade_row_cut_mid_write_is_not_parsed_until_complete(tmp_path: Path):
    lines = TRADE_FIXTURE.read_bytes().splitlines(keepends=True)
    path = tmp_path / "trade_log.csv"
    path.write_bytes(b"")
    adapter = TickTraderTradeLogAdapter(path, symbol="XYZ-PERP")

    with path.open("ab") as f:
        f.write(lines[0])  # header
        f.write(lines[1])  # TICK row
        second_trade_row = lines[2]
        f.write(second_trade_row[: len(second_trade_row) // 2])  # cut mid-write
    mid_write = adapter.tail()
    assert mid_write.trades == []

    with path.open("ab") as f:
        f.write(second_trade_row[len(second_trade_row) // 2 :])
    completed = adapter.tail()
    assert len(completed.trades) == 1


def test_normalizes_latency_samples(tmp_path: Path):
    path = tmp_path / "latency.jsonl"
    path.write_bytes(LATENCY_FIXTURE.read_bytes())
    adapter = TickTraderLatencyAdapter(path, channel="api")

    result = adapter.tail()

    samples = result.channel_latency["api"]
    assert len(samples) == 3
    last = samples[-1]
    assert last.mean == 20.0
    assert last.p99 == 30.0
    assert last.p999 == 30.0


def test_latency_chunked_feed_matches_single_feed(tmp_path: Path):
    content = LATENCY_FIXTURE.read_bytes()

    whole_path = tmp_path / "whole.jsonl"
    whole_path.write_bytes(content)
    whole_result = TickTraderLatencyAdapter(whole_path, channel="api").tail()

    chunked_path = tmp_path / "chunked.jsonl"
    chunked_path.write_bytes(b"")
    chunked_adapter = TickTraderLatencyAdapter(chunked_path, channel="api")
    midpoint = len(content) // 2
    combined_samples = []
    for chunk in (content[:midpoint], content[midpoint:]):
        with chunked_path.open("ab") as f:
            f.write(chunk)
        combined_samples.extend(chunked_adapter.tail().channel_latency.get("api", []))

    assert combined_samples == whole_result.channel_latency["api"]


def test_latency_line_cut_mid_write_is_not_parsed_until_complete(tmp_path: Path):
    lines = LATENCY_FIXTURE.read_bytes().splitlines(keepends=True)
    path = tmp_path / "latency.jsonl"
    path.write_bytes(b"")
    adapter = TickTraderLatencyAdapter(path, channel="api")

    first_line = lines[0]
    with path.open("ab") as f:
        f.write(first_line[: len(first_line) // 2])
    mid_write = adapter.tail()
    assert mid_write.channel_latency == {}

    with path.open("ab") as f:
        f.write(first_line[len(first_line) // 2 :])
    completed = adapter.tail()
    assert len(completed.channel_latency["api"]) == 1


def test_latency_adapter_buckets_multiple_samples_within_same_second(tmp_path: Path):
    path = tmp_path / "latency.jsonl"
    path.write_text(
        "\n".join(
            [
                '{"ts": "2026-05-12T09:00:01.100+07:00", "duration_ms": 10.0}',
                '{"ts": "2026-05-12T09:00:01.500+07:00", "duration_ms": 20.0}',
                '{"ts": "2026-05-12T09:00:01.900+07:00", "duration_ms": 30.0}',
                '{"ts": "2026-05-12T09:00:02.200+07:00", "duration_ms": 40.0}',
            ]
        )
        + "\n"
    )
    adapter = TickTraderLatencyAdapter(path, channel="data")

    result = adapter.tail()

    samples = result.channel_latency["data"]
    assert len(samples) == 2
    assert samples[0].mean == 20.0
    assert samples[0].p99 == 30.0
    assert samples[1].mean == 25.0
    assert samples[1].p99 == 40.0
