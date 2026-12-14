"""Structured cross-run research memory for Gemini Commander and worker feedback."""

from collections import Counter, defaultdict

from ..gates.checks import max_reachable_fitness, signal_anomalies


def _normal_simulations(store, sims):
    concentration = store.concentration_warnings(
        sim["alpha_id"] for sim in sims if sim.get("alpha_id")
    )
    for sim in sims:
        summary = sim.get("raw_summary_json") or {}
        if summary.get("signal_anomalies"):
            continue
        metrics = {**summary, "turnover": sim.get("turnover"), "sharpe": sim.get("sharpe")}
        if state := concentration.get(sim.get("alpha_id")):
            metrics["checks"] = [{"name": "CONCENTRATED_WEIGHT", "result": state}]
        if not signal_anomalies(metrics, sim.get("two_year_sharpe"), quick=sim["fingerprint"].startswith("QUICK:")):
            yield sim


def _iteration_score(sim, track, ceiling):
    two_y, gaps = sim.get("two_year_sharpe"), sim.get("failed_ra_count")
    if (sim["fingerprint"].startswith("QUICK:") or sim["status"] != "COMPLETE"
            or not sim.get("alpha_id") or sim["sharpe"] < 0.55
            or two_y is None or two_y <= 0 or gaps is None or gaps > 2
            or ceiling is None or ceiling < (1.5 if track == "theme" else 1.0)):
        return None
    return round(two_y + ceiling + sim["sharpe"] - gaps, 6)


def research_lessons(rows):
    """Keep operational notes in storage, out of research prompts."""
    return [row for row in rows
            if row.get("category", "").lower() not in {"allocation", "scheduling", "operations", "budget"}
            and (row.get("stage") in {"verified", "provisional"} or row.get("evidence_runs_json"))]


def _paired_settings(sims):
    """Compare only FULL runs of one expression with one changed setting."""
    controls = {}
    for sim in reversed(sims):
        if not sim.get("alpha_id") or sim.get("sharpe") is None or sim["fingerprint"].startswith("QUICK:"):
            continue
        settings = sim["settings_json"]
        for axis in ("decay", "neutralization"):
            if axis not in settings:
                continue
            key = (sim["expression"], axis, tuple(sorted((k, str(v)) for k, v in settings.items() if k != axis)))
            control = controls.setdefault(key, sim)
            before = control["settings_json"][axis]
            if before != settings[axis]:
                yield {"axis": axis, "from": before, "to": settings[axis],
                       "control": control["alpha_id"], "variant": sim["alpha_id"],
                       "delta": {k: round(sim[k] - control[k], 7)
                                 for k in ("sharpe", "fitness", "two_year_sharpe", "margin", "turnover")
                                 if sim.get(k) is not None and control.get(k) is not None}}


def build_research_memory(store, *, limit_runs: int = 50) -> dict:
    """Summarize recent runs, top signals, rejection bottlenecks and dead datasets."""
    runs = store.list_runs(limit=limit_runs)
    events = store.list_events(limit=500)
    candidates = store.list_candidates(limit=200)
    lessons = research_lessons(store.list_lessons(limit=30))

    evts_by_run: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        if event.get("run_id"):
            evts_by_run[event["run_id"]].append(event)

    ready_by_scope: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    review = []
    for cand in candidates:
        if cand["robustness_verdict"] == "REJECT" or cand["research_status"] == "REJECTED":
            continue
        if cand["status"] in {"READY", "SUBMITTED", "REVIEW_B"}:
            key = (cand["track"], cand["region"], cand.get("dataset_id") or "POOL")
            if cand["tier"] == "B" or cand["status"] == "REVIEW_B":
                evidence = cand.get("robustness_json") or {}
                review.append({"alpha_id": cand["alpha_id"], "track": key[0], "region": key[1],
                               "dataset_id": key[2], "status": cand["status"],
                               "polish_of": evidence.get("polish_of"), "robustness": cand.get("robustness_verdict")})
                continue
            ready_by_scope[key].append({
                "alpha_id": cand["alpha_id"],
                "tier": cand["tier"],
                "status": cand["status"],
                "prod_corr": cand.get("prod_corr"),
                "self_corr": cand.get("self_corr"),
            })

    groups: dict[tuple[str, str, str], dict] = {}
    for run in runs:
        seed = store.get_idea_seed(run["seed_id"]) if run.get("seed_id") else None
        region = (seed or {}).get("region") or run.get("region") or "?"
        dataset = (seed or {}).get("dataset_id") or "POOL"
        pyramid_key = (seed or {}).get("pyramid_key") or ""
        key = (run["track"], region, dataset)
        bucket = groups.setdefault(key, {
            "track": run["track"],
            "region": region,
            "dataset_id": dataset,
            "pyramid_key": pyramid_key,
            "runs": 0,
            "sims_used": 0,
            "ok_sims": 0,
            "error_sims": 0,
            "best_abs_sharpe": None,
            "best_sim": None,
            "iteration_score": None,
            "rejection_gates": Counter(),
            "diagnoses": [],
            "comparisons": [],
            "statuses": Counter(),
        })
        bucket["runs"] += 1
        bucket["sims_used"] += run.get("budget_used") or 0
        bucket["statuses"][run["status"]] += 1
        if pyramid_key and not bucket["pyramid_key"]:
            bucket["pyramid_key"] = pyramid_key

        sims = list(_normal_simulations(store, store.list_simulations(run_id=run["run_id"], limit=100)))
        if len(bucket["comparisons"]) < 3:
            bucket["comparisons"].extend(list(_paired_settings(sims))[:3 - len(bucket["comparisons"])])
        for sim in sims:
            if sim.get("sharpe") is not None:
                bucket["ok_sims"] += 1
                ceiling = max_reachable_fitness(sim["sharpe"], sim.get("returns"))
                score = _iteration_score(sim, run["track"], ceiling)
                best = bucket["iteration_score"]
                if ((score is not None and (best is None or score > best))
                        or (best is None and abs(sim["sharpe"]) > (bucket["best_abs_sharpe"] or -1))):
                    bucket["iteration_score"] = score
                    bucket["best_abs_sharpe"] = round(abs(sim["sharpe"]), 4)
                    bucket["best_sim"] = {
                        "max_reachable_fitness": ceiling,
                        "alpha_id": sim.get("alpha_id"),
                        "sharpe": sim.get("sharpe"),
                        "fitness": sim.get("fitness"),
                        "turnover": sim.get("turnover"),
                        "two_year_sharpe": sim.get("two_year_sharpe"),
                        "margin": sim.get("margin"),
                        "operator_count": sim.get("operator_count"),
                        "failed_ra_count": sim.get("failed_ra_count"),
                        "expression": (sim.get("expression") or "")[:220],
                    }
            elif sim.get("status") in {"ERROR", "FAIL", "FAILED"}:
                bucket["error_sims"] += 1

        for event in evts_by_run.get(run["run_id"], ()):
            etype = event["event_type"]
            payload = event["payload_json"] or {}
            if etype in {"CANDIDATE_REJECTED", "B_TIER_SKIPPED"} and payload.get("gate"):
                bucket["rejection_gates"][payload["gate"]] += 1
            elif etype in {"QUICK_DIAGNOSIS", "REPAIR_DIAGNOSIS"} and payload.get("diagnosis"):
                if len(bucket["diagnoses"]) < 3:
                    bucket["diagnoses"].append(str(payload["diagnosis"])[:220])

    promising, dead, winners, second_angle = [], [], [], []
    for key, row in groups.items():
        item = {
            "track": row["track"],
            "region": row["region"],
            "dataset_id": row["dataset_id"],
            "pyramid_key": row["pyramid_key"] or None,
            "runs": row["runs"],
            "sims_used": row["sims_used"],
            "ok_sims": row["ok_sims"],
            "error_sims": row["error_sims"],
            "best_abs_sharpe": row["best_abs_sharpe"],
            "best_sim": row["best_sim"],
            "top_rejection_gates": dict(row["rejection_gates"].most_common(4)),
            "diagnoses": row["diagnoses"],
            "comparisons": row["comparisons"],
            "statuses": dict(row["statuses"]),
        }
        if ready_by_scope.get(key):
            item["candidates"] = ready_by_scope[key]
            winners.append(item)
        elif row["iteration_score"] is not None:
            item["iteration_score"] = row["iteration_score"]
            promising.append(item)
        elif (row["runs"] >= 2 and row["ok_sims"] >= 8
              and (row["best_abs_sharpe"] is None or row["best_abs_sharpe"] < 0.50)) or (
                  row["runs"] >= 2 and row["ok_sims"] == 0 and row["error_sims"] >= 10):
            dead.append(item)
        elif row["runs"] <= 1:
            second_angle.append(item)

    promising.sort(key=lambda r: -r["iteration_score"])
    dead.sort(key=lambda r: (r["best_abs_sharpe"] is None, r["best_abs_sharpe"] or 0))
    return {
        "total_runs_analyzed": len(runs),
        "ready_winners": winners,
        "manual_review_b": review,
        "promising_to_iterate": promising[:15],
        "needs_second_angle": [
            {k: r[k] for k in ("track", "region", "dataset_id", "runs", "best_abs_sharpe", "ok_sims", "error_sims")}
            for r in second_angle[:20]
        ],
        "dead_datasets_cooldown": [
            {k: r[k] for k in ("track", "region", "dataset_id", "runs", "best_abs_sharpe", "ok_sims", "error_sims")}
            for r in dead[:20]
        ],
        "lessons": [
            {k: l[k] for k in ("lesson_id", "region", "delay", "category", "stage", "content")}
            for l in lessons
        ],
    }
