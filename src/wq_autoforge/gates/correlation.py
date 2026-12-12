"""Date-aligned PnL correlation and the shared production-query budget."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from itertools import combinations
import json
from math import isfinite
from pathlib import Path
from statistics import StatisticsError, correlation
from time import time

from ..filelock import atomic_write_json, file_lock


def _day(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise ValueError("PnL dates must be ISO dates")


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError("PnL values must be finite numbers")
    return float(value)


def pnl_to_daily_returns(pnl_rows) -> dict[str, float]:
    """Difference cumulative PnL; omit the first date, which has no baseline."""
    columns = ["date", "pnl"]
    if isinstance(pnl_rows, Mapping):
        properties = pnl_rows.get("schema", {}).get("properties")
        if properties is not None:
            columns = [prop["name"] for prop in properties]
        pnl_rows = pnl_rows["records"]
    if not isinstance(pnl_rows, Sequence) or isinstance(pnl_rows, (str, bytes)):
        raise ValueError("PnL must contain a sequence of records")
    by_date: dict[date, float] = {}
    for row in pnl_rows:
        if isinstance(row, Mapping):
            values = row
        elif isinstance(row, (list, tuple)) and len(row) == len(columns):
            values = dict(zip(columns, row))
        else:
            raise ValueError("Invalid PnL record")
        day, pnl = _day(values["date"]), _number(values["pnl"])
        if day in by_date:
            raise ValueError(f"Duplicate PnL date: {day}")
        by_date[day] = pnl
    sorted_days = sorted(by_date)
    return {end.isoformat(): _number(by_date[end] - by_date[start])
            for start, end in zip(sorted_days, sorted_days[1:])}


def _normalize_daily(daily: Mapping) -> dict[date, float]:
    result = {}
    for value, pnl in daily.items():
        day = _day(value)
        if day in result:
            raise ValueError(f"Duplicate daily return date: {day}")
        result[day] = _number(pnl)
    return result


def _pearson(a: dict, b: dict) -> float | None:
    dates = sorted(a.keys() & b.keys())
    if len(dates) < 3:
        return None
    try:
        value = correlation([a[day] for day in dates], [b[day] for day in dates])
    except StatisticsError:
        return None  # At least one series is constant over the shared dates.
    return max(-1.0, min(value, 1.0)) if isfinite(value) else None


def compute_local_self_correlation(candidate_daily: Mapping, pool_daily_map: Mapping) -> tuple[float | None, str | None]:
    """Return the highest signed Pearson correlation, or (None, None) without evidence."""
    best, best_id, _ = self_correlation_evidence(candidate_daily, pool_daily_map)
    return best, best_id


def self_correlation_evidence(candidate_daily: Mapping, pool_daily_map: Mapping) -> tuple[float | None, str | None, int]:
    """Return the highest signed correlation, its peer and the number of defined correlations."""
    candidate = _normalize_daily(candidate_daily)
    best, best_id = None, None
    count = 0
    for alpha_id in sorted(pool_daily_map):
        value = _pearson(candidate, _normalize_daily(pool_daily_map[alpha_id]))
        if value is None:
            continue
        count += 1
        if best is None or value > best:
            best, best_id = value, alpha_id
    return best, best_id, count


def compute_mutual_correlation_matrix(daily_map: Mapping) -> dict[str, dict[str, float | None]]:
    ids = sorted(daily_map)
    series = {alpha_id: _normalize_daily(daily_map[alpha_id]) for alpha_id in ids}
    matrix = {alpha_id: {other: None for other in ids} for alpha_id in ids}
    for alpha_id in ids:
        matrix[alpha_id][alpha_id] = _pearson(series[alpha_id], series[alpha_id])
    for a, b in combinations(ids, 2):
        matrix[a][b] = matrix[b][a] = _pearson(series[a], series[b])
    return matrix


class ProdCorrCooldownError(RuntimeError):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(f"Production correlation is cooling down; retry in {retry_after:.1f}s")


class ProdCorrRateLimiter:
    def __init__(self, lock_path: Path, state_path: Path, cooldown_seconds: float = 15):
        self.lock_path = Path(lock_path)
        self.state_path = Path(state_path)
        if not isfinite(cooldown_seconds) or cooldown_seconds <= 0:
            raise ValueError("Production-correlation cooldown must be positive and finite")
        self.cooldown_seconds = cooldown_seconds

    def remaining(self) -> float:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return 0.0
        if not isinstance(data, dict) or "last_requested_at" not in data:
            raise ValueError("Invalid production-correlation cooldown state")
        until = _number(data["last_requested_at"]) + self.cooldown_seconds
        if "backoff_until" in data and data["backoff_until"] is not None:
            until = max(until, _number(data["backoff_until"]))
        return max(0.0, until - time())

    def acquire(self) -> None:
        """Reserve one call now, or fail immediately with the remaining cooldown."""
        with file_lock(self.lock_path):
            remaining = self.remaining()
            if remaining > 0:
                raise ProdCorrCooldownError(remaining)
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.state_path, {"last_requested_at": time()})

    def backoff(self, seconds: float) -> None:
        """Extend cooldown when server rate-limit headers indicate low remaining quota."""
        if not isfinite(seconds) or seconds <= 0:
            return
        with file_lock(self.lock_path):
            now = time()
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                last = _number(data["last_requested_at"]) if isinstance(data, dict) and "last_requested_at" in data else now
                prev = _number(data["backoff_until"]) if isinstance(data, dict) and data.get("backoff_until") is not None else 0.0
            except (FileNotFoundError, ValueError):
                last, prev = now, 0.0
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.state_path, {"last_requested_at": last, "backoff_until": max(prev, now + seconds)})
