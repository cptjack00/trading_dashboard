from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from signal_deck.app import create_app


def _make_settings(tmp_path: Path):
    class DummySettings:
        secret = "test-secret"
        host = "127.0.0.1"
        port = 8000
        session_ttl_seconds = 3600
        rustle_runs_dir = None
        ticktrader_runs_dir = None
        config_roots_file = tmp_path / "config_roots.json"
        process_registry_file = tmp_path / "process_registry.json"
        stop_log_file = tmp_path / "stop_events.log"
        rustle_cwd = None
        rustle_backtest_cmd = None
        rustle_live_cmd = None
        ticktrader_cwd = None
        ticktrader_backtest_cmd = None
        ticktrader_live_cmd = None
        log_identity = None
        pnl_reports_file = tmp_path / "pnl_reports.json"
        artifacts_dir = tmp_path / "artifacts"
        claude_cmd = "claude -p"

    return DummySettings()


def _authed_client(tmp_path: Path) -> TestClient:
    app = create_app(_make_settings(tmp_path))
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "test-secret"})
    assert res.status_code == 200
    return client


def test_artifacts_crud_search_and_merge_with_pnl_reports(tmp_path: Path):
    # Seed a saved PnL report
    pnl_file = tmp_path / "pnl_reports.json"
    pnl_file.write_text(
        json.dumps(
            [
                {
                    "report_id": "rep-abc123",
                    "date": "20261120",
                    "title": "wall_v1 Live vs BT",
                    "status": "succeeded",
                    "created_at": 1700000000.0,
                    "ended_at": 1700000100.0,
                    "window_spec": "auto",
                    "run_ids": ["r1"],
                    "config_names": ["wall_v1"],
                    "symbol": "41I1GC000",
                    "identical_slots": True,
                    "slot_differences": [],
                    "segments": [],
                    "summary": {"gap_live_minus_bt": -12.5},
                    "chart": {},
                    "slots": None,
                    "snapshots": [],
                    "findings": ["Queue slippage during afternoon volatility."],
                    "notes": [],
                    "error": None,
                }
            ]
        ),
        encoding="utf-8",
    )

    client = _authed_client(tmp_path)

    # Create a research artifact via POST
    res = client.post(
        "/api/artifacts",
        json={
            "title": "5-Strategy Bar Portfolio",
            "kind": "research",
            "date": "2026-11-23",
            "tags": ["vn30f1m", "mean-reversion"],
            "summary": "Half-day RSI(2) + 4 orthogonal bar strategies.",
            "metric": "+1,244 pts",
            "content": "# Results\n\nSharpe +1.82 across 173 sessions.\n",
        },
    )
    assert res.status_code == 200
    created = res.json()
    assert created["artifact_id"].startswith("doc-2026-11-23-")
    assert created["kind"] == "research"
    assert created["metric"] == "+1,244 pts"

    # Unified list returns both research doc and pnl_report
    res = client.get("/api/artifacts")
    assert res.status_code == 200
    body = res.json()
    assert len(body["artifacts"]) == 2
    assert "vn30f1m" in body["tags"]
    assert "pnl-compare" in body["tags"]

    # Filter by kind=research
    res = client.get("/api/artifacts", params={"kind": "research"})
    assert len(res.json()["artifacts"]) == 1
    assert res.json()["artifacts"][0]["artifact_id"] == created["artifact_id"]

    # Search inside markdown body
    res = client.get("/api/artifacts", params={"q": "Sharpe +1.82"})
    assert len(res.json()["artifacts"]) == 1
    assert res.json()["artifacts"][0]["artifact_id"] == created["artifact_id"]

    # Search inside PnL findings
    res = client.get("/api/artifacts", params={"q": "queue slippage"})
    assert len(res.json()["artifacts"]) == 1
    assert res.json()["artifacts"][0]["artifact_id"] == "rep-abc123"

    # Filter by tag
    res = client.get("/api/artifacts", params={"tag": "mean-reversion"})
    assert len(res.json()["artifacts"]) == 1

    # Detail fetch for both kinds
    doc_detail = client.get(f"/api/artifacts/{created['artifact_id']}").json()
    assert "Sharpe +1.82" in doc_detail["content"]

    pnl_detail = client.get("/api/artifacts/rep-abc123").json()
    assert pnl_detail["pnl_report"]["report_id"] == "rep-abc123"

    # Delete markdown artifact
    assert client.delete(f"/api/artifacts/{created['artifact_id']}").status_code == 200
    assert client.get(f"/api/artifacts/{created['artifact_id']}").status_code == 404
