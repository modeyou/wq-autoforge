"""Six-dimensional Genius estimates, based on BRAIN forum post 45532164672279."""

from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from math import floor, isfinite
from pathlib import Path
from statistics import median
from time import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..brain.client import BrainClient, BrainError
from ..filelock import atomic_write_json, file_lock

LEVELS = {"grandmaster": (220, 60, 2.0), "master": (120, 30, 1.0), "expert": (20, 10, 0.5)}
QUOTA = {"grandmaster": (75, 0.02), "master": (250, 0.08), "expert": (675, 0.20)}
HIGHER_DIMS = ("operatorCount", "fieldCount", "communityActivity", "maxSimulationStreak")
LOWER_DIMS = ("operatorAvg", "fieldAvg")
COMBINED_KEYS = ("combinedAlphaPerformance", "combinedSelectedAlphaPerformance",
                 "combinedPowerPoolAlphaPerformance", "combinedOsmosisPerformance")
DIMS = HIGHER_DIMS + LOWER_DIMS
STAT_KEYS = ("alphaCount", "pyramidCount") + COMBINED_KEYS + DIMS
DISCLAIMER = "Quota cutoffs are community estimates; Completed Referrals is not exposed by API."

try:
    NY = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    NY = timezone(timedelta(hours=-5))


def ny_now(now=None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(NY)


def current_ny_season(now=None) -> str:
    today = ny_now(now)
    return date(today.year, (today.month - 1) // 3 * 3 + 1, 1).isoformat()


def season_date(season: str) -> date:
    parsed = date.fromisoformat(season)
    if season != parsed.isoformat() or parsed.day != 1 or parsed.month not in (1, 4, 7, 10):
        raise ValueError("Season must be a NY quarter start (YYYY-MM-01)")
    return parsed


def number(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def identity_key(user_id: str) -> str:
    return sha256(user_id.encode("utf-8")).hexdigest()


def _cache_path(cache_dir, season):
    season_date(season)
    return Path(cache_dir) / f"genius_board_{season}.json"


def _read_cache(path, max_age_hours):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or number(data.get("fetched_at")) is None or not isinstance(data.get("board"), list):
        raise ValueError("Invalid Genius board cache; refresh it explicitly")
    return data["board"] if max_age_hours is None or time() - data["fetched_at"] < max_age_hours * 3600 else None


def read_cached_genius_board(season: str, cache_dir: Path) -> list[dict] | None:
    return _read_cache(_cache_path(cache_dir, season), None)


def _board_page(page) -> tuple[int, list[dict]]:
    if not isinstance(page, dict) or type(page.get("count")) is not int or page["count"] < 0 or not isinstance(page.get("results"), list):
        raise BrainError("BRAIN Genius board returned an invalid page")
    return page["count"], page["results"]


def fetch_genius_board(client: BrainClient, season: str, *, cache_dir: Path,
                       max_age_hours: float = 12.0, refresh: bool = False, max_workers: int = 2) -> list[dict]:
    path = _cache_path(cache_dir, season)
    if not refresh and (cached := _read_cache(path, max_age_hours)) is not None:
        return cached
    with file_lock(path.with_suffix(".lock")):
        if not refresh and (cached := _read_cache(path, max_age_hours)) is not None:
            return cached
        total, first = _board_page(client.get_genius_board_page(season, limit=100))
        if len(first) > total or (total and not first):
            raise BrainError("BRAIN Genius board page length does not match count")
        rows = list(first)
        if 0 < len(first) < total:
            size = len(first)

            def page(offset):
                count, records = _board_page(client.get_genius_board_page(season, offset=offset, limit=size))
                if count != total or len(records) != min(size, total - offset):
                    raise BrainError("BRAIN Genius board changed during pagination")
                return records

            with ThreadPoolExecutor(max_workers=max(1, min(2, max_workers))) as pool:
                for records in pool.map(page, range(size, total, size)):
                    rows.extend(records)
        board = []
        seen = set()
        for row in rows:
            user = row.get("user") if isinstance(row, dict) else None
            if not isinstance(user, str) or not user or user in seen:
                raise BrainError("BRAIN Genius board has missing or duplicate identities")
            seen.add(user)
            board.append({"key": identity_key(user), **{k: number(row.get(k)) for k in STAT_KEYS}})
        atomic_write_json(path, {"fetched_at": time(), "board": board})
        return board


def parse_what_if(text: str) -> dict[str, float]:
    changes = {}
    for part in text.split(",") if text.strip() else []:
        key, sep, value = part.strip().partition("=")
        key = key.strip()
        if not sep or key in changes:
            raise ValueError("Use distinct field=value pairs separated by commas")
        changes[key] = float(value)
    _validate_changes(changes)
    return changes


def _validate_changes(changes):
    for key, value in changes.items():
        if key not in STAT_KEYS or number(value) is None or value < 0:
            raise ValueError("What-If accepts only known Genius metrics and finite nonnegative values")


def _gaps(row, level):
    thresholds = LEVELS[level]
    combined = max((v for k in COMBINED_KEYS if (v := number(row.get(k))) is not None), default=None)
    vals = (number(row.get("alphaCount")), number(row.get("pyramidCount")), combined)
    return {k: max(0, target - val) if val is not None else None for k, target, val in
            zip(("alpha_gap", "pyramid_gap", "combined_gap"), thresholds, vals)}


def _score_value(row, dim):
    value = number(row.get(dim))
    if value is None:
        return float("inf")
    return -value if dim in HIGHER_DIMS else value


def _rank_tier(self_row, peers, level, n_base):
    gaps = _gaps(self_row, level)
    eligible = all(gap == 0 for gap in gaps.values())
    cap, share = QUOTA[level]
    quota = min(cap, floor(n_base * share + 0.5))
    cohort = [row for row in peers if all(g == 0 for g in _gaps(row, level).values())]
    pool = cohort + ([self_row] if eligible else [])
    columns = {dim: sorted(_score_value(row, dim) for row in pool) for dim in DIMS}

    def ranks(row):
        return {dim: bisect_left(columns[dim], _score_value(row, dim)) + 1 for dim in DIMS}

    own = ranks(self_row)
    scores = sorted((sum(ranks(row).values()), i, row) for i, row in enumerate(pool))
    total = sum(own.values()) if eligible and all(number(self_row.get(k)) is not None for k in DIMS) else None
    pos = bisect_left([s[0] for s in scores], total) + 1 if total is not None else None
    cutoff = scores[min(quota, len(scores)) - 1][0] if quota and scores else None
    winners = [row for score, _, row in scores if cutoff is not None and score <= cutoff]
    dimensions = []
    for dim in DIMS:
        values = [v for row in winners if (v := number(row.get(dim))) is not None]
        dimensions.append({"dimension": dim, "value": number(self_row.get(dim)),
                           "rank": own[dim] if number(self_row.get(dim)) is not None else None,
                           "in_quota_median": median(values) if values else None, "need_single_dim": None})
    dimensions.sort(key=lambda item: (item["rank"] is None, item["rank"] or 0), reverse=True)
    if pos is not None and 0 < quota < pos:
        # Peer scores change too when a hypothetical self value ties or passes them.
        for item in dimensions:
            dim = item["dimension"]
            old = _score_value(self_row, dim)
            peer_values = [_score_value(row, dim) for row in cohort]
            ordered = sorted(peer_values)
            others = [sum(ranks(row).values()) - int(old < value) for row, value in zip(cohort, peer_values)]
            choices = sorted({value for value in peer_values if isfinite(value) and value < old})

            def reaches(value):
                own_score = total - own[dim] + bisect_left(ordered, value) + 1
                return sum(score + int(value < peer) < own_score for score, peer in zip(others, peer_values)) < quota

            lo, hi = 0, len(choices)
            while lo < hi:
                mid = (lo + hi) // 2
                if reaches(choices[mid]):
                    lo = mid + 1
                else:
                    hi = mid
            if lo:
                target = choices[lo - 1]
                item["need_single_dim"] = -target if dim in HIGHER_DIMS else target
    return {**gaps, "eligible": eligible, "pool_size": len(pool), "quota_cutoff": quota,
            "quota_rank_sum": cutoff, "rank_sum": total, "tier_position": pos,
            "in_quota": pos is not None and pos <= quota, "dimensions": dimensions}


def analyze_genius_ranking(board: list[dict], user_id: str, *, season: str,
                           what_if: dict[str, float] | None = None) -> dict:
    season_date(season)
    changes = what_if or {}
    _validate_changes(changes)
    key = identity_key(user_id)
    own = next((row for row in board if row.get("key") == key or row.get("user") == user_id), None)
    base = {"season": season, "disclaimer": DISCLAIMER}
    if own is None:
        return {**base, "status": "self_not_on_board"}
    return _analyze_board(board, own, season=season, changes=changes)


def _analyze_board(board, own, *, season, changes):
    peers = [row for row in board if row is not own]
    me = {k: number(own.get(k)) for k in STAT_KEYS} | changes
    n_base = sum((number(row.get("alphaCount")) or 0) >= 40 for row in [*peers, me])
    return {"season": season, "disclaimer": DISCLAIMER, "status": "ok", "n_base": n_base,
            "what_if": changes, "self": me, "tiers": {level: _rank_tier(me, peers, level, n_base) for level in LEVELS}}


def analyze_cached_ranking(board, key, *, season, what_if=None):
    changes = what_if or {}
    _validate_changes(changes)
    own = next((row for row in board if row.get("key") == key), None) if key else None
    if own is None:
        return {"season": season, "disclaimer": DISCLAIMER, "status": "self_not_on_board"}
    return _analyze_board(board, own, season=season, changes=changes)
