"""Decrypt sealed trade logs: the `#SIGNAL-DECK-ENC-V1` format (ADR-0001).

rustle writes these on colocated runs (`tt_log::LineSealSink`):

    #SIGNAL-DECK-ENC-V1
    age:<base64 of an age file wrapping the file's 32-byte line key>
    <base64(nonce[12] + ChaCha20-Poly1305(line key, nonce, line))>   one per row

The line key is wrapped to an age public key, so the trading box never holds
anything that decrypts the file. Reading it takes the operator's age identity
(`SIGNAL_DECK_LOG_IDENTITY`, normally `~/.tt/log.key`), which only this host
should have. The key line is unwrapped once per file with the `age` CLI, and
every later line is then a single in-process AEAD open, cheap enough for live
tailing.

rustle's reference reader is `tools/decrypt_trade_log.py`.
"""

from __future__ import annotations

import base64
import logging
import subprocess
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

log = logging.getLogger(__name__)

KEY_LINE_PREFIX = b"age:"

_identity: Path | None = None
# ponytail: one entry per sealed file ever opened, never evicted. A day's run is
# one file, so this grows by a few entries a day. Add eviction if it ever matters.
_ciphers: dict[tuple[Path, bytes], ChaCha20Poly1305 | None] = {}


def set_identity(path: Path | None) -> None:
    """Configure the age identity used to open sealed logs. `None` = none, all stay locked."""
    global _identity
    _identity = path


def cipher_for(key_line: bytes) -> ChaCha20Poly1305 | None:
    """The line cipher for a file's `age:` key line, or None if it can't be unwrapped."""
    if _identity is None or not key_line.startswith(KEY_LINE_PREFIX):
        return None
    cache_key = (_identity, key_line)
    if cache_key not in _ciphers:
        _ciphers[cache_key] = _unwrap(key_line, _identity)
    return _ciphers[cache_key]


def _unwrap(key_line: bytes, identity: Path) -> ChaCha20Poly1305 | None:
    try:
        wrapped = base64.b64decode(key_line[len(KEY_LINE_PREFIX) :], validate=True)
        done = subprocess.run(
            ["age", "-d", "-i", str(identity)], input=wrapped, capture_output=True, timeout=10
        )
    except (ValueError, OSError, subprocess.TimeoutExpired) as e:
        log.warning("sealed log: cannot unwrap line key: %s", e)
        return None
    if done.returncode != 0 or len(done.stdout) != 32:
        # Most likely a log sealed to a different recipient than this identity.
        log.warning("sealed log: line key does not unwrap with %s", identity)
        return None
    return ChaCha20Poly1305(done.stdout)


class SealedDecoder:
    """A `DecodeFn` for one file: plaintext passes through, sealed lines are opened.

    Stateful, because the key line (the first line after the header) sets the
    cipher for every line after it, so each adapter needs its own instance.
    """

    def __init__(self) -> None:
        self._cipher: ChaCha20Poly1305 | None = None
        self._skipped = 0

    def __call__(self, raw_line: bytes, key: object, encrypted: bool) -> bytes:
        if not encrypted:
            return raw_line
        if raw_line.startswith(KEY_LINE_PREFIX):
            self._cipher = cipher_for(raw_line)
            return b""
        if self._cipher is None:
            return b""
        try:
            framed = base64.b64decode(raw_line, validate=True)
            return self._cipher.decrypt(framed[:12], framed[12:], None)
        except Exception:  # InvalidTag or bad base64: a damaged line
            # Skipped rather than raised: one bad line must not take the whole
            # run off the dashboard. `tools/decrypt_trade_log.py` is the strict check.
            self._skipped += 1
            log.warning("sealed log: skipped a line that does not decrypt (%d so far)", self._skipped)
            return b""
