import json

from test_app import _write_run, login, make_client


def _snap(ts_ms: int, counts: dict[tuple[str, str], int]) -> str:
    return json.dumps({
        "ts_ms": ts_ms, "md_latency": [],
        "api_request": [
            {"labels": {"endpoint": ep, "code": code}, "count": n, "sum": 0.0, "buckets": []}
            for (ep, code), n in counts.items()
        ],
    })


def test_api_calls_endpoint_counts_and_rates(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    run_dir = _write_run(tmp_path, project="rustle", run_id="run-1", state="stopped")
    (run_dir / "health_log.jsonl").write_text("\n".join([
        _snap(0, {("order_replace", "200"): 10, ("accounts", "200"): 1}),
        _snap(5000, {("order_replace", "200"): 20, ("order_replace", "429"): 50, ("accounts", "200"): 1}),
        # restart: counters drop back, the snapshot itself is the delta
        _snap(10000, {("order_replace", "429"): 5}),
    ]) + "\n{torn")

    body = client.get("/api/runs/rustle/run-1/api-calls").json()
    assert body["totals"] == {"order_replace": {"200": 20, "429": 55}, "other": {"200": 1}}
    assert body["series"]["order_replace"]["429"] == [[5.0, 10.0], [10.0, 1.0]]
    assert body["series"]["order_replace"]["200"] == [[5.0, 2.0]]

    assert client.get("/api/runs/rustle/nope/api-calls").status_code == 404


def test_api_calls_without_health_log_is_empty(settings, tmp_path):
    settings.rustle_runs_dir = tmp_path / "rustle-runs"
    client = make_client(settings, tmp_path)
    login(client)
    _write_run(tmp_path, project="rustle", run_id="run-1", state="stopped")
    assert client.get("/api/runs/rustle/run-1/api-calls").json() == {"totals": {}, "series": {}}
