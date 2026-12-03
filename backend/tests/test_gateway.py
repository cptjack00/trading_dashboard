import json
import time

from test_app import login, make_client


def _line(ts_ms: int, count: int, total: float, buckets: list[tuple[float, int]]) -> str:
    return json.dumps({
        "ts_ms": ts_ms, "heartbeat": True, "api_request": [], "boot": "b1",
        "md_latency": [{
            "labels": {"feed": "dnse_md"}, "count": count, "sum": total,
            "buckets": [{"le": le, "count": c} for le, c in buckets],
        }],
    })


def test_gateway_endpoint(settings, tmp_path):
    settings.gateway_dir = tmp_path / "_gateway"
    client = make_client(settings, tmp_path)
    login(client)

    assert client.get("/api/gateway").json() == {"available": False}

    gw = settings.gateway_dir
    gw.mkdir()
    now_ms = int(time.time() * 1000)
    (gw / "status.json").write_text(json.dumps({"ts_ms": now_ms, "upstream": {"dnse": {"state": "connected"}}}))
    (gw / "health_log_20261203.jsonl").write_text(
        _line(1000, 10, 0.2, [(0.01, 5), (0.05, 10)]) + "\n"
        + _line(6000, 30, 0.6, [(0.01, 15), (0.05, 30)]) + "\n"
    )

    body = client.get("/api/gateway?date=2026-12-03").json()
    assert body["available"] and body["date"] == "20261203"
    assert body["status"]["upstream"]["dnse"]["state"] == "connected"
    assert 0 <= body["stale_ms"] < 60_000
    (sample,) = body["channel_latency"]["md:dnse_md"]
    assert sample["ts"] == 6.0 and abs(sample["mean"] - 20.0) < 1e-9  # 0.4s / 20 samples

    assert client.get("/api/gateway?date=../../etc").status_code == 400
