import json

import pytest

from wq_autoforge.gates import correlation as corr


def test_pnl_uses_schema_sorted_dates_and_absolute_differences():
    payload = {
        "schema": {"properties": [{"name": "pnl"}, {"name": "date"}]},
        "records": [[8, "2024-01-05"], [-10, "2024-01-02"], [0, "2024-01-03"]],
    }
    assert corr.pnl_to_daily_returns(payload) == {"2024-01-03": 10, "2024-01-05": 8}


@pytest.mark.parametrize("rows", [
    [("2024-01-02", 0), ("2024-01-02", 1)],
    [{"date": "2024-01-02", "pnl": float("nan")}],
])
def test_pnl_rejects_invalid_inputs(rows):
    with pytest.raises(ValueError):
        corr.pnl_to_daily_returns(rows)


def test_correlations_align_dates_and_distinguish_undefined():
    dates = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    a = dict(zip(dates, [1, 3, 10, 4]))
    b = dict(zip(dates, [8, 6, -1, 5]))
    short = dict(zip(dates[1:3], [7, 9]))
    constant = dict.fromkeys(dates, 3)
    same = dict(zip(dates[1:] + ["2024-01-06"], [6, 20, 8, -99]))

    assert corr.compute_local_self_correlation(a, {"negative": b}) == (pytest.approx(-1), "negative")
    assert corr.compute_local_self_correlation(a, {"none": short}) == (None, None)
    assert corr.compute_local_self_correlation(a, {"negative": b, "same": same}) == (pytest.approx(1), "same")
    peers = {"negative": b, "same": same, "short": short, "constant": constant}
    assert corr.self_correlation_evidence(a, peers) == (pytest.approx(1), "same", 2)
    matrix = corr.compute_mutual_correlation_matrix({"a": a, "b": b, "short": short, "constant": constant})
    assert matrix["a"]["a"] == pytest.approx(1)
    assert matrix["a"]["b"] == matrix["b"]["a"] == pytest.approx(-1)
    assert matrix["a"]["short"] is None and matrix["a"]["constant"] is None


def test_cooldown_reserves_atomically_and_preserves_state(tmp_path, monkeypatch):
    stamp = [1000.0]
    monkeypatch.setattr(corr, "time", lambda: stamp[0])
    lock, state = tmp_path / "prod.lock", tmp_path / "last.json"
    a = corr.ProdCorrRateLimiter(lock, state)
    b = corr.ProdCorrRateLimiter(lock, state)
    a.acquire()
    stamp[0] += 14.5
    with pytest.raises(corr.ProdCorrCooldownError) as blocked:
        b.acquire()
    assert blocked.value.retry_after == 0.5
    assert json.loads(state.read_text(encoding="utf-8"))["last_requested_at"] == 1000.0
    stamp[0] += 0.5
    b.acquire()
    assert json.loads(state.read_text(encoding="utf-8"))["last_requested_at"] == 1015.0
    b.backoff(40.0)
    assert a.remaining() == pytest.approx(40.0)


def test_cooldown_corrupt_state_fails_closed(tmp_path):
    state = tmp_path / "last.json"
    state.write_text('{"last_requested_at": NaN}', encoding="utf-8")
    limiter = corr.ProdCorrRateLimiter(tmp_path / "prod.lock", state)
    with pytest.raises(ValueError, match="finite"):
        limiter.acquire()
