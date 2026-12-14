import pytest

from wq_autoforge.gates.checks import max_reachable_fitness, parse_alpha_checks, signal_anomalies
from wq_autoforge.tracks._common import _progress_delta, _progress_made, _stage2_progress
from test_pyramid_track import PyramidBrain, setup as setup_pyramid
from test_quality_upgrades import _alpha
from test_theme_track import Router, setup as setup_theme


@pytest.mark.parametrize("setup", [setup_theme, setup_pyramid])
@pytest.mark.parametrize("quick", [True, False])
def test_anomalous_signal_cannot_be_promoted_repaired_or_polished(tmp_path, setup, quick):
    brain = PyramidBrain(quick=quick)

    def corrupt(alpha):
        alpha["is"].update(sharpe=-12, turnover=.90)
        alpha["is"]["checks"][-1]["value"] = 0 if quick else 2

    brain.change = corrupt
    runner, seed, store, _, router, _ = setup(tmp_path, brain=brain, router=Router(["rank(signal)"]))
    seed["stop_criteria_json"]["quick"] = quick
    out = runner.run_seed(seed, max_batches=5, sleep_fn=lambda _: None)
    assert len(brain.submissions) == 1 and not out["candidates"]
    assert router.roles == ["expand_variants"] and not brain.audit
    assert not store.list_idea_seeds(status="PENDING")
    event = store.list_events(event_type="ANOMALOUS_SIGNAL_VETOED")[0]["payload_json"]
    assert event["triggers"] == ["ZERO_2Y_SHARPE" if quick else "REVERSED_2Y_DIRECTION"]
    sim = store.list_simulations(out["run_id"])[0]
    assert sim["raw_summary_json"]["signal_anomalies"] == event["triggers"]


def test_anomalies_require_specific_confirmed_evidence():
    assert not signal_anomalies({"turnover": .99, "longCount": 2}, None)
    assert not signal_anomalies({"turnover": .99, "longCount": 2, "shortCount": 48}, .1)
    assert signal_anomalies({"longCount": 2, "shortCount": 47}, None) == ["HOLDINGS_BELOW_50"]
    check = {"name": "CONCENTRATED_WEIGHT", "result": "FAIL"}
    assert signal_anomalies({"checks": [check], "turnover": .95}, 2) == [
        "CONCENTRATED_WEIGHT", "HIGH_TURNOVER_CONCENTRATION",
    ]
    assert signal_anomalies({"yearlyStats": [{"longCount": 0, "shortCount": 0, "returns": 0}]}, 2)


def test_theme_fitness_ceiling_stops_decay_then_two_repairs(tmp_path):
    brain = PyramidBrain(quick=False)
    brain.change = lambda a: a["is"].update(sharpe=2, fitness=.4, returns=.01, turnover=.4)
    runner, seed, store, _, router, _ = setup_theme(tmp_path, brain=brain, router=Router(["rank(signal)"]))
    runner.run_seed(seed, max_batches=5, sleep_fn=lambda _: None)
    assert len(brain.submissions) == 3 and router.roles.count("repair_candidate") == 2
    assert runner.ceiling_stopped
    event = store.list_events(event_type="FITNESS_CEILING_STOP")[0]["payload_json"]
    assert event["max_reachable_fitness"] == pytest.approx(2 * (.01 / .125) ** .5)
    assert not store.list_events(event_type="AUTO_POLISH_ENQUEUED")
    assert max_reachable_fitness(-1.5, -.125) == 1.5
    assert max_reachable_fitness(1, None) is None


def test_progress_uses_real_parent_instead_of_cross_candidate_maxima():
    def row(aid, sharpe, fitness, two_y):
        alpha = _alpha(aid, sharpe=sharpe, fitness=fitness)
        alpha["is"]["checks"][1]["value"] = two_y
        return aid, {}, alpha, parse_alpha_checks(alpha)

    parent = _stage2_progress([row("parent", 2, 2, 2)])
    current = _stage2_progress([row("one", 3, .1, .1), row("two", 1, 2.1, 2.2), row("bad", 12, 8, 0)])
    assert current["alpha_id"] == "two" and current["best_abs_sharpe"] == 1
    assert not _progress_made(parent, current)
    assert _progress_delta(parent, current)["delta"]["score"] == pytest.approx(-.7)
