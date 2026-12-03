from __future__ import annotations

import os
from pathlib import Path

DEFAULT_SESSION_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_PORT = 8000


class ConfigError(RuntimeError):
    pass


class Settings:
    def __init__(self) -> None:
        secret = os.environ.get("SIGNAL_DECK_SECRET")
        if not secret:
            raise ConfigError("SIGNAL_DECK_SECRET must be set to a shared login secret")
        self.secret = secret

        # ponytail: no auto-detection magic here — the operator sets this explicitly
        # (`tailscale ip -4`), and we fail closed rather than default to 0.0.0.0.
        host = os.environ.get("SIGNAL_DECK_HOST")
        if not host or host == "0.0.0.0":
            raise ConfigError(
                "SIGNAL_DECK_HOST must be set to the Tailscale interface address "
                "(run `tailscale ip -4`); refusing to bind 0.0.0.0"
            )
        self.host = host

        self.port = int(os.environ.get("SIGNAL_DECK_PORT", DEFAULT_PORT))
        self.session_ttl_seconds = int(
            os.environ.get("SIGNAL_DECK_SESSION_TTL", DEFAULT_SESSION_TTL_SECONDS)
        )

        # ponytail: optional, no default path guessed — an unset root just means
        # that project contributes no runs to the list yet.
        self.rustle_runs_dir = _optional_path("SIGNAL_DECK_RUSTLE_RUNS_DIR")
        self.ticktrader_runs_dir = _optional_path("SIGNAL_DECK_TICKTRADER_RUNS_DIR")

        # Local settings store for #8's config-root scan list. Relative by
        # default so it lands in the systemd unit's writable WorkingDirectory.
        self.config_roots_file = Path(
            os.environ.get("SIGNAL_DECK_CONFIG_ROOTS_FILE", "config_roots.json")
        )

        # #9's process-start registry and #10's durable stop-request log.
        self.process_registry_file = Path(
            os.environ.get("SIGNAL_DECK_PROCESS_REGISTRY_FILE", "process_registry.json")
        )
        self.stop_log_file = Path(os.environ.get("SIGNAL_DECK_STOP_LOG_FILE", "stop_events.log"))

        # ponytail: optional like the runs dirs above - a project with no
        # command configured for a given run type just can't launch that run
        # type from the dashboard yet.
        #
        # Each *_CMD holds every token up to (and, where the engine expects
        # it, including) its own --config flag - e.g. "cargo run -p tt-replay
        # --bin tt-replay --release -- --config" or "python -m ticktrader
        # backtest --config". The config path is always appended as the final
        # argv token, never string-substituted, so it never needs quoting.
        # cwd is per-project (not per run type) because both of a project's
        # run types are invoked from the same repo checkout.
        self.rustle_cwd = _optional_path("SIGNAL_DECK_RUSTLE_CWD")
        self.rustle_backtest_cmd = os.environ.get("SIGNAL_DECK_RUSTLE_BACKTEST_CMD")
        self.rustle_live_cmd = os.environ.get("SIGNAL_DECK_RUSTLE_LIVE_CMD")
        self.ticktrader_cwd = _optional_path("SIGNAL_DECK_TICKTRADER_CWD")
        # tt-md-gateway's status/health dir; defaults to where rustle's prod
        # gateway config writes it (`data_dir = <rustle>/data`).
        self.gateway_dir = _optional_path("SIGNAL_DECK_GATEWAY_DIR") or (
            self.rustle_cwd / "data" / "_gateway" if self.rustle_cwd else None
        )
        self.ticktrader_backtest_cmd = os.environ.get("SIGNAL_DECK_TICKTRADER_BACKTEST_CMD")
        self.ticktrader_live_cmd = os.environ.get("SIGNAL_DECK_TICKTRADER_LIVE_CMD")

        # Optional: the age identity (private key) that opens sealed rustle
        # trade logs (ADR-0001, `sources/sealed.py`). Unset, sealed runs stay
        # "encrypted-locked". Set it only on a host that is meant to read the
        # logs: on the trading box it would undo the point of sealing them.
        # Fails closed on a path that isn't there rather than silently locking.
        self.log_identity = _optional_path("SIGNAL_DECK_LOG_IDENTITY")
        if self.log_identity is not None and not os.access(self.log_identity, os.R_OK):
            raise ConfigError(
                f"SIGNAL_DECK_LOG_IDENTITY={self.log_identity} is not a readable file"
            )

        # Persistent store for programmatic Live vs Backtest PnL comparison reports
        # built inside the dashboard.
        self.pnl_reports_file = Path(
            os.environ.get("SIGNAL_DECK_PNL_REPORTS_FILE", "pnl_reports.json")
        )

        # Directory storing markdown research notes & strategy reports surfaced
        # in the unified Artifacts view alongside PnL comparison reports.
        self.artifacts_dir = Path(
            os.environ.get("SIGNAL_DECK_ARTIFACTS_DIR", "artifacts")
        )

        # Command prefix to invoke Claude headlessly for `compare-run-pnl` on a
        # rustle run; defaults to `claude -p`. The prompt is appended as the
        # final argv token after `shlex.split`.
        self.claude_cmd = os.environ.get("SIGNAL_DECK_CLAUDE_CMD", "claude -p")


def _optional_path(env_var: str) -> Path | None:
    value = os.environ.get(env_var)
    return Path(value) if value else None


def load_settings() -> Settings:
    return Settings()
