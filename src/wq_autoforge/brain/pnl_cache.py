"""Incremental cache of daily PnL changes for active, submitted OS alphas."""

import json
from pathlib import Path
import re
from time import time

from ..filelock import atomic_write_json, file_lock
from ..gates.correlation import pnl_to_daily_returns
from .client import BrainError


def paginated(fetch, *, limit=50):
    """Use the service's actual page size and fail on incomplete results."""
    offset = 0
    total = None
    while True:
        page = fetch(limit=limit, offset=offset)
        if not isinstance(page, dict) or not isinstance(rows := page.get("results"), list) or any(
            not isinstance(row, dict) for row in rows
        ):
            raise BrainError("BRAIN returned an invalid page")
        count = page.get("count")
        if type(count) is not int or count < 0 or (total is not None and count != total):
            raise BrainError("BRAIN paginated count is missing or changed")
        total = count
        if offset + len(rows) > total or not rows and offset < total:
            raise BrainError("BRAIN pagination returned incomplete results")
        yield from rows
        offset += len(rows)
        if offset == total:
            return


class LocalOSPoolCache:
    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)

    def sync_region(self, client, region: str, max_age_hours: float = 24, *,
                    alpha_type: str | None = None) -> dict[str, dict[str, float]]:
        if alpha_type not in {None, "REGULAR", "SUPER"}:
            raise ValueError("Invalid alpha type")
        region = region.upper()
        if not re.fullmatch(r"[A-Z0-9_]{2,16}", region):
            raise ValueError("Invalid region")
        scope = region if alpha_type is None else f"{region}_{alpha_type}"
        path = self.cache_dir / f"{scope}_os_daily.json"
        with file_lock(path.with_suffix(".lock")):
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                cached = {"synced_at": 0, "alphas": {}}
            existing = cached["alphas"]
            if time() - cached["synced_at"] < max_age_hours * 3600:
                return {alpha: row["daily"] for alpha, row in existing.items()}

            active = {}
            for row in paginated(lambda **page: client.get_user_alphas(
                stage="OS", status="ACTIVE", **{"settings.region": region}, **page
            )):
                settings = row.get("settings") or {}
                if (settings.get("region", region) != region or row.get("stage", "OS") != "OS"
                        or row.get("status", "ACTIVE") != "ACTIVE"):
                    continue
                if alpha_type is not None and row.get("type") != alpha_type:
                    continue
                alpha = row.get("id")
                if not isinstance(alpha, str) or not alpha or alpha in active:
                    raise BrainError("BRAIN active OS list has a missing or duplicate alpha ID")
                revision = row.get("dateModified")
                old = existing.get(alpha)
                if revision is not None and old and old.get("revision") == revision:
                    active[alpha] = old
                else:
                    daily = pnl_to_daily_returns(client.get_alpha_pnl(alpha))
                    if not daily:
                        raise BrainError("BRAIN OS alpha has no daily PnL")
                    active[alpha] = {"revision": revision, "daily": daily}
            atomic_write_json(path, {"synced_at": time(), "alphas": active})
        return {alpha: row["daily"] for alpha, row in active.items()}
