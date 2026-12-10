from datetime import datetime, timezone
from itertools import repeat
from threading import Lock
import time

import pytest

from wq_autoforge.brain.client import BrainHTTPError
from wq_autoforge.ops.genius_rank import (
    COMBINED_KEYS, DISCLAIMER, DIMS, analyze_genius_ranking, current_ny_season,
    fetch_genius_board, identity_key, parse_what_if,
)
from test_brain import auth, client, response


SEASON = "2026-10-01"


def row(user, quality=10, *, alphas=220, pyramids=60, combined=2):
    return {"user": user, "country": "PRIVATE", "alphaCount": alphas, "pyramidCount": pyramids,
            COMBINED_KEYS[2]: combined, **dict(zip(DIMS, [*repeat(quality, 4), 100 - quality, 100 - quality]))}


def test_ny_quarter_and_what_if_validation():
    assert current_ny_season(datetime(2026, 10, 1, 3, 59, tzinfo=timezone.utc)) == "2026-07-01"
    assert current_ny_season(datetime(2026, 10, 1, 5, 1, tzinfo=timezone.utc)) == SEASON
    assert parse_what_if(" operatorAvg = 4.5,operatorCount=50") == {"operatorAvg": 4.5, "operatorCount": 50}
    for bad in ("name=1", "operatorAvg=nan", "operatorCount=-1", "operatorAvg=2,operatorAvg=3", "op"):
        with pytest.raises(ValueError):
            parse_what_if(bad)


def test_eligibility_any_combined_ties_and_weakest_rank():
    board = [row("my-private-id"), row("peer", 20), row("tie"), row("small", 90, alphas=40),
             row("almost", 60, pyramids=59, combined=1.5)]
    result = analyze_genius_ranking(board, "my-private-id", season=SEASON)
    gm = result["tiers"]["grandmaster"]
    assert gm["eligible"] and gm["pool_size"] == 3 and gm["rank_sum"] == 12 and gm["tier_position"] == 2
    assert result["tiers"]["master"]["pool_size"] == 4
    assert result["disclaimer"] == DISCLAIMER
    assert "my-private-id" not in str(result) and "PRIVATE" not in str(result)
    changed = analyze_genius_ranking(board, "my-private-id", season=SEASON,
                                    what_if={"alphaCount": 200, "pyramidCount": 58, COMBINED_KEYS[2]: 1})
    gm = changed["tiers"]["grandmaster"]
    assert (gm["alpha_gap"], gm["pyramid_gap"], gm["combined_gap"], gm["tier_position"]) == (20, 2, 1, None)
    assert board[0]["alphaCount"] == 220
    assert analyze_genius_ranking(board, "missing", season=SEASON)["status"] == "self_not_on_board"


def test_single_dimension_threshold_recalculates_tied_peer_scores():
    self_row = row("me", 90) | {"operatorAvg": 92}
    competitors = [row("better-in-one", 90) | {"operatorAvg": 5},
                   *[row(f"base-{i}", alphas=40, pyramids=0) for i in range(48)]]
    result = analyze_genius_ranking([self_row, *competitors], "me", season=SEASON)
    tier = result["tiers"]["grandmaster"]
    assert tier["quota_cutoff"] == 1 and tier["tier_position"] == 2
    weak = tier["dimensions"][0]
    assert (weak["dimension"], weak["rank"], weak["need_single_dim"], weak["in_quota_median"]) == ("operatorAvg", 2, 5, 5)
    other = analyze_genius_ranking([self_row, *competitors], "me", season=SEASON, what_if={"operatorAvg": 5})
    assert other["tiers"]["grandmaster"]["tier_position"] == 1


def test_board_pagination_sanitizes_cache_and_caps_concurrency(tmp_path):
    class Board:
        def __init__(self):
            self.calls = []
            self.lock = Lock()
            self.active = self.peak = 0

        def get_genius_board_page(self, season, *, offset=0, limit=100):
            assert season == SEASON
            with self.lock:
                self.calls.append(offset)
                self.active += 1
                self.peak = max(self.active, self.peak)
            time.sleep(0.015)
            with self.lock:
                self.active -= 1
            return {"count": 305, "results": [row(f"raw-user-{i}") for i in range(offset, min(305, offset + limit))]}

    brain = Board()
    board = fetch_genius_board(brain, SEASON, cache_dir=tmp_path, max_workers=8)
    assert len(board) == 305 and sorted(brain.calls) == [0, 100, 200, 300] and brain.peak == 2
    assert board[0]["key"] == identity_key("raw-user-0")
    assert "raw-user" not in (tmp_path / f"genius_board_{SEASON}.json").read_text()
    assert fetch_genius_board(brain, SEASON, cache_dir=tmp_path) == board
    assert len(brain.calls) == 4
    fetch_genius_board(brain, SEASON, cache_dir=tmp_path, max_age_hours=0)
    assert len(brain.calls) == 8
    with pytest.raises(ValueError):
        fetch_genius_board(brain, "../../escape", cache_dir=tmp_path)


def test_brain_board_self_and_prod_poll_transport(tmp_path):
    endpoint = "/alphas/abc/correlations/prod"
    c = client(tmp_path, auth(),
               ("GET", "/users/self", response(body={"id": "self-fixture"})),
               ("GET", "/consultant/boards/genius", response(body={"count": 0, "results": []})),
               ("GET", endpoint, response(202, **{"Retry-After": "0.25"})),
               ("GET", endpoint, response(body={"max": None}, **{"Retry-After": "1000"})),
               ("GET", endpoint, response(body={"max": 0.29})))
    assert c.get_self_id() == c.get_self_id() == "self-fixture"
    c.get_genius_board_page(SEASON, offset=100)
    assert c.session.calls[-1][2]["params"] == {"date": SEASON, "aggregate": "user", "offset": 100, "limit": 100}
    sleeps = []
    assert c.poll_prod_correlation("abc", sleep_fn=sleeps.append)["max"] == 0.29
    assert sleeps == [2, 60]


@pytest.mark.parametrize("code", [412, 403, 429])
def test_prod_poll_terminal_4xx(tmp_path, code):
    c = client(tmp_path, auth(), ("GET", "/alphas/a/correlations/prod", response(code)))
    with pytest.raises(BrainHTTPError) as err:
        c.poll_prod_correlation("a", sleep_fn=lambda _: pytest.fail("terminal error must not sleep"))
    assert err.value.status_code == code


def test_prod_poll_times_out_without_fake_score(tmp_path):
    c = client(tmp_path, auth(), ("GET", "/alphas/a/correlations/prod", response(202, **{"Retry-After": "12"})))
    assert c.poll_prod_correlation("a", poll_timeout=1, sleep_fn=lambda _: None) == {
        "status": "pending", "max": None, "timed_out": True,
    }


@pytest.fixture(autouse=True)
def environment_credentials(monkeypatch):
    # The scripted transport is the only consumer.
    from uuid import uuid4
    monkeypatch.setenv("BRAIN_EMAIL", uuid4().hex + "@example.invalid")
    monkeypatch.setenv("BRAIN_PASSWORD", uuid4().hex)
