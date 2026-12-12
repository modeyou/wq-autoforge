"""Seasonal, account-scoped inventory; only an explicit refresh reads BRAIN."""

from datetime import datetime, timezone
import json
import re

from ..brain.client import BrainError
from ..brain.pnl_cache import paginated
from ..filelock import atomic_write_json, file_lock
from ..gates.ast_corrector import expression_inventory
from .genius_rank import (DIMS, analyze_cached_ranking, current_ny_season, fetch_genius_board,
                          identity_key, number, read_cached_genius_board)


def _season(value):
    if number(value) is not None:
        stamp = datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
    else:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if not stamp.tzinfo:
            raise ValueError("Submission time lacks timezone")
    return current_ny_season(stamp)


def _inventory(brain, season):
    ids, operators, fields, issues = set(), set(), set(), set()
    seen = set()
    for row in paginated(lambda **page: brain.get_user_alphas(stage="OS", **page)):
        aid = row.get("id")
        if (not isinstance(aid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", aid)
                or aid in seen or row.get("stage", "OS") != "OS"):
            raise BrainError("Invalid or duplicate OS Alpha")
        seen.add(aid)
        if row.get("type") == "SUPER":
            continue
        try:
            if _season(row.get("dateSubmitted")) != season:
                continue
        except (ValueError, OSError, OverflowError):
            issues.add("提交日期缺失或无效")
            continue
        if row.get("type") != "REGULAR":
            issues.add("存在未知 Alpha 类型")
            continue
        ids.add(aid)
        regular = row.get("regular") or {}
        if not isinstance(regular, dict) or not regular.get("code"):
            regular = brain.get_alpha_details(aid).get("regular") or {}
        inventory = expression_inventory(regular.get("code") if isinstance(regular, dict) else None)
        if not inventory.ok:
            issues.add("部分表达式无法解析")
            continue
        operators.update(inventory.operators_used)
        fields.update(inventory.fields_used)
    return {"ids": sorted(ids), "operators": sorted(operators), "fields": sorted(fields),
            "issues": sorted(issues), "synced": datetime.now(timezone.utc).isoformat()}


def refresh_baseline(svc):
    season = current_ny_season()
    cache = svc.data / "genius_cache"
    path = cache / f"inventory_{season}.json"
    with file_lock(path.with_suffix(".lock")), svc.read_brain() as brain:
        key = identity_key(brain.get_self_id())
        data = _inventory(brain, season)
        fetch_genius_board(brain, season, cache_dir=cache, refresh=True)
        atomic_write_json(path, {**data, "key": key})
        svc.store.set_runtime_kv("genius_self_key", key)
    return baseline(svc)["summary"]


def baseline(svc):
    season = current_ny_season()
    cache = svc.data / "genius_cache"
    key = svc.store.get_runtime_kv("genius_self_key")
    summary = {"season": season, "issues": ["尚未同步当季提交明细"]}
    result = {"summary": summary, "ids": set()}
    try:
        data = json.loads((cache / f"inventory_{season}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return result
    except (OSError, ValueError, TypeError):
        summary["issues"] = ["当季基准缓存损坏，请重新同步"]
        return result
    try:
        if not key or data.get("key") != key:
            return result
        board = read_cached_genius_board(season, cache) or []
        own = next((r for r in board if r.get("key") == key), {})
        issues = list(data["issues"])
    except (OSError, ValueError, KeyError, TypeError):
        summary["issues"] = ["当季基准缓存损坏，请重新同步"]
        return result
    summary.update(issues=issues, synced=data["synced"], count=len(data["ids"]))
    result.update(ids=set(data["ids"]), operators=set(data["operators"]), fields=set(data["fields"]),
                  board=board, key=key, own=own)
    for metric, items in [("alphaCount", "ids"), ("operatorCount", "operators"), ("fieldCount", "fields")]:
        if number(own.get(metric)) != len(result[items]):
            issues.append(f"{metric} 与榜单未对齐")
    if any(number(own.get(k)) is None for k in ("operatorAvg", "fieldAvg")):
        issues.append("榜单均值不完整")
    return result


def project(base, rows):
    if base["summary"]["issues"]:
        return {"issues": base["summary"]["issues"]}
    if not rows or any(not row["selectable"] for row in rows):
        raise ValueError("仅可试算未提交且可解析的 READY 普通 Alpha")
    own = base["own"]
    n = own["alphaCount"]
    changes = {"alphaCount": n + len(rows)}
    added = {}
    for name in ("operator", "field"):
        items = name + "s"
        added[items] = sorted(set().union(*(r[items] for r in rows)) - base[items])
        changes[name + "Count"] = own[name + "Count"] + len(added[items])
        changes[name + "Avg"] = (own[name + "Avg"] * n + sum(r[name + "_count"] for r in rows)) / changes["alphaCount"]

    def scenario(overrides):
        analysis = analyze_cached_ranking(base["board"], base["key"], season=base["summary"]["season"],
                                          what_if=overrides)
        return {"values": {k: analysis["self"][k] for k in (*DIMS, "alphaCount")},
                "positions": {k: v["tier_position"] for k, v in analysis["tiers"].items()}}
    return {"added": added, "before": scenario({}), "after": scenario(changes)}
