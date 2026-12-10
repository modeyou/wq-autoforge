from unittest.mock import Mock

import pytest

from wq_autoforge.brain.client import BrainError
from wq_autoforge.ops.account_ops import collect_account_ops, collect_osmosis_status, collect_payment_summary


def test_collect_osmosis_status_classifies_valid_empty_and_broken_scopes():
    rows = []
    # USA/D1: 10 members summing to 100,000 -> VALID
    for i in range(10):
        rows.append({
            "id": f"usa_{i}", "stage": "OS", "status": "ACTIVE", "type": "REGULAR",
            "osmosisPoints": 10_000, "dateSubmitted": "2026-10-10T00:00:00Z",
            "settings": {"region": "USA", "delay": 1}, "user": "PRIVATE",
        })
    # EUR/D1: 3 active OS, 0 allocated -> EMPTY, needs 7 more
    for i in range(3):
        rows.append({
            "id": f"eur_{i}", "stage": "OS", "status": "ACTIVE", "type": "SUPER" if i == 0 else "REGULAR",
            "osmosisPoints": 0, "settings": {"region": "EUR", "delay": 1},
        })
    # JPN/D1: 5 allocated summing to 50,000 -> BROKEN
    for i in range(5):
        rows.append({
            "id": f"jpn_{i}", "stage": "OS", "status": "ACTIVE", "type": "REGULAR",
            "osmosisPoints": 10_000, "settings": {"region": "JPN", "delay": 1},
        })

    brain = Mock()
    brain.get_user_alphas.return_value = {"count": len(rows), "results": rows}
    status = collect_osmosis_status(brain)
    assert "PRIVATE" not in str(status)
    assert status["total_os_alphas"] == 18
    assert status["valid_scopes"] == 1 and status["broken_scopes"] == 1
    by_scope = {s["scope"]: s for s in status["scopes"]}
    assert by_scope["USA/D1"]["verdict"] == "VALID" and len(by_scope["USA/D1"]["top_allocations"]) == 5
    assert by_scope["EUR/D1"]["verdict"] == "EMPTY" and by_scope["EUR/D1"]["members_needed"] == 7
    assert by_scope["EUR/D1"]["super_os"] == 1
    assert by_scope["JPN/D1"]["verdict"] == "BROKEN" and by_scope["JPN/D1"]["points_total"] == 50_000


def test_collect_payment_summary_aggregates_weekly_and_strips_pii():
    brain = Mock()
    brain.get_base_payment.return_value = {
        "currency": "USD", "yesterday": 25.5, "current": 250.0, "previous": 200.0, "ytd": 1800.0, "total": 3200.0,
        "email": "PRIVATE@example.com",
        "records": {
            "records": [
                ["2026-12-01", 10.0],
                ["2026-12-02", 20.0],
                {"date": "2026-12-08", "value": 25.5},
            ]
        },
    }
    summary = collect_payment_summary(brain)
    assert "PRIVATE" not in str(summary)
    assert summary["currency"] == "USD" and summary["yesterday"] == 25.5
    assert summary["total_days"] == 3
    assert summary["coverage_start"] == "2026-12-01" and summary["coverage_end"] == "2026-12-08"
    assert len(summary["weekly"]) == 2
    assert summary["weekly"][0]["total"] == 30.0 and summary["weekly"][0]["daily_avg"] == 15.0


def test_collect_account_ops_rejects_invalid_osmosis_rows():
    brain = Mock()
    brain.get_user_alphas.return_value = {"count": 1, "results": [
        {"id": "../bad", "stage": "OS", "settings": {"region": "USA", "delay": 1}}
    ]}
    with pytest.raises(BrainError, match="Osmosis"):
        collect_account_ops(brain)
