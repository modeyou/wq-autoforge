"""Autoforge worker, command center, diagnostics and bounded service probes."""

import argparse
import json
import logging
import sys
from pathlib import Path
from zipfile import BadZipFile

from pydantic import ValidationError

from wq_autoforge.brain.client import BrainClient, BrainError, CaptchaRequiredError, supports_simulation_mode
from wq_autoforge.config import REFILL_BACKENDS, load_models_config, load_notify_config, load_plan, load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.engine.scheduler import SUPPORTED_WORKER_TRACKS
from wq_autoforge.gates.operators import OperatorCatalog
from wq_autoforge.gates.webdata_prior import inventory
from wq_autoforge.llm.router import LLMError, LLMRouter
from wq_autoforge.notify.feishu import FeishuError, FeishuNotifier

_DB = Path("data/autoforge.sqlite")


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def _init_db() -> None:
    plan = load_plan()
    store = AutoforgeStore(_DB)
    created = store.init_plan(plan.version, plan.model_dump(mode="json"))
    _print_json({"database": _DB.as_posix(), "initial_plan_added": created})


def _mentions_key(node, key: str) -> bool:
    if isinstance(node, dict):
        return key in node or any(_mentions_key(value, key) for value in node.values())
    if isinstance(node, list):
        return any(_mentions_key(value, key) for value in node)
    return False


def _smoke_brain() -> None:
    cfg = load_tracks_config()
    try:
        with BrainClient(data_dir=_DB.parent) as client:
            auth = client.authenticate()
            client.get_themes()
            client.get_consultant_summary()
            raw_ops = client.get_operators()
            catalog = OperatorCatalog.from_platform_json(raw_ops)
            options = client.get_platform_setting_options()
    except CaptchaRequiredError:
        store = AutoforgeStore(_DB)
        store.set_runtime_status("PAUSED_CAPTCHA")
        store.log_event("BRAIN_CAPTCHA", {"action": "human_verification_required"}, level="WARNING")
        raise
    source = inventory(cfg.webdata_zip_path)
    _print_json({
        "authentication": auth, "themes": "ok", "consultant_summary": "ok",
        "live_operators": len(raw_ops.get("results", raw_ops) if isinstance(raw_ops, dict) else raw_ops),
        "regular_operators": len(catalog.valid_names("REGULAR")),
        "options_has_simulation_mode": _mentions_key(options, "simulationMode"),
        "options_supports_quick": supports_simulation_mode(options, "QUICK"),
        "webdata_region_delay_count": len(source["regions"]),
        "webdata_profile_count": source["profile_count"],
    })


def _smoke_llm() -> None:
    config = load_models_config()
    store = AutoforgeStore(_DB)
    with LLMRouter(config, on_fallback=lambda event: store.log_event(
        "LLM_FALLBACK", event, level="WARNING",
    )) as router:
        required = {}
        for role in config.roles.values():
            for candidate in role.candidates:
                required.setdefault(candidate.provider, set()).add(candidate.model)
        for provider, names in required.items():
            missing = names - router.list_models(provider)
            if missing:
                raise LLMError(f"Configured models missing from {provider}: {', '.join(sorted(missing))}")
        smoke = {}
        for role in ("expand_variants", "describe_and_summarize"):
            result = router.call_json(
                role, "Return only the requested JSON object and nothing else.",
                'Return this exact JSON object: {"ok": true}.',
            )
            if result.data != {"ok": True} or result.data["ok"] is not True:
                raise LLMError(f"{role} returned unexpected JSON for smoke prompt")
            smoke[role] = {
                "model": result.model, "provider": result.provider, "json": result.data,
                "fallbacks": result.fallbacks_used, "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens, "latency_ms": result.latency_ms,
            }
    _print_json({"model_ids_verified": {provider: sorted(ids) for provider, ids in required.items()},
                 "roles": smoke})


def _smoke_feishu() -> None:
    config = load_notify_config()
    if not config.enabled:
        print("Feishu is disabled. Use config/notify.example.json to create config/notify.json, "
              "enable it, and set FEISHU_WEBHOOK_URL and optionally FEISHU_SECRET.")
        return
    notifier = FeishuNotifier(config.feishu_webhook_url.get_secret_value(),
                              config.feishu_secret.get_secret_value(), enabled=True)
    notifier.send_card("Autoforge", "Layer 0 Feishu smoke check.", "green")
    print("Feishu accepted the smoke card.")


def main(argv: list[str] | None = None) -> int:
    commands = {
        "init-db": _init_db, "smoke-brain": _smoke_brain,
        "smoke-llm": _smoke_llm, "smoke-feishu": _smoke_feishu,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in commands:
        sub.add_parser(command)
    rank = sub.add_parser("genius-rank")
    rank.add_argument("--season", default="")
    rank.add_argument("--what-if", default="")
    rank.add_argument("--refresh", action="store_true")
    sub.add_parser("overview")
    refill = sub.add_parser("refill-now")
    refill.add_argument("--backend", choices=REFILL_BACKENDS)
    refill.add_argument("--force", action="store_true")
    rescue = sub.add_parser("requeue-transient-stuck")
    rescue.add_argument("--hours", type=int, default=24)
    rescue.add_argument("--dry-run", action="store_true")
    seeds_cmd = sub.add_parser("list-seeds")
    seeds_cmd.add_argument("--status", default="")
    seeds_cmd.add_argument("--track", default="")
    seeds_cmd.add_argument("--limit", type=int, default=50)
    sub.add_parser("list-themes")
    ds_cmd = sub.add_parser("dataset-brief")
    ds_cmd.add_argument("--region", required=True)
    ds_cmd.add_argument("--universe", required=True)
    ds_cmd.add_argument("--delay", type=int, default=1)
    ds_cmd.add_argument("--dataset-id", required=True)
    ds_cmd.add_argument("--all-fields", action="store_true")
    add_cmd = sub.add_parser("add-seeds-file")
    add_cmd.add_argument("--file", required=True)
    rep_cmd = sub.add_parser("save-report")
    rep_cmd.add_argument("--date", required=True)
    rep_cmd.add_argument("--markdown-file", required=True)
    rep_cmd.add_argument("--summary-file", required=True)
    rep_cmd.add_argument("--send-feishu", action="store_true")
    card_cmd = sub.add_parser("send-card")
    card_cmd.add_argument("--title", required=True)
    card_cmd.add_argument("--markdown-file", required=True)
    card_cmd.add_argument("--color", choices=["green", "red", "blue", "orange"], default="blue")
    sub.add_parser("daily-brief").add_argument("--refresh-genius", action="store_true")
    sub.add_parser("account-ops")
    mem_cmd = sub.add_parser("research-memory")
    mem_cmd.add_argument("--limit-runs", type=int, default=50)
    les_cmd = sub.add_parser("record-lesson")
    les_cmd.add_argument("--id", required=True)
    les_cmd.add_argument("--region", required=True)
    les_cmd.add_argument("--delay", type=int, default=1)
    les_cmd.add_argument("--category", required=True)
    les_cmd.add_argument("--field-type", default="MATRIX")
    les_cmd.add_argument("--content", required=True)
    les_cmd.add_argument("--run-id", required=True)
    pol_cmd = sub.add_parser("polish-alpha")
    pol_cmd.add_argument("alpha_id")
    pol_cmd.add_argument("--track", choices=["theme", "pyramid"], default=None)
    pol_cmd.add_argument("--dataset-id", default="")
    once = sub.add_parser("run-once")
    once.add_argument("--seed-id")
    once.add_argument("--track", choices=SUPPORTED_WORKER_TRACKS)
    sub.add_parser("worker").add_argument("--poll-interval", type=float, default=15)
    web = sub.add_parser("web")
    web.add_argument("--host", choices=["127.0.0.1"], default="127.0.0.1")
    web.add_argument("--port", type=int, default=8899)
    sub.add_parser("mcp")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        if args.command in commands:
            commands[args.command]()
        else:
            _runtime_command(args)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, item["loc"])) or "(root)" for item in exc.errors())
        print(f"{args.command}: invalid configuration at {fields}", file=sys.stderr)
        return 1
    except (BrainError, LLMError, FeishuError, OSError, BadZipFile, ValueError) as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


def _runtime_command(args):
    if args.command == "web":
        from wq_autoforge.web.app import serve
        serve(host=args.host, port=args.port)
    elif args.command == "mcp":
        from wq_autoforge.mcp_bridge.server import main as run_mcp
        run_mcp()
    elif args.command in {"worker", "run-once"}:
        from wq_autoforge.engine.worker import AutoforgeWorker
        worker = AutoforgeWorker()
        if args.command == "worker":
            worker.run_forever(args.poll_interval)
        else:
            _print_json(worker.run_once(args.seed_id, track=args.track))
    else:
        from wq_autoforge.ops.control import ControlService, SeedInput
        service = ControlService()
        if args.command == "overview":
            _print_json(service.overview())
        elif args.command == "refill-now":
            _print_json(service.trigger_refill(backend=args.backend, force=args.force))
        elif args.command == "requeue-transient-stuck":
            _print_json(service.requeue_transient_stuck(hours=args.hours, dry_run=args.dry_run))
        elif args.command == "list-seeds":
            _print_json(service.store.list_idea_seeds(args.status or None, args.track or None, args.limit))
        elif args.command == "list-themes":
            _print_json(service.list_themes())
        elif args.command == "dataset-brief":
            _print_json(service.dataset_brief(args.region, args.universe, args.delay, args.dataset_id,
                                              theme_only=not args.all_fields))
        elif args.command == "add-seeds-file":
            raw = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
            items = raw if isinstance(raw, list) else [raw]
            created = [service.add_seed(SeedInput.model_validate(item), source="gemini") for item in items]
            _print_json({"added": len(created), "seed_ids": [c["seed_id"] for c in created]})
        elif args.command == "save-report":
            body = Path(args.markdown_file).read_text(encoding="utf-8-sig")
            summary = json.loads(Path(args.summary_file).read_text(encoding="utf-8-sig"))
            _print_json(service.save_report(args.date, body, summary, args.send_feishu))
        elif args.command == "send-card":
            body = Path(args.markdown_file).read_text(encoding="utf-8-sig")
            notifier = service.notifier_factory(service.root)
            sent = notifier.send_card(args.title, body[:2500], args.color)
            _print_json({"sent": sent, "title": args.title, "color": args.color})
        elif args.command == "daily-brief":
            _print_json(service.daily_brief(args.refresh_genius))
        elif args.command == "account-ops":
            _print_json(service.account_ops())
        elif args.command == "research-memory":
            _print_json(service.research_memory(args.limit_runs))
        elif args.command == "record-lesson":
            stage = service.store.record_lesson_with_promotion(
                args.id, region=args.region, delay=args.delay, category=args.category,
                field_type=args.field_type, content=args.content, evidence_runs=[args.run_id],
            )
            _print_json({"lesson_id": args.id, "stage": stage})
        elif args.command == "polish-alpha":
            _print_json(service.polish_alpha(args.alpha_id, track=args.track, dataset_id=args.dataset_id))
        else:
            _print_json(service.genius_rank(season=args.season, what_if=args.what_if,
                                           refresh=args.refresh, cache_only=False))


if __name__ == "__main__":
    raise SystemExit(main())
