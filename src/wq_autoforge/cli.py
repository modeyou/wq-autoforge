"""Layer 0 database initialization and bounded service probes."""

import argparse
import json
import logging
import sys
from pathlib import Path
from zipfile import BadZipFile

from pydantic import ValidationError

from wq_autoforge.brain.client import BrainClient, BrainError, CaptchaRequiredError, supports_simulation_mode
from wq_autoforge.config import load_models_config, load_notify_config, load_plan, load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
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
    parser.add_argument("command", choices=commands)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        commands[args.command]()
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, item["loc"])) or "(root)" for item in exc.errors())
        print(f"{args.command}: invalid configuration at {fields}", file=sys.stderr)
        return 1
    except (BrainError, LLMError, FeishuError, OSError, BadZipFile, ValueError) as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
