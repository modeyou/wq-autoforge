"""Transactional SQLite truth store shared by local processes."""

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal

SCHEMA_VERSION = 1
RuntimeStatus = Literal["RUNNING", "PAUSED", "PAUSED_CAPTCHA"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runtime_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idea_seeds (
    seed_id TEXT PRIMARY KEY,
    track TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,
    status TEXT NOT NULL DEFAULT 'PENDING',
    region TEXT NOT NULL,
    universe TEXT NOT NULL,
    delay INTEGER NOT NULL DEFAULT 1,
    dataset_id TEXT,
    pyramid_key TEXT,
    theme_id TEXT,
    hypothesis TEXT NOT NULL,
    prototype_expressions_json TEXT NOT NULL,
    stop_criteria_json TEXT NOT NULL,
    notes TEXT,
    created_by TEXT NOT NULL DEFAULT 'gemini',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    seed_id TEXT REFERENCES idea_seeds(seed_id),
    track TEXT NOT NULL,
    objective TEXT NOT NULL,
    status TEXT NOT NULL,
    budget_total INTEGER NOT NULL,
    budget_used INTEGER NOT NULL DEFAULT 0,
    region TEXT,
    universe TEXT,
    delay INTEGER,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    phase TEXT NOT NULL,
    sim_mode TEXT NOT NULL DEFAULT 'FULL',
    location TEXT,
    status TEXT NOT NULL,
    expression_count INTEGER NOT NULL,
    settings_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(batch_id, run_id)
);
CREATE TABLE IF NOT EXISTS simulations (
    sim_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    batch_id TEXT,
    alpha_id TEXT,
    fingerprint TEXT NOT NULL UNIQUE,
    expression TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    sim_type TEXT NOT NULL DEFAULT 'REGULAR',
    status TEXT NOT NULL,
    sharpe REAL,
    fitness REAL,
    turnover REAL,
    margin REAL,
    returns REAL,
    drawdown REAL,
    two_year_sharpe REAL,
    operator_count INTEGER,
    single_dataset INTEGER,
    failed_ra_count INTEGER,
    failed_ppa_count INTEGER,
    matches_themes INTEGER,
    risk_neut_json TEXT,
    raw_summary_json TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(batch_id, run_id) REFERENCES batches(batch_id, run_id)
);
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alpha_id TEXT NOT NULL,
    check_name TEXT NOT NULL,
    result TEXT NOT NULL,
    limit_val REAL,
    actual_val REAL,
    raw_json TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidates (
    alpha_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES runs(run_id),
    seed_id TEXT REFERENCES idea_seeds(seed_id),
    track TEXT NOT NULL,
    tier TEXT NOT NULL,
    region TEXT NOT NULL,
    universe TEXT NOT NULL,
    delay INTEGER NOT NULL,
    dataset_id TEXT,
    pyramid_key TEXT,
    theme_id TEXT,
    expression TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    robustness_verdict TEXT NOT NULL,
    robustness_json TEXT NOT NULL,
    self_corr REAL,
    prod_corr REAL,
    mutual_corr REAL,
    props_tagged INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'READY',
    description TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lessons (
    lesson_id TEXT PRIMARY KEY,
    region TEXT NOT NULL,
    delay INTEGER NOT NULL,
    category TEXT NOT NULL,
    field_type TEXT NOT NULL,
    content TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'hypothesis',
    evidence_runs_json TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_reports (
    report_date TEXT PRIMARY KEY,
    report_path TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    sent_feishu INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'INFO',
    track TEXT,
    run_id TEXT REFERENCES runs(run_id),
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def _ny_date_key(ny_date: str) -> str:
    if date.fromisoformat(ny_date).isoformat() != ny_date:
        raise ValueError("NY date must use YYYY-MM-DD")
    return f"daily_sim_count:{ny_date}"


class AutoforgeStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("SQLite WAL mode is required")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            version = db.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
            if version is None:
                for statement in _SCHEMA.strip().split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute(
                    "INSERT INTO schema_meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
                )
            elif version[0] != str(SCHEMA_VERSION):
                raise RuntimeError(f"Unsupported SQLite schema version: {version[0]}")

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.db_path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    @staticmethod
    def _insert(db, table, values: Mapping, conflict: str | None = None):
        # Table and conflict names come from the store API, never the caller.
        columns = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
        if set(values) - columns:
            raise ValueError(f"Unknown {table} columns: {sorted(set(values) - columns)}")
        keys = list(values)
        params = [
            _json(values[key]) if key.endswith("_json") and values[key] is not None else values[key]
            for key in keys
        ]
        sql = f"INSERT INTO {table} ({', '.join(keys)}) VALUES ({', '.join('?' for _ in keys)})"
        if conflict:
            updates = [f"{key}=excluded.{key}" for key in keys if key not in (conflict, "created_at")]
            sql += f" ON CONFLICT({conflict}) DO UPDATE SET {', '.join(updates)}"
        return db.execute(sql, params).lastrowid

    def _record(self, table, fields, *, upsert=None, updated=False):
        stamp = _now()
        values = {**fields, "created_at": stamp}
        if updated:
            values["updated_at"] = stamp
        with self._connection() as db:
            return self._insert(db, table, values, upsert)

    def record_plan(self, version: str, payload: Mapping, source: str = "gemini") -> int:
        return self._record("plans", dict(version=version, payload_json=payload, source=source))

    def init_plan(self, version: str, payload: Mapping, source: str = "config") -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM plans LIMIT 1").fetchone():
                return False
            self._insert(db, "plans", dict(
                version=version, payload_json=payload, source=source, created_at=_now(),
            ))
            return True

    def get_latest_plan(self) -> dict | None:
        with self._connection() as db:
            row = db.execute("SELECT * FROM plans ORDER BY id DESC LIMIT 1").fetchone()
            return self._decoded_row(row)

    def upsert_idea_seed(self, **fields) -> None:
        self._record("idea_seeds", fields, upsert="seed_id", updated=True)

    def upsert_run(self, **fields) -> None:
        self._record("runs", fields, upsert="run_id", updated=True)

    def upsert_batch(self, **fields) -> None:
        self._record("batches", fields, upsert="batch_id", updated=True)

    def has_fingerprint(self, fingerprint: str) -> bool:
        return self.get_simulation(fingerprint) is not None

    def record_simulation(self, **fields) -> int:
        return self._record("simulations", fields)

    def record_check(self, **fields) -> int:
        return self._record("checks", fields)

    def upsert_candidate(self, **fields) -> None:
        self._record("candidates", fields, upsert="alpha_id", updated=True)

    def upsert_daily_report(self, **fields) -> None:
        self._record("daily_reports", fields, upsert="report_date")

    @staticmethod
    def _decoded_row(row) -> dict | None:
        if row is None:
            return None
        return {key: json.loads(val) if key.endswith("_json") and val is not None else val
                for key, val in dict(row).items()}

    def _get(self, table, key, value) -> dict | None:
        with self._connection() as db:
            return self._decoded_row(db.execute(
                f"SELECT * FROM {table} WHERE {key} = ?", (value,)
            ).fetchone())

    def get_idea_seed(self, seed_id: str) -> dict | None:
        return self._get("idea_seeds", "seed_id", seed_id)

    def get_run(self, run_id: str) -> dict | None:
        return self._get("runs", "run_id", run_id)

    def get_batch(self, batch_id: str) -> dict | None:
        return self._get("batches", "batch_id", batch_id)

    def get_candidate(self, alpha_id: str) -> dict | None:
        return self._get("candidates", "alpha_id", alpha_id)

    def get_simulation(self, fingerprint: str) -> dict | None:
        return self._get("simulations", "fingerprint", fingerprint)

    def get_daily_report(self, report_date: str) -> dict | None:
        return self._get("daily_reports", "report_date", report_date)

    def record_lesson_with_promotion(
        self, lesson_id: str, *, region: str, delay: int, category: str,
        field_type: str, content: str, evidence_runs: Iterable[str],
    ) -> str:
        runs = set(evidence_runs)
        if not runs or any(not isinstance(run, str) or not run.strip() for run in runs):
            raise ValueError("Lessons require at least one independent run ID")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM lessons WHERE lesson_id = ?", (lesson_id,)).fetchone()
            if old:
                context = (region, delay, category, field_type, content)
                if tuple(old[key] for key in ("region", "delay", "category", "field_type", "content")) != context:
                    raise ValueError("Lesson evidence must describe the same observation")
                runs.update(json.loads(old["evidence_runs_json"]))
            stage = "stable" if len(runs) >= 3 else "provisional" if len(runs) == 2 else "hypothesis"
            now = _now()
            self._insert(db, "lessons", dict(
                lesson_id=lesson_id, region=region, delay=delay, category=category,
                field_type=field_type, content=content, stage=stage, evidence_runs_json=sorted(runs),
                observed_at=old["observed_at"] if old else now, updated_at=now,
            ), "lesson_id")
            return stage

    def get_lesson(self, lesson_id: str) -> dict | None:
        return self._get("lessons", "lesson_id", lesson_id)

    @staticmethod
    def _set_state(db, key, value):
        db.execute(
            "INSERT INTO runtime_state VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "value_json=excluded.value_json, updated_at=excluded.updated_at",
            (key, _json(value), _now()),
        )

    def get_runtime_state(self, key: str, default=None):
        row = self._get("runtime_state", "key", key)
        return row["value_json"] if row else default

    def set_runtime_state(self, key: str, value) -> None:
        with self._connection() as db:
            self._set_state(db, key, value)

    def get_runtime_status(self) -> RuntimeStatus:
        return self.get_runtime_state("status", "RUNNING")

    def set_runtime_status(self, status: RuntimeStatus) -> None:
        if status not in {"RUNNING", "PAUSED", "PAUSED_CAPTCHA"}:
            raise ValueError(f"Invalid runtime status: {status!r}")
        self.set_runtime_state("status", status)

    def get_daily_sim_count(self, ny_date: str) -> int:
        return self.get_runtime_state(_ny_date_key(ny_date), 0)

    def increment_daily_sim_count(self, ny_date: str, n: int) -> int:
        if type(n) is not int or n < 0:
            raise ValueError("Simulation increment must be a nonnegative integer")
        key = _ny_date_key(ny_date)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT value_json FROM runtime_state WHERE key = ?", (key,)).fetchone()
            total = n + (json.loads(old[0]) if old else 0)
            self._set_state(db, key, total)
            return total

    def log_event(
        self, event_type: str, payload: Mapping, *, level: str = "INFO",
        track: str | None = None, run_id: str | None = None,
    ) -> int:
        return self._record("events", dict(
            event_type=event_type, level=level, track=track, run_id=run_id, payload_json=payload,
        ))
