"""Allowlisted evidence for the human-authored China-time daily diagnosis."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ..brain.client import BrainHTTPError, CaptchaRequiredError
from ..filelock import atomic_write_text, file_lock
from ..notify.feishu import FeishuError
from .account_ops import collect_osmosis_status, collect_payment_summary
from .genius_rank import (DISCLAIMER, STAT_KEYS, analyze_genius_ranking, current_ny_season,
                          fetch_genius_board, identity_key, ny_now, number, read_cached_genius_board, season_date)

_LOOKBACK = timedelta(hours=24)


def _rows(data, key):
    rows = data if isinstance(data, list) else data.get(key, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"Invalid BRAIN {key} response")
    return rows


def _selected(row, allowed):
    return {key: value for key in allowed if (value := row.get(key)) is None
            or type(value) in (str, bool) or number(value) is not None}


def list_active_themes(brain, *, today=None):
    today = today or ny_now().date().isoformat()
    result = []
    for theme in _rows(brain.get_themes(), "results"):
        if (theme.get("startDate") or "")[:10] > today or (theme.get("endDate") or "9999-12-31")[:10] < today:
            continue
        result.append({
            **_selected(theme, ("id", "name", "multiplier", "powerPool", "startDate", "endDate", "requirements")),
            "recommended_datasets": [_selected(d, ("id", "name")) for d in theme.get("recommendedDatasets", [])],
        })
    return result


def pyramid_targets(brain, season, complete_count):
    start = season_date(season)
    end = date(start.year + (start.month == 10), (start.month + 2) % 12 + 1, 1)
    raw_counts = _rows(brain.get_pyramid_alphas(start.isoformat(), (end - timedelta(days=1)).isoformat()), "pyramids")
    raw_multipliers = _rows(brain.get_pyramid_multipliers(), "pyramids")

    def key(row):
        category = row.get("category")
        return row.get("region"), row.get("delay"), category.get("id") if isinstance(category, dict) else category

    counts = {key(row): row.get("alphaCount") for row in raw_counts}
    region_lit: dict[str, int] = {}
    region_alphas: dict[str, int] = {}
    for (reg, _d, _c), cnt in counts.items():
        if isinstance(reg, str) and type(cnt) is int and cnt >= 0:
            region_alphas[reg] = region_alphas.get(reg, 0) + cnt
            if cnt >= complete_count:
                region_lit[reg] = region_lit.get(reg, 0) + 1
    active_regions = {reg for reg, total in region_alphas.items() if total > 0}
    cells = []
    for row in raw_multipliers:
        region, delay, category = key(row)
        count, multiplier = counts.get((region, delay, category)), number(row.get("multiplier"))
        if type(count) is not int or count < 0 or not isinstance(region, str) or type(delay) is not int or not isinstance(category, str) or multiplier is None:
            continue
        cells.append({
            "region": region, "delay": delay, "category": category, "count": count,
            "multiplier": multiplier, "remaining": max(0, complete_count - count),
            "region_lit_pyramids": region_lit.get(region, 0),
            "region_total_alphas": region_alphas.get(region, 0),
        })
    return {
        "active_regions": sorted(active_regions, key=lambda reg: (-region_lit.get(reg, 0), -region_alphas.get(reg, 0), reg)),
        "half_lit": sorted((r for r in cells if r["count"] in {1, 2} and r["remaining"]),
                           key=lambda r: (-r["count"], -r["region_lit_pyramids"], -r["multiplier"], r["region"], r["category"], r["delay"])),
        "high_multiplier_unlit": sorted(
            (r for r in cells if r["count"] == 0 and r["multiplier"] > 1 and (not active_regions or r["region"] in active_regions)),
            key=lambda r: (-r["region_lit_pyramids"], -r["region_total_alphas"], -r["multiplier"], r["region"], r["category"], r["delay"]),
        )[:20],
    }


def replenishment_tickets(store, *, since=None):
    since = since or (datetime.now(timezone.utc) - _LOOKBACK).isoformat()
    return [{"at": event["created_at"], **_selected(event["payload_json"], (
        "region", "delay", "pool_size", "preferred_pool_size", "reason", "suggested_track"
    ))} for event in store.list_events(limit=None, since=since, event_type="SA_POOL_REPLENISHMENT_TICKET")]


def collect_daily_brief(store, brain, tracks_cfg, *, refresh_genius=False) -> dict:
    if store.get_runtime_status() == "PAUSED_CAPTCHA":
        raise CaptchaRequiredError()
    now = datetime.now(timezone.utc)
    day = now.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    ny_day = ny_now(now).date().isoformat()
    season = current_ny_season(now)
    themes = list_active_themes(brain, today=ny_day)
    raw = brain.get_consultant_summary()
    perf = raw.get("performance") or {}
    current = perf.get("current") or raw.get("current") or raw
    quarter = current.get("quarter") or perf.get("currentQuarter") or {}
    account = {
        "quarter": _selected(quarter, ("name", "startDate", "endDate")),
        "genius_level": current.get("geniusLevel"),
        "metrics": {k: number(current.get(k)) for k in STAT_KEYS},
        "osmosis_scopes": [_selected(row, ("region", "delay", "pointsAllocated", "alphas", "scalable"))
                           for row in _rows(raw, "osmosis")],
    }
    pyramids = pyramid_targets(brain, season, tracks_cfg.pyramid.pyramid_complete_count)
    osmosis = collect_osmosis_status(brain)
    osmosis_health = {k: osmosis[k] for k in ("valid_scopes", "broken_scopes")}
    osmosis_health["scopes"] = [{k: v for k, v in scope.items() if k != "top_allocations"}
                                for scope in osmosis["scopes"]]
    try:
        summary = collect_payment_summary(brain)
        payment = {k: summary[k] for k in ("yesterday", "current", "previous", "ytd", "currency")}
    except BrainHTTPError as exc:
        if exc.status_code not in {403, 404}:
            raise
        payment = {"status": "unavailable", "http_status": exc.status_code}
    cache = store.db_path.parent / "genius_cache"
    board = (fetch_genius_board(brain, season, cache_dir=cache, refresh=True) if refresh_genius
             else read_cached_genius_board(season, cache))
    genius = {"season": season, "status": "cache_missing", "disclaimer": DISCLAIMER}
    if board is not None:
        user = brain.get_self_id()
        store.set_runtime_kv("genius_self_key", identity_key(user))
        genius = analyze_genius_ranking(board, user, season=season)
    since = (now - _LOOKBACK).isoformat()
    runs = store.list_runs(limit=None, since=since)
    events = store.list_events(limit=None, since=since, event_type="LLM_USAGE")
    used = store.list_events(limit=None, since=since, event_type="SIMS_RESERVED")
    ready = store.list_candidates(status="READY", limit=None, since=since)
    finished = sorted((e for name in ("THEME_RUN_FINISHED", "PYRAMID_RUN_FINISHED", "SUPER_ALPHA_RUN_FINISHED")
                       for e in store.list_events(limit=None, since=since, event_type=name)),
                      key=lambda e: e["id"], reverse=True)
    return {"report_date_cst": day, "ny_date": ny_day, "themes": themes, "consultant": account,
            "pyramids": pyramids, "genius": genius, "payment_summary": payment, "osmosis_health": osmosis_health,
            "last_24h": {
                "runs": [_selected(r, ("run_id", "seed_id", "track", "status", "budget_used")) for r in runs],
                "simulations_used": sum(e["payload_json"]["count"] for e in used),
                "llm_calls": len(events),
                "llm_input_tokens": sum(e["payload_json"].get("input_tokens") or 0 for e in events),
                "llm_output_tokens": sum(e["payload_json"].get("output_tokens") or 0 for e in events),
                "ready_candidates": [_selected(c, ("alpha_id", "tier", "region", "track", "dataset_id",
                                                    "pyramid_key", "self_corr", "prod_corr", "mutual_corr"))
                                     for c in ready],
                "stalled_runs": [{"run_id": e["run_id"], "track": e["track"], **e["payload_json"]} for e in finished
                                 if e["payload_json"].get("status") in {"STUCK", "EXHAUSTED"}],
                "pending_theme_seeds": len(store.list_idea_seeds("PENDING", "theme", limit=None)),
                "pending_pyramid_seeds": len(store.list_idea_seeds("PENDING", "pyramid", limit=None)),
                "pending_super_alpha_seeds": len(store.list_idea_seeds("PENDING", "super_alpha", limit=None)),
                "replenishment_tickets": replenishment_tickets(store, since=since),
                "track_sim_counts": store.get_all_track_daily_sim_counts(ny_day),
                "latest_diversity_review": store.latest_diversity_review(),
            }}


def save_daily_report(store, reports_dir, report_date, markdown_body, summary, *,
                      notifier=None, send_feishu=False) -> dict:
    if date.fromisoformat(report_date).isoformat() != report_date:
        raise ValueError("Report date must be YYYY-MM-DD")
    if not isinstance(markdown_body, str) or not markdown_body.strip() or len(markdown_body) > 200_000:
        raise ValueError("Report body must contain 1–200000 characters")
    reports_dir = Path(reports_dir)
    path = reports_dir / f"{report_date}.md"
    with file_lock(reports_dir / ".reports.lock"):
        old = store.get_daily_report(report_date)
        unchanged = (old and old["summary_json"] == summary and path.is_file()
                     and path.read_text(encoding="utf-8") == markdown_body)
        sent = bool(unchanged and old["sent_feishu"])
        atomic_write_text(path, markdown_body)
        store.upsert_daily_report(report_date, str(path), summary, sent)
        if send_feishu and notifier and not sent:
            preview = summary.get("feishu_markdown") or markdown_body
            try:
                sent = notifier.send_card(f"Gemini 日报 · {report_date}", str(preview)[:2500], "blue")
            except FeishuError as exc:
                store.log_event("FEISHU_FAILED", {"kind": "daily_report", "error": str(exc)}, level="WARNING")
            if sent:
                store.upsert_daily_report(report_date, str(path), summary, True)
    return store.get_daily_report(report_date)
