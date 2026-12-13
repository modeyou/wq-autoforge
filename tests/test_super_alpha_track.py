from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import math
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from wq_autoforge.brain.client import BrainHTTPError
from wq_autoforge.brain.pnl_cache import LocalOSPoolCache
from wq_autoforge.config import load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.engine.concurrency import SimulationGate
from wq_autoforge.ops.genius_rank import ny_now
from wq_autoforge.tracks._common import RunInterrupted
from wq_autoforge.tracks.super_alpha_track import SuperAlphaTrackRunner


def _daily_pnl(seed_offset: int = 0) -> list[dict]:
    rows = []
    cum = 0.0
    day = date(2021, 12, 31)
    idx = 0
    freq = 0.13 + (seed_offset * 0.071)
    while day < date(2024, 12, 31):
        delta = math.sin(idx * freq + seed_offset) + 0.05
        cum += delta
        rows.append({"date": day.isoformat(), "pnl": round(cum, 4)})
        day += timedelta(days=1)
        idx += 1
    return rows


def _os_rows(region: str, count: int, *, delay: int = 1, prod_corr: float | None = 0.45):
    return [
        {
            "id": f"os_{region}_{i}",
            "stage": "OS",
            "status": "ACTIVE",
            "type": "REGULAR",
            "prodCorrelation": prod_corr,
            "dateModified": "2026-10-01T00:00:00Z",
            "settings": {"region": region, "delay": delay},
        }
        for i in range(count)
    ]


class FakeSuperBrain:
    def __init__(self, *, region="EUR", pool_count=22, sharpe=6.2, fitness=6.1, prod_corr=0.48,
                 self_pnl_offset=3, fail_429_once=False, usa_zero_prod=False, yearly_404=False, super_peer=False):
        self.region = region
        self.pool_count = pool_count
        self.sharpe = sharpe
        self.fitness = fitness
        self.prod_corr = prod_corr
        self.self_pnl_offset = self_pnl_offset
        self.fail_429_once = fail_429_once
        self.usa_zero_prod = usa_zero_prod
        self.yearly_404 = yearly_404
        self.super_peer = super_peer
        self.submissions = []
        self.tagged = []
        self._429_done = False

    def get_user_alphas(self, *, limit=50, offset=0, **filters):
        if offset:
            return {"count": self.pool_count, "results": []}
        pc = 0.0 if self.usa_zero_prod else 0.45
        rows = _os_rows(self.region, self.pool_count, prod_corr=pc)
        if self.super_peer:
            rows.append({**rows[0], "id": "super_peer", "type": "SUPER"})
        return {"count": len(rows), "results": rows}

    def get_platform_setting_options(self):
        return {
            "actions": {
                "POST": {
                    "settings": {
                        "children": {
                            "neutralization": {
                                "choices": {
                                    "instrumentType": {
                                        "EQUITY": {
                                            "region": {
                                                self.region: [
                                                    {"value": "SLOW_AND_FAST"},
                                                    {"value": "STATISTICAL"},
                                                    {"value": "FAST"},
                                                    {"value": "MARKET"},
                                                ]
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

    def submit_single_simulation(self, *, type, selection, combo, settings):
        assert type == "SUPER"
        if self.fail_429_once and not self._429_done:
            self._429_done = True
            raise BrainHTTPError("POST", 429, 1.0)
        idx = len(self.submissions) + 1
        self.submissions.append({"selection": selection, "combo": combo, "settings": dict(settings)})
        return f"/simulations/sa_{idx}"

    def check_simulation(self, location):
        idx = location.rsplit("_", 1)[-1]
        return {"status": "COMPLETE", "alpha": f"SA{idx}"}

    def get_alpha_details(self, alpha_id):
        idx = int(alpha_id.removeprefix("SA")) - 1
        st = self.submissions[idx]["settings"]
        return {
            "id": alpha_id,
            "type": "SUPER",
            "settings": {"region": st["region"], "universe": st["universe"], "delay": st["delay"]},
            "is": {
                "sharpe": self.sharpe,
                "fitness": self.fitness,
                "turnover": 0.085,
                "returns": 0.14,
                "drawdown": 0.03,
                "margin": 0.002,
                "checks": [
                    {"name": "LOW_SHARPE", "result": "PASS", "value": self.sharpe},
                    {"name": "LOW_FITNESS", "result": "PASS", "value": self.fitness},
                    {"name": "HIGH_TURNOVER", "result": "PASS", "value": 0.085},
                ],
            },
        }

    def get_alpha_pnl(self, alpha_id):
        if alpha_id == "super_peer":
            return _daily_pnl(self.self_pnl_offset)
        if alpha_id.startswith("os_"):
            idx = int(alpha_id.rsplit("_", 1)[-1])
            return _daily_pnl(idx * 5 + 1)
        return _daily_pnl(self.self_pnl_offset)

    def get_alpha_yearly_stats(self, alpha_id):
        if self.yearly_404:
            raise BrainHTTPError("GET", 404, None)
        return [
            {"year": 2022, "sharpe": 5.5, "returns": 0.13},
            {"year": 2023, "sharpe": 5.8, "returns": 0.14},
            {"year": 2024, "sharpe": 5.6, "returns": 0.14},
        ]

    def poll_prod_correlation(self, alpha_id, *, sleep_fn=None):
        return {"max": self.prod_corr}

    def set_alpha_properties(self, alpha_id, **kwargs):
        self.tagged.append((alpha_id, kwargs))
        return {"id": alpha_id}


def _seed(store, seed_id="sa-1", *, region="EUR", universe="TOP2500", delay=1, criteria=None):
    store.upsert_idea_seed(
        seed_id=seed_id, track="super_alpha", priority=80, region=region, universe=universe, delay=delay,
        dataset_id="", hypothesis="SUPER grid", prototype_expressions_json=[],
        stop_criteria_json=criteria or {"max_sims": 1, "neutralizations": ["SLOW_AND_FAST"], "combos": ["equal"]},
    )
    return store.claim_next_pending_seed(("super_alpha",), seed_id=seed_id)


def test_competing_super_grids_charge_and_send_once(tmp_path):
    store = AutoforgeStore(tmp_path / "race.sqlite")
    brain = FakeSuperBrain(region="EUR", pool_count=22)
    runners = []
    for rid in ("first", "second"):
        seed = _seed(store, rid)
        store.upsert_run(run_id=rid, seed_id=rid, track="super_alpha", objective="grid",
                         status="RUNNING", budget_total=5)
        runner = SuperAlphaTrackRunner(store, brain, Mock(), load_tracks_config(), Mock(), Mock())
        runner.seed, runner.run_id, runner.sleep = seed, rid, lambda _: None
        runner.activity, runner.batches = {"run_id": rid, "seed_id": rid, "track": "super_alpha"}, 0
        runner._init_seed()
        runners.append((runner, next(runner._grid("EUR", 1, 22, 10))))
    first, second = runners
    assert first[1].fingerprint == second[1].fingerprint
    assert first[0]._simulate(first[1])
    assert second[0]._simulate(second[1]) is None
    assert len(brain.submissions) == len(store.list_batches()) == len(store.list_simulations()) == 1
    assert store.get_run("second")["budget_used"] == 0
    assert store.list_events(event_type="DUPLICATE_SIMULATION_SKIPPED")


def test_super_alpha_rejects_region_all(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    runner = SuperAlphaTrackRunner(
        store, FakeSuperBrain(), Mock(), load_tracks_config(), Mock(), LocalOSPoolCache(tmp_path / "pnl"),
    )
    seed = _seed(store, region="ALL")
    with pytest.raises(ValueError, match="region=ALL"):
        runner.run_seed(seed, sleep_fn=lambda _: None)


def test_super_interruption_while_waiting_for_sim_gate_leaves_no_reservation(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    seed = _seed(store)
    store.upsert_run(run_id="super-queued", seed_id="sa-1", track="super_alpha", objective="queue",
                     status="RUNNING", budget_total=20)
    runner = SuperAlphaTrackRunner(
        store, FakeSuperBrain(), Mock(), load_tracks_config(), Mock(),
        LocalOSPoolCache(tmp_path / "pnl"),
    )
    runner.run_id = "super-queued"
    runner.seed = seed
    runner.sleep = lambda _: None
    runner.batches, runner.max_batches = 0, 1
    runner.activity = {"run_id": "super-queued", "seed_id": "sa-1",
                       "track": "super_alpha", "phase": "PROFILE"}
    runner.scan_elapsed, runner.scan_started = 0.0, 0.0
    runner.criteria = seed["stop_criteria_json"]
    runner.sim_gate = SimulationGate(1)
    runner.sim_gate.set_external_slots(1)
    item = SimpleNamespace(
        fingerprint="super-fingerprint", expression="SUPER-EXPR",
        settings={"region": "EUR", "universe": "TOP2500", "delay": 1},
        selection="1", combo="1",
    )
    waiting = Event()
    original_wait_ready = runner._wait_ready
    calls = 0

    def wait_ready():
        nonlocal calls
        calls += 1
        if calls >= 2:
            waiting.set()
        return original_wait_ready()

    runner._wait_ready = wait_ready
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runner._simulate, item)
        assert waiting.wait(2)
        store.update_seed_status("sa-1", "STUCK", expected="RUNNING")
        with pytest.raises(RunInterrupted):
            future.result(timeout=2)
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 0
    assert store.get_run("super-queued")["budget_used"] == 0
    assert store.list_batches("super-queued") == []
    assert store.list_simulations("super-queued") == []
    assert runner.sim_gate.active == 0


def test_super_daily_rejection_releases_charge_without_retry(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    brain = FakeSuperBrain(region="EUR", pool_count=22)
    brain.submit_single_simulation = Mock(side_effect=BrainHTTPError("POST", 403, None, daily_sim_limit_reached=True))
    runner = SuperAlphaTrackRunner(store, brain, Mock(), load_tracks_config(), Mock(), LocalOSPoolCache(tmp_path / "pnl"))
    result = runner.run_seed(_seed(store), sleep_fn=lambda _: None)
    assert result["status"] == "PENDING"
    assert store.get_run(result["run_id"])["budget_used"] == 0
    assert store.list_batches()[0]["status"] == "NOT_SENT"
    assert store.get_runtime_kv("budget_exhausted_marker")[1] == "platform"
    brain.submit_single_simulation.assert_called_once()


def test_super_alpha_pool_below_min_emits_replenishment_ticket(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    notifier = Mock()
    brain = FakeSuperBrain(region="EUR", pool_count=8)
    runner = SuperAlphaTrackRunner(
        store, brain, Mock(), load_tracks_config(), notifier, LocalOSPoolCache(tmp_path / "pnl"),
    )
    seed = _seed(store, region="EUR")
    result = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert result["status"] == "EXHAUSTED"
    assert brain.submissions == []
    tickets = store.list_events(event_type="SA_POOL_REPLENISHMENT_TICKET")
    assert len(tickets) == 1 and tickets[0]["payload_json"]["reason"] == "pool_below_min"
    assert tickets[0]["payload_json"]["suggested_track"] == "pyramid"
    assert notifier.send_card.call_count == 1


def test_super_alpha_tier_36_qualifies_tags_and_handles_429_and_usa_rule(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    notifier = Mock()
    brain = FakeSuperBrain(
        region="USA", pool_count=22, sharpe=6.4, fitness=6.2, prod_corr=0.45,
        self_pnl_offset=1, fail_429_once=True, yearly_404=True,
    )
    cache = LocalOSPoolCache(tmp_path / "pnl")
    cache.sync_region = Mock(wraps=cache.sync_region)
    # A fresh untyped cache already contains a perfectly correlated REGULAR component.
    assert "os_USA_0" in cache.sync_region(brain, "USA")
    cache.sync_region.reset_mock()
    runner = SuperAlphaTrackRunner(
        store, brain, Mock(), load_tracks_config(), notifier, cache,
    )
    seed = _seed(store, region="USA", universe="TOP3000")
    sleeps = []
    result = runner.run_seed(seed, sleep_fn=sleeps.append)
    assert result["status"] == "DONE" and result["candidates"] == ["SA1"]
    assert "(prod_correlation > 0)" in brain.submissions[0]["selection"]
    assert brain.submissions[0]["settings"]["componentActivation"] == "IS"
    assert brain.submissions[0]["settings"]["selectionLimit"] == 20
    assert brain.submissions[0]["settings"]["decay"] == 0
    assert sleeps and sum(sleeps) >= 1.0
    cand = store.get_candidate("SA1")
    assert cand["self_corr"] == 0.0
    assert cand["robustness_json"]["self_peer_count"] == 0
    assert cand["robustness_json"]["mutual_peer_count"] == 0
    assert cache.sync_region.call_args.args[1] == "USA"
    assert cache.sync_region.call_args.kwargs == {"alpha_type": "SUPER"}
    assert cand["tier"] == "36" and cand["props_tagged"] == 1 and cand["robustness_verdict"] == "UNAVAILABLE"
    assert brain.tagged[0][1]["color"] == "BLUE"
    assert "selection_description" in brain.tagged[0][1] and "combo_description" in brain.tagged[0][1]
    assert notifier.send_card.call_args.args[-1] == "green"


def test_super_counts_only_comparable_peers(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    brain = FakeSuperBrain(region="EUR", pool_count=22, sharpe=6.4, fitness=6.2, prod_corr=.45)
    cache = Mock()
    daily = {row["date"]: row["pnl"] for row in _daily_pnl(8)}
    cache.sync_region.return_value = {"SA1": daily, "valid": daily, "constant": dict.fromkeys(daily, 1)}
    store.upsert_candidate(alpha_id="os_EUR_1", track="super_alpha", tier="36", region="EUR",
                           universe="TOP2500", delay=1, expression="1", settings_json={}, metrics_json={},
                           robustness_verdict="PASS", robustness_json={})
    runner = SuperAlphaTrackRunner(store, brain, Mock(), load_tracks_config(), Mock(), cache)
    runner.run_seed(_seed(store), sleep_fn=lambda _: None)
    report = store.get_candidate("SA1")["robustness_json"]
    assert report["self_peer_count"] == 1
    assert report["mutual_peer_count"] == 1


def test_super_alpha_below_35_36_is_downgraded_to_b_tier_yellow(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    notifier = Mock()
    brain = FakeSuperBrain(region="ASI", pool_count=22, sharpe=3.37, fitness=2.86, prod_corr=0.59, self_pnl_offset=1)
    runner = SuperAlphaTrackRunner(
        store, brain, Mock(), load_tracks_config(), notifier, LocalOSPoolCache(tmp_path / "pnl"),
    )
    seed = _seed(store, region="ASI", universe="MINVOL10M")
    result = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert result["status"] == "DONE" and result["candidates"] == ["SA1"]
    cand = store.get_candidate("SA1")
    assert cand["tier"] == "B" and cand["status"] == "REVIEW_B"
    assert cand["robustness_json"]["shortfalls"]
    assert brain.tagged[0][1]["color"] == "YELLOW"
    assert notifier.send_card.call_count == 0


def test_super_alpha_crowded_pool_rejects_and_emits_ticket(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    notifier = Mock()
    brain = FakeSuperBrain(region="EUR", pool_count=20, sharpe=5.5, fitness=5.3, prod_corr=0.45, super_peer=True)
    runner = SuperAlphaTrackRunner(
        store, brain, Mock(), load_tracks_config(), notifier, LocalOSPoolCache(tmp_path / "pnl"),
    )
    seed = _seed(store, region="EUR")
    result = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert result["status"] == "EXHAUSTED" and result["candidates"] == []
    tickets = store.list_events(event_type="SA_POOL_REPLENISHMENT_TICKET")
    assert len(tickets) == 1 and tickets[0]["payload_json"]["reason"] == "pool_crowded"
    rejected = store.list_events(event_type="CANDIDATE_REJECTED")
    assert rejected[0]["payload_json"]["gate"] == "self_corr"
    assert rejected[0]["payload_json"]["value"] >= 0.70 and runner.crowded


def test_super_alpha_empty_pool_does_not_mask_missing_candidate_pnl(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    brain = FakeSuperBrain()
    brain.get_alpha_pnl = Mock(return_value=[])
    runner = SuperAlphaTrackRunner(
        store, brain, Mock(), load_tracks_config(), Mock(), LocalOSPoolCache(tmp_path / "pnl"),
    )
    assert runner.run_seed(_seed(store), sleep_fn=lambda _: None)["candidates"] == []
    assert store.list_events(event_type="CANDIDATE_REJECTED")[0]["payload_json"]["gate"] == "self_corr_unavailable"


def test_os_cache_filters_type_region_stage_and_status(tmp_path):
    brain = Mock()
    regular = _os_rows("EUR", 1)[0]
    super_alpha = {**regular, "id": "super", "type": "SUPER"}
    rows = [regular, super_alpha, {**regular, "id": "legacy", "type": None},
            {**super_alpha, "id": "other_region", "settings": {"region": "USA"}},
            {**super_alpha, "id": "inactive", "status": "INACTIVE"},
            {**super_alpha, "id": "in_sample", "stage": "IS"}]
    rows[2].pop("type")
    brain.get_user_alphas.return_value = {"count": len(rows), "results": rows}
    brain.get_alpha_pnl.return_value = _daily_pnl()
    cache = LocalOSPoolCache(tmp_path)
    assert set(cache.sync_region(brain, "eur", alpha_type="SUPER")) == {"super"}
    brain.get_alpha_pnl.assert_called_once_with("super")
    assert set(cache.sync_region(brain, "EUR", alpha_type="REGULAR")) == {"os_EUR_0"}
    assert set(cache.sync_region(brain, "EUR")) == {"os_EUR_0", "legacy", "super"}
    with pytest.raises(ValueError, match="alpha type"):
        cache.sync_region(brain, "EUR", alpha_type="WRONG")
