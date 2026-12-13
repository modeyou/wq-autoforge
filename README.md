# wq-autoforge

Layer 2 runs 3X Theme and regular Pyramid research. The local dashboard, Genius rank diagnostics, and Commander MCP server expose research evidence. The worker can run simulations and tag qualified candidates. Alpha submission is always a human action in BRAIN.

Run these from the repository root with the dedicated Windows virtual environment:

```powershell
.\.venv\Scripts\python.exe -X utf8 -m pytest -v
.\.venv\Scripts\python.exe -X utf8 -m wq_autoforge.cli init-db
.\.venv\Scripts\python.exe -X utf8 -m wq_autoforge.cli daily-brief
.\Start-Autoforge.cmd --web-only
```

BRAIN credentials come from the complete `BRAIN_EMAIL` / `BRAIN_PASSWORD` pair or the Windows Credential Locker service `wqb-mcp` (accounts `email` and `password`). On a verification challenge the BRAIN probe stops and records `PAUSED_CAPTCHA`. A failed probe exits nonzero. The BRAIN probe does not run simulations or change remote alpha properties.

TianxiCode is called directly at `https://tianxicode.lenovomm.com/v1`. Set the project-only credential in `WQ_TIANXICODE_API_KEY`; keep it separate from Codex's `TIANXICODE_API_KEY` so TianxiCode can report usage by client. Configure role chains in `config/models.json`. To enable Feishu, copy `config/notify.example.json` to the ignored `config/notify.json`, enable it and provide the URL and optional signing secret through `FEISHU_WEBHOOK_URL` / `FEISHU_SECRET`.

Open [the command center](http://127.0.0.1:8899) to inspect the plan and add Theme or Pyramid seeds. Run `Start-Autoforge.cmd` for both processes or use `--worker-only` to start just the worker. For one controlled cycle use `python -m wq_autoforge.cli run-once --track pyramid` or select a specific pending seed with `--seed-id ID`. The Pyramid targets button reads live gaps on demand. After Stop, set the status to RUNNING and start the worker again. After a CAPTCHA, first resolve the challenge in BRAIN, then confirm in the command center.

The worker has eight concurrent MultiSim slots. The default New York daily limit is 6,000 simulations with a configurable reserve of zero. Theme, Pyramid and SuperAlpha use their base allocations in priority order before sharing unused automatic budget. When BRAIN explicitly rejects a simulation because the daily quota is exhausted, the worker releases that reservation, returns the seed to PENDING and suspends new submissions until the next New York day. Ordinary concurrency throttling still uses backoff.

The worker charges before dispatch and checks interrupted jobs before accepting new work. A simulation request with no confirmed location retains its charge and remains recorded for review. If QUICK is unavailable, the worker uses default FULL and records that choice. Paths in `config/tracks.json` are relative to the repository root.

Configure the Commander as a STDIO server with the repository as its working directory: `.venv\Scripts\python.exe -X utf8 -m wq_autoforge.cli mcp`. Use the [daily Commander guide](skills/daily-commander/SKILL.md) for the 21:00 China time workflow. The default daily brief and dashboard What-If use the local Genius cache when available. Populate it with the dashboard refresh or `genius-rank --refresh`. The first full board fetch may take several minutes.

Runtime data, the DPAPI session cache, reports and notification config are excluded from Git. Automated tests exercise remote execution through mocked clients and transports. Do not use the worker itself as a smoke check.
