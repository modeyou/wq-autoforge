"""Read-only candidate workbench. Historical rejects never become candidate records."""

from collections import Counter
import json
import re

from ..config import load_tracks_config
from ..gates.ast_corrector import expression_inventory
from .season_inventory import baseline, project

METRICS = ("sharpe", "fitness", "turnover", "returns", "margin", "drawdown")
CATEGORIES = ("track", "status", "tier", "region", "universe", "delay", "dataset_id", "theme_id",
              "pyramid_key", "robustness_verdict", "neutralization", "reason", "alpha_type",
              "atom_status", "regular_status", "powerpool_status", "research_status")
NUMBERS = (*METRICS, "two_year", "sub", "cv", "self_corr", "prod_corr", "mutual_corr",
           "operator_count", "operator_types", "field_count", "dataset_count", "decay", "truncation",
           "new_operators", "new_fields", "theme_multiplier")
VIEWS = ("all", "READY", "REVIEW_B", "PURE_PPA", "premium", "super", "manual", "stable", "risk", "history")


def _historical(db):
    rejected = {}
    for event in db.execute("""SELECT run_id, payload_json FROM events
                            WHERE event_type='CANDIDATE_REJECTED'
                            AND json_extract(payload_json,'$.gate')='pyramid_checks' ORDER BY id"""):
        payload = json.loads(event["payload_json"])
        reasons = payload.get("reasons") or []
        if reasons and all(re.fullmatch(r"risk-neutralized .+ is missing or invalid", s) for s in reasons):
            reason = "缺 RN 证据"
        elif len(reasons) == 1 and re.fullmatch(r"turnover [0-9.]+ is below [0-9.]+", reasons[0]):
            reason = "低于换手下限"
        else:
            continue
        rejected[event["run_id"], payload["alpha_id"]] = (reason, reasons)
    return rejected


def _records(store, history: bool | None = None):
    """Read both pools for search, or just the requested pool for detail and projection."""
    with store._connection() as db:
        db.execute("BEGIN")
        rows = {}
        if history is not True:
            sql = """SELECT c.*,s.operator_count,s.single_dataset,s.two_year_sharpe,s.risk_neut_json,
                     s.raw_summary_json FROM candidates c LEFT JOIN simulations s
                     ON s.run_id=c.run_id AND s.alpha_id=c.alpha_id ORDER BY s.sim_id"""
            rows = {r["alpha_id"]: store._decoded_row(r) for r in db.execute(sql)}
        if history is not False:
            rejects = _historical(db)
            sql = """SELECT s.*, r.seed_id, r.track, i.dataset_id,i.theme_id,i.pyramid_key,
                     r.region,r.universe,r.delay FROM simulations s JOIN runs r USING(run_id)
                     LEFT JOIN idea_seeds i ON r.seed_id=i.seed_id
                     WHERE r.track='pyramid' AND s.alpha_id IS NOT NULL
                     AND NOT EXISTS(SELECT 1 FROM candidates c WHERE c.alpha_id=s.alpha_id)
                     ORDER BY s.sim_id"""
            for record in db.execute(sql):
                key = record["run_id"], record["alpha_id"]
                if key not in rejects:
                    continue
                reason, gaps = rejects[key]
                row = store._decoded_row(record)
                row.update(status="REVIEW", tier=None, reason=reason, robustness_verdict="未验证",
                           robustness_json={"shortfalls": gaps}, metrics_json={k: row[k] for k in METRICS},
                           self_corr=None, prod_corr=None, mutual_corr=None)
                rows[row["alpha_id"]] = row
        if not rows:
            return rows
        sql = """SELECT alpha_id,check_name,result,actual_val FROM checks
                 WHERE alpha_id IN (SELECT value FROM json_each(?))
                 AND (check_name IN ('LOW_SUB_UNIVERSE_SHARPE','LOW_2Y_SHARPE','CONCENTRATED_WEIGHT')
                      OR result='FAIL') ORDER BY alpha_id, id"""
        for check in db.execute(sql, (json.dumps(list(rows)),)):
            row = rows[check["alpha_id"]]
            if check["check_name"] == "LOW_SUB_UNIVERSE_SHARPE":
                row["sub"] = check["actual_val"]
            if check["check_name"] == "LOW_2Y_SHARPE" and row.get("two_year_sharpe") is None:
                row["two_year_sharpe"] = check["actual_val"]
            if check["result"] == "FAIL" or (check["check_name"] == "CONCENTRATED_WEIGHT"
                                             and check["result"] == "WARNING"):
                row.setdefault("warnings", []).append(check["check_name"])
    return rows


def _enrich(row, base):
    rb = row["robustness_json"] or {}
    row["cv"] = rb.get("recent_3y_cv")
    row["two_year"] = row.get("two_year_sharpe")
    for key in METRICS:
        value = row["metrics_json"].get(key)
        scale = 10000 if key == "margin" else 100 if key in ("turnover", "drawdown", "returns") else 1
        row[key] = value * scale if value is not None else None
    for key in ("neutralization", "decay", "truncation"):
        row[key] = row["settings_json"].get(key)
    warnings = row.setdefault("warnings", [])
    warnings.extend((row.get("raw_summary_json") or {}).get("warnings", []))
    if rb.get("submission_check_pending"):
        warnings.append("提交检查待核验")
    if "RN_UNAVAILABLE" in rb.get("warnings", []) and "RN_UNAVAILABLE" not in warnings:
        warnings.append("RN_UNAVAILABLE")
    if row["robustness_verdict"] == "REJECT":
        warnings.append("3Y 拒绝")
    if row["two_year"] is not None and row["two_year"] <= 0:
        warnings.append("2Y 非正")
    row["selectable"] = False
    if row["track"] == "super_alpha":
        for name in ("self", "mutual"):
            if row[name + "_corr"] == 0 and not rb.get(name + "_peer_count"):
                row[name + "_corr"] = None
                warnings.append(name.title() + " 无可核实对照")
        return
    inv = expression_inventory(row["expression"])
    if not inv.ok:
        warnings.append("表达式解析失败")
        return
    row.update(operators=inv.operators_used, fields=inv.fields_used, operator_types=len(inv.operators_used),
               field_count=inv.field_count, dataset_count=1 if row.get("single_dataset") else None)
    row["estimated"] = row.get("operator_count") is None
    if row["estimated"]:
        row["operator_count"] = inv.operator_count
    row["selectable"] = row["status"] == "READY" and row["alpha_id"] not in base["ids"]
    if not base["summary"]["issues"]:
        for key in ("operators", "fields"):
            added = sorted(set(row[key]) - base[key])
            row["added_" + key] = added
            row["new_" + key] = len(added)


def _views(row):
    if row["status"] == "REVIEW":
        return ["history"]
    tags = ["all"]
    if row["tier"] in ("S+", "S", "A"):
        tags.append("premium")
    if row["tier"] in ("36", "35"):
        tags.append("super")
    if row["status"] in {"READY", "REVIEW_B", "PURE_PPA"}:
        tags.append(row["status"])
    if row["status"] == "REVIEW_B":
        tags.append("manual")
    if row["robustness_verdict"] == "PASS":
        tags.append("stable")
    if row["warnings"]:
        tags.append("risk")
    return tags


def search(svc, query):
    base = baseline(svc)
    rows = _records(svc.store)
    options = {k: set() for k in CATEGORIES}
    counts, matches = Counter(), []
    if (query.view not in VIEWS or query.sort not in (*CATEGORIES, *NUMBERS, "created_at", "alpha_id")
            or set(query.filters) - set(CATEGORIES) or set(query.ranges) - set(NUMBERS)):
        raise ValueError("未知筛选项")
    for lo, hi in query.ranges.values():
        if lo is not None and hi is not None and lo > hi:
            raise ValueError("区间下限不能超过上限")
    for row in rows.values():
        _enrich(row, base)
        views = _views(row)
        for k in options:
            if row.get(k) not in (None, ""):
                options[k].add(str(row[k]))
        if any(str(row.get(k)) != v for k, v in query.filters.items()):
            continue
        if query.text.casefold() not in (row["alpha_id"] + " " + row["expression"] + " " +
                                         " ".join(row.get("operators", []))).casefold():
            continue
        day = row["created_at"][:10]
        if query.start and day < query.start.isoformat() or query.end and day > query.end.isoformat():
            continue
        if any(row.get(k) is None or lo is not None and row[k] < lo or hi is not None and row[k] > hi
               for k, (lo, hi) in query.ranges.items()):
            continue
        counts.update(views)
        if query.view not in views:
            continue
        matches.append(row)
    matches.sort(key=lambda r: (r.get(query.sort) is not None, r.get(query.sort)), reverse=query.desc)
    matches.sort(key=lambda r: r.get(query.sort) is None)
    start = (query.page - 1) * 50
    return {"rows": matches[start:start + 50], "total": len(matches), "counts": counts,
            "options": {k: sorted(v) for k, v in options.items()}, "baseline": base["summary"]}


def basket(svc, ids):
    if len(ids) != len(set(ids)):
        raise ValueError("重复 Alpha")
    base = baseline(svc)
    records = _records(svc.store, False)
    rows = [records[aid] for aid in ids]
    for row in rows:
        _enrich(row, base)
    return project(base, rows)


def detail(svc, aid, history):
    store = svc.store
    row = _records(store, history)[aid]
    _enrich(row, baseline(svc))
    seed = store.get_idea_seed(row["seed_id"]) if row["seed_id"] else None
    row["hypothesis"] = (seed or {}).get("hypothesis")
    row["prototypes"] = (seed or {}).get("prototype_expressions_json", [])
    with store._connection() as db:
        row["checks"] = [dict(c) for c in db.execute(
            "SELECT check_name,result,actual_val,limit_val,raw_json FROM checks WHERE alpha_id=? ORDER BY id", (aid,))]
        row["trajectory"] = [dict(s) for s in db.execute("""
            SELECT b.phase,s.alpha_id,s.expression,s.sharpe,s.fitness,s.two_year_sharpe,s.status,
                   json_extract(s.raw_summary_json,'$.origin.requested_strategy') strategy
            FROM simulations s LEFT JOIN batches b ON s.batch_id=b.batch_id
            WHERE s.run_id=? ORDER BY s.sim_id""", (row["run_id"],))]
        row["diagnoses"] = [json.loads(r[0]) for r in db.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND event_type='REPAIR_DIAGNOSIS' ORDER BY id",
            (row["run_id"],))]
    cfg = load_tracks_config(svc.config / "tracks.json")
    gaps = list(row["robustness_json"].get("shortfalls") or [])
    if row["track"] == "super_alpha" and row["tier"] != "36":
        tier = "36" if row["tier"] == "35" else "35"
        policy = getattr(cfg.super_alpha, "tier_" + tier)
        for k, limit, direction in (("sharpe", policy.min_sharpe, 1), ("fitness", policy.min_fitness, 1),
                                    ("prod_corr", policy.max_prod_corr, -1)):
            if row.get(k) is None:
                gaps.append(f"{tier} · {k} 未验证")
            elif (delta := (limit - row[k]) * direction) > 0:
                gaps.append(f"{tier} · {k} {'需提高' if direction > 0 else '需降低'} {delta:.4g}")
    elif row["track"] == "theme" and row["tier"] == "A":
        gaps.append(f"S · Fitness ≥ {cfg.theme.star_s_fitness}，ProdCorr ≤ {cfg.theme.star_s_prod_corr}")
    elif row["track"] == "pyramid" and row["tier"] == "A":
        gaps.append(f"S · 常规算子上限 {cfg.pyramid.max_operators}")
    row["gaps"] = gaps
    return row
