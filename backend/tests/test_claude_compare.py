from __future__ import annotations

import json
import stat
import time
from pathlib import Path

import pytest

from signal_deck.claude_compare import (
    ClaudeCompareManager,
    build_compare_prompt,
    extract_artifact_urls,
)


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met before timeout")


def test_extract_artifact_urls_prioritizes_claude_and_gist_links():
    text = (
        "Checking docs at https://example.com/docs.\n"
        "Secret Gist: https://gist.github.com/operator/abcdef1234567890.\n"
        "Claude Artifact: https://claude.ai/code/artifact/df9c24b7-4d9d-4821-9725-d378ef15c6f4)\n"
    )
    urls = extract_artifact_urls(text)
    assert urls[0] == "https://claude.ai/code/artifact/df9c24b7-4d9d-4821-9725-d378ef15c6f4"
    assert urls[1] == "https://gist.github.com/operator/abcdef1234567890"
    assert urls[2] == "https://example.com/docs"


def test_build_compare_prompt_includes_config_date_and_window(tmp_path: Path):
    prompt = build_compare_prompt(
        config_name="wall_v1_live_test12",
        run_date="20261122",
        run_dir=tmp_path / "live_wall_v1_live_test12" / "20261122",
        run_type="live",
        window="09:00:00-11:30:00",
    )
    assert "compare-run-pnl" in prompt
    assert "wall_v1_live_test12" in prompt
    assert "20261122" in prompt
    assert "--window 09:00:00-11:30:00" in prompt


def test_manager_spawns_claude_and_extracts_artifact_link(tmp_path: Path):
    rustle_root = tmp_path / "rustle-runs"
    run_dir = rustle_root / "run-1"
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
    (run_dir / "trade_log.jsonl").write_text("{}\n")

    fake_claude = tmp_path / "fake-claude.sh"
    fake_claude.write_text(
        "#!/bin/sh\n"
        'echo "Prompt received: $*"\n'
        'echo "Artifact link: https://claude.ai/public/artifacts/test-artifact-1234"\n'
        'echo "Gist link: https://gist.github.com/user/9988776655"\n'
    )
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IEXEC)

    manager = ClaudeCompareManager(
        rustle_root=rustle_root,
        rustle_cwd=tmp_path,
        claude_cmd=str(fake_claude),
    )

    job = manager.start_compare(project="rustle", run_id="run-1", window="auto")
    assert job["project"] == "rustle"
    assert job["run_id"] == "run-1"
    assert job["config_name"] == "wall_v1"

    def finished() -> bool:
        latest = manager.get_latest_job("rustle", "run-1")
        return latest is not None and latest["status"] in ("succeeded", "failed")

    _wait_until(finished)
    final_job = manager.get_latest_job("rustle", "run-1")
    assert final_job is not None
    assert final_job["status"] == "succeeded"
    assert final_job["artifact_url"] == "https://claude.ai/public/artifacts/test-artifact-1234"
    assert "https://gist.github.com/user/9988776655" in final_job["urls"]
    assert "wall_v1" in final_job["output"]


def test_manager_rejects_non_rustle_project(tmp_path: Path):
    manager = ClaudeCompareManager(
        rustle_root=tmp_path,
        rustle_cwd=tmp_path,
        claude_cmd="claude -p",
    )
    with pytest.raises(ValueError, match="rustle"):
        manager.start_compare(project="ticktrader", run_id="run-1")
