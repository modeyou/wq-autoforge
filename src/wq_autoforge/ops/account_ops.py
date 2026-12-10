"""Read-only, allowlisted account summaries."""

from collections import defaultdict
from datetime import date, datetime, timezone
from math import fsum
import re

from ..brain.client import BrainError
from ..brain.pnl_cache import paginated
from .genius_rank import number

RULE_POINTS = 100_000
RULE_MIN_MEMBERS = 10


def _day(value):
    try:
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        if (stamp := number(value)) is not None:
            return datetime.fromtimestamp(stamp / 1000 if stamp > 1e11 else stamp, timezone.utc).date()
    except (ValueError, OverflowError, OSError):
        return None
    return None


def collect_osmosis_status(brain) -> dict:
    groups = defaultdict(list)
    ids = set()
    for row in paginated(lambda **page: brain.get_user_alphas(stage="OS", **page)):
        if row.get("stage", "OS") != "OS":
            continue
        settings = row.get("settings") or {}
        region, delay, aid = settings.get("region"), settings.get("delay"), row.get("id")
        points = row.get("osmosisPoints")
        points = 0 if points is None else points
        if (not isinstance(region, str) or not re.fullmatch(r"[A-Z0-9_]{2,16}", region)
                or type(delay) is not int or delay < 0
                or not isinstance(aid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", aid)
                or aid in ids or type(points) is not int or points < 0):
            raise BrainError("BRAIN returned invalid or duplicate Osmosis alpha data")
        ids.add(aid)
        groups[region, delay].append((row, points))

    scopes = []
    for (region, delay), rows in sorted(groups.items()):
        active = sum(row.get("status") == "ACTIVE" for row, _ in rows)
        allocated = []
        for row, points in rows:
            if points:
                submitted = _day(row.get("dateSubmitted"))
                kind = row.get("type") or "REGULAR"
                allocated.append({"alpha_id": row["id"], "points": points,
                                  "type": kind if kind in ("REGULAR", "SUPER") else "OTHER",
                                  "submitted": submitted.isoformat() if submitted else None})
        total = sum(a["points"] for a in allocated)
        verdict = ("EMPTY" if total == 0 else
                   "VALID" if total == RULE_POINTS and len(allocated) >= RULE_MIN_MEMBERS else "BROKEN")
        scopes.append({
            "scope": f"{region}/D{delay}", "region": region, "delay": delay, "total_os": len(rows),
            "active_os": active, "super_os": sum(row.get("type") == "SUPER" for row, _ in rows),
            "allocated_count": len(allocated), "points_total": total, "verdict": verdict,
            "members_needed": max(0, RULE_MIN_MEMBERS - active) if verdict == "EMPTY" else 0,
            "top_allocations": sorted(allocated, key=lambda a: (-a["points"], a["alpha_id"]))[:5],
        })
    return {"total_os_alphas": len(ids), "rule_points": RULE_POINTS, "rule_min_members": RULE_MIN_MEMBERS,
            "valid_scopes": sum(s["verdict"] == "VALID" for s in scopes),
            "broken_scopes": sum(s["verdict"] == "BROKEN" for s in scopes), "scopes": scopes}


def collect_payment_summary(brain) -> dict:
    response = brain.get_base_payment()
    if not isinstance(response, dict):
        raise BrainError("BRAIN returned an invalid base payment summary")
    records = response.get("records")
    if isinstance(records, dict):
        records = records.get("records")
    if records is not None and not isinstance(records, list):
        raise BrainError("BRAIN returned invalid base payment records")
    by_day = defaultdict(list)
    for row in records or []:
        if isinstance(row, dict):
            stamp, value = row.get("date", row.get("Date")), row.get("value", row.get("Value"))
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            stamp, value = row[:2]
        else:
            continue
        if (day := _day(stamp)) is not None and (amount := number(value)) is not None:
            by_day[day].append(amount)
    weeks = defaultdict(list)
    for day, values in sorted(by_day.items()):
        year, week, _ = day.isocalendar()
        weeks[f"{year}-W{week:02d}"].append(fsum(values))
    weekly = []
    for week in sorted(weeks)[-12:]:
        values = weeks[week]
        total = fsum(values)
        weekly.append({"week": week, "total": total, "days": len(values), "daily_avg": total / len(values)})
    currency = response.get("currency")
    return {"currency": currency if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency) else None,
            **{key: number(response.get(key)) for key in ("yesterday", "current", "previous", "ytd", "total")},
            "weekly": weekly, "total_days": len(by_day),
            "coverage_start": min(by_day).isoformat() if by_day else None,
            "coverage_end": max(by_day).isoformat() if by_day else None}


def collect_account_ops(brain) -> dict:
    return {"osmosis": collect_osmosis_status(brain), "payment": collect_payment_summary(brain)}
