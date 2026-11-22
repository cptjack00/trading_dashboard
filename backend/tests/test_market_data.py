from __future__ import annotations

from datetime import datetime
from pathlib import Path

from signal_deck.sources.market_data import (
    MarketTickAdapter,
    read_bucketed_market_prices,
    resolve_futures_alias,
)


def _epoch(day: str, timestamp: str) -> float:
    return datetime.strptime(f"{day} {timestamp}", "%Y%m%d %H:%M:%S.%f").timestamp()


def test_tails_price_from_collector_tick_lines(tmp_path: Path):
    path = tmp_path / "20260828.txt"
    path.write_text(
        '09:00:00.100 {"price":1988.5,"qty":1,"side":"buy","ts":1.0}\n'
        '09:00:00.600 {"price":1989.0,"qty":2,"side":"sell"}\n'
    )
    adapter = MarketTickAdapter(path, symbol="41I1G9000", day="20260828")

    result = adapter.tail()

    prices = result.symbol_prices["41I1G9000"]
    assert [p.price for p in prices] == [1988.5, 1989.0]
    assert prices[0].ts == _epoch("20260828", "09:00:00.100")
    assert all(p.trade is None for p in prices)


def test_lines_missing_price_or_malformed_json_are_skipped(tmp_path: Path):
    path = tmp_path / "20260828.txt"
    path.write_text(
        '09:00:00.100 {"price":1.0,"qty":1,"side":"buy"}\n'
        "09:00:00.200 not-json\n"
        '09:00:00.300 {"qty":1,"side":"buy"}\n'
    )
    adapter = MarketTickAdapter(path, symbol="S", day="20260828")

    result = adapter.tail()

    assert [p.price for p in result.symbol_prices["S"]] == [1.0]


def test_tail_lines_limit_seeks_near_eof_for_large_tick_file(tmp_path: Path):
    path = tmp_path / "20260828.txt"
    rows = [
        f'09:{(i // 60) % 60:02d}:{i % 60:02d}.000 {{"price":{1000.0 + i},"qty":1,"side":"buy"}}'
        for i in range(1000)
    ]
    path.write_text("\n".join(rows) + "\n")
    adapter = MarketTickAdapter(path, symbol="S", day="20260828", tail_lines_limit=50)

    result = adapter.tail()

    prices = result.symbol_prices["S"]
    assert 50 <= len(prices) < 500
    assert prices[-1].price == 1999.0


def test_resolve_futures_alias_handles_delivery_roll_and_tet_holiday():
    # Nov 19, 2026 is the third Thursday (delivery day): F1M is still Nov (GB).
    assert resolve_futures_alias("VN30F1M", "20261119") == "41I1GB000"
    assert resolve_futures_alias("VN30F2M", "20261119") == "41I1GC000"
    assert resolve_futures_alias("VN30F1Q", "20261119") == "41I1H3000"
    assert resolve_futures_alias("VN30F2Q", "20261119") == "41I1H6000"

    # Nov 20, 2026 (session after delivery): F1M rolls to Dec (GC), F2M to Jan 2027 (H1).
    assert resolve_futures_alias("VN30F1M", "20261120") == "41I1GC000"
    assert resolve_futures_alias("VN30F2M", "20261120") == "41I1H1000"
    assert resolve_futures_alias("VN100F1M", "20261120") == "41I2GC000"

    # Feb 19, 2026 (third Thursday) was Tet holiday, so delivery stepped back to Feb 13:
    # by Feb 19 F1M has already rolled to Mar (G3).
    assert resolve_futures_alias("VN30F1M", "20260219") == "41I1G3000"
    assert resolve_futures_alias("41I1GC000", "20261120") is None


def test_read_bucketed_market_prices_keeps_full_day_at_1s_resolution(tmp_path: Path):
    path = tmp_path / "20260828.txt"
    # 700 distinct seconds (exceeding the old 500-tick cap) with two ticks per second.
    rows = []
    for i in range(700):
        mm = (i // 60) % 60
        ss = i % 60
        rows.append(f'09:{mm:02d}:{ss:02d}.100 {{"price":{1000.0 + i},"qty":1,"side":"buy"}}')
        rows.append(f'09:{mm:02d}:{ss:02d}.800 {{"price":{2000.0 + i},"qty":1,"side":"sell"}}')
    path.write_text("\n".join(rows) + "\n")

    points = read_bucketed_market_prices(path, symbol="41I1G9000", day="20260828", bucket_seconds=1)

    assert len(points) == 700
    assert points[0].price == 2000.0
    assert points[-1].price == 2699.0
