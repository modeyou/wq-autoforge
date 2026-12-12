"""Shared field-quality profiling and prompt ordering."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value) else None


def field_profile(row: Mapping, *, prior: Mapping | None = None) -> dict:
    field_id = row.get("id")
    if not isinstance(field_id, str) or not field_id:
        raise ValueError("field metadata is missing an id")
    prior = prior or {}
    coverage = _number(row.get("coverage"))
    if coverage is None:
        coverage = _number(prior.get("cov_mean_recent"))
    flags = [str(flag).split("(", 1)[0] for flag in prior.get("flags", []) if isinstance(flag, str)]
    if coverage is None:
        tier = 2 if "BACKFILL_REQUIRED" in flags else 1
        if "UNKNOWN_COVERAGE" not in flags:
            flags.append("UNKNOWN_COVERAGE")
    elif coverage >= 0.35:
        tier = 0
    elif coverage >= 0.15:
        tier = 1
    else:
        tier = 2
    desc = re.sub(r"\s+", " ", str(row.get("description") or "")).strip()[:80]
    return {
        "id": field_id,
        "type": row.get("type"),
        "alphaCount": row.get("alphaCount"),
        "cov": round(coverage, 2) if coverage is not None else None,
        "coverage_raw": coverage,
        "tier": tier,
        "desc": desc,
        "flags": flags,
        "cadence": prior.get("cadence"),
        "window_floor": prior.get("window_floor"),
    }


def field_sort_key(profile: Mapping) -> tuple:
    count = _number(profile.get("alphaCount"))
    return (
        profile.get("tier", 2),
        count is None,
        count or 0,
        -(profile.get("coverage_raw") or 0),
        profile.get("id") or "",
    )


def ranked_field_profiles(rows, *, prior_by_id: Mapping[str, Mapping] | None = None, limit=None) -> list[dict]:
    prior_by_id = prior_by_id or {}
    profiles = []
    for row in rows:
        field_id = row.get("id") if isinstance(row, Mapping) else None
        if not isinstance(field_id, str) or not field_id:
            continue
        profile = field_profile(row, prior=prior_by_id.get(field_id))
        profiles.append(profile)
    profiles.sort(key=field_sort_key)
    return profiles[:limit] if limit is not None else profiles


def public_field_profile(profile: Mapping) -> dict:
    return {key: profile.get(key) for key in ("id", "tier", "type", "alphaCount", "cov", "desc")}
