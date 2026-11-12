"""Sealed (`#SIGNAL-DECK-ENC-V1`) trade logs, decrypted with a configured age identity.

`fixtures/rustle_sample.sealed.jsonl` is `rustle_sample.jsonl` sealed by rustle's
real writer (`tt_log::LineSealSink`) to `fixtures/sealed_test_only.key`, a
throwaway identity made for this fixture. So these check the reader against
what the trading engine actually writes.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from signal_deck.sources import sealed
from signal_deck.sources.base import is_locked
from signal_deck.sources.rustle import RustleAdapter

FIXTURES = Path(__file__).parent / "fixtures"
SEALED = FIXTURES / "rustle_sample.sealed.jsonl"
PLAIN = FIXTURES / "rustle_sample.jsonl"
CONFIG = FIXTURES / "rustle_sample_config.toml"
KEY = FIXTURES / "sealed_test_only.key"

pytestmark = pytest.mark.skipif(shutil.which("age") is None, reason="needs the age CLI")


@pytest.fixture
def identity():
    sealed.set_identity(KEY)
    yield KEY
    sealed.set_identity(None)


def _parsed(path: Path):
    return RustleAdapter(path, config_path=CONFIG).tail()


def test_sealed_log_parses_exactly_like_its_plaintext(identity):
    got, want = _parsed(SEALED), _parsed(PLAIN)
    assert got.trades and got.trades == want.trades
    assert got.pnl == want.pnl
    assert got.fills == want.fills
    assert got.equity == want.equity


def test_locked_only_when_it_cannot_be_read(tmp_path: Path, identity):
    assert is_locked(SEALED) is False
    assert is_locked(PLAIN) is False

    wrong = tmp_path / "wrong.key"
    subprocess.run(["age-keygen", "-o", str(wrong)], check=True, capture_output=True)
    sealed.set_identity(wrong)
    assert is_locked(SEALED) is True

    sealed.set_identity(None)
    assert is_locked(SEALED) is True


def test_a_damaged_line_is_skipped_not_raised(tmp_path: Path, identity):
    lines = SEALED.read_bytes().split(b"\n")
    damaged = bytearray(lines[2])  # first sealed record
    damaged[20] = ord("A") if damaged[20] != ord("A") else ord("B")
    lines[2] = bytes(damaged)
    path = tmp_path / "trade_log.jsonl"
    path.write_bytes(b"\n".join(lines))

    without_first_row = tmp_path / "plain.jsonl"
    without_first_row.write_bytes(b"".join(PLAIN.read_bytes().splitlines(keepends=True)[1:]))
    got, want = _parsed(path), _parsed(without_first_row)
    assert got.trades and got.trades == want.trades
    assert got.pnl == want.pnl
