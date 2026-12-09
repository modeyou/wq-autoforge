# wq-autoforge

Layer 0 provides a SQLite truth store, a BRAIN REST client, deterministic candidate gates, stateless LLM routing and optional Feishu cards. It does not run a mining loop or submit alphas.

Run these from the repository root with the dedicated Windows virtual environment:

```powershell
.\.venv\Scripts\python.exe -X utf8 -m pytest -v
.\.venv\Scripts\python.exe -X utf8 -m wq_autoforge.cli init-db
.\.venv\Scripts\python.exe -X utf8 -m wq_autoforge.cli smoke-brain
.\.venv\Scripts\python.exe -X utf8 -m wq_autoforge.cli smoke-llm
```

BRAIN credentials come from the complete `BRAIN_EMAIL` / `BRAIN_PASSWORD` pair or the Windows Credential Locker service `wqb-mcp` (accounts `email` and `password`). On a verification challenge the BRAIN probe stops and records `PAUSED_CAPTCHA`. A failed probe exits nonzero. The BRAIN probe does not run simulations or change remote alpha properties.

TianxiCode serves `http://127.0.0.1:8787/v1`; configure role chains in `config/models.json`. To enable Feishu, copy `config/notify.example.json` to the ignored `config/notify.json`, enable it and provide the URL and optional signing secret through `FEISHU_WEBHOOK_URL` / `FEISHU_SECRET`.

Paths in `config/tracks.json` are relative to the repository root. Config loaders read the current file on each call. Runtime data, local session cache, and notifications config are excluded from Git. See [AGENTS.md](AGENTS.md) for commander responsibilities.
