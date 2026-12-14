"""Transactional SQLite truth store shared by local processes."""

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, get_args

from ..config import Track
from ..gates.checks import parse_alpha_checks, pure_ppa_evidence

SCHEMA_VERSION = 3
_TRACKS = get_args(Track)
RuntimeStatus = Literal["RUNNING", "PAUSED", "PAUSED_CAPTCHA", "STOPPED"]
SEED_STATUSES = {"PENDING", "RUNNING", "DONE", "STUCK", "EXHAUSTED", "CANCELLED"}
CANDIDATE_STATUSES = {"READY", "REVIEW_B", "PURE_PPA", "SUBMITTED", "DISCARDED", "REJECTED"}
_WORKER_ACTIVITY_KEY = "worker_activity"
_WORKER_ACTIVITIES_KEY = "worker_activities"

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


def _upgrade_candidates(db, previous):
    if previous:
        # Preserve the source table for rollback. No other table references candidates.
        old = "candidates_before_v3"
        db.execute(f"ALTER TABLE candidates RENAME TO {old}")
        db.execute(next(s for s in _SCHEMA.split(";") if "CREATE TABLE IF NOT EXISTS candidates" in s))
    for column in (
        "alpha_type TEXT NOT NULL DEFAULT 'REGULAR' CHECK(alpha_type IN ('REGULAR','SUPER','REGION_AGNOSTIC'))",
        "atom_status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK(atom_status IN ('PASS','FAIL','PENDING','UNKNOWN'))",
        "regular_status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK(regular_status IN ('PASS','FAIL','PENDING','UNKNOWN'))",
        "powerpool_status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK(powerpool_status IN ('PASS','FAIL','PENDING','UNKNOWN'))",
        "theme_multiplier REAL",
        "research_status TEXT NOT NULL DEFAULT 'UNKNOWN'",
    ):
        db.execute(f"ALTER TABLE candidates ADD COLUMN {column}")
    if previous:
        previous_columns = {c["name"] for c in db.execute("PRAGMA table_info(candidates_before_v3)")}
        columns = ", ".join(r["name"] for r in db.execute("PRAGMA table_info(candidates)")
                            if r["name"] in previous_columns)
        db.execute(f"INSERT INTO candidates ({columns}) SELECT {columns} FROM {old}")
    for row in db.execute("SELECT * FROM candidates").fetchall():
        aid = row["alpha_id"]
        sim = db.execute("SELECT single_dataset,operator_count,sharpe FROM simulations WHERE alpha_id=? ORDER BY sim_id DESC LIMIT 1",
                         (aid,)).fetchone()
        checks = []
        for c in db.execute("SELECT * FROM checks WHERE alpha_id=? ORDER BY id", (aid,)):
            checks.append(json.loads(c["raw_json"]) if c["raw_json"] and c["check_name"] == "MATCHES_THEMES"
                          else dict(name=c["check_name"], result=c["result"], value=c["actual_val"]))
        metrics = json.loads(row["metrics_json"])
        alpha = {"is": {"checks": checks, "sharpe": metrics.get("sharpe", sim[2] if sim else None)},
                 "regular": {"operatorCount": sim[1] if sim else metrics.get("operator_count")},
                 "classifications": ["SINGLE_DATASET"] if sim and sim[0] else [],
                 "type": "SUPER" if row["track"] == "super_alpha" else row["alpha_type"]}
        parsed = parse_alpha_checks(alpha)
        evidence = parsed.qualification(alpha, row["theme_id"])
        status = row["status"]
        if evidence["theme_multiplier"] is None:
            evidence["theme_multiplier"] = row["theme_multiplier"]
        research = row["research_status"]
        if status in {"READY", "REVIEW_B", "PURE_PPA"}:
            if row["robustness_verdict"] == "REJECT" or research == "REJECTED":
                status = "REJECTED"
            elif parsed.pure_ppa:
                status = "PURE_PPA"
            elif row["tier"] == "B" or status != "READY":
                status = "REVIEW_B"
            elif (not parsed.ra_available or parsed.ra_pending or parsed.failed_ra_count
                  or not _eligible_tier(dict(row), evidence)):
                status = "REJECTED"
            research = status
        db.execute("""UPDATE candidates SET alpha_type=:alpha_type, atom_status=:atom_status,
                      regular_status=:regular_status, powerpool_status=:powerpool_status,
                      theme_multiplier=:theme_multiplier, research_status=:research, status=:status
                      WHERE alpha_id=:aid""", dict(evidence, aid=aid, research=research, status=status))


def _eligible_tier(row, evidence):
    if row["track"] == "super_alpha":
        return row["tier"] in {"35", "36"} and evidence.get("alpha_type") == "SUPER"
    report = row["robustness_json"]
    if isinstance(report, str):
        report = json.loads(report)
    if evidence.get("regular_status") == "FAIL" and evidence.get("atom_status") != "PASS":
        return False
    return row["tier"] in {"S+", "S", "A"} and (
        "PASS" in (evidence.get("atom_status"), evidence.get("regular_status"))
        or report.get("submission_check") in {"PASS", "PENDING"}
        and row.get("prod_corr") is not None and row.get("self_corr") is not None)


class DuplicateSimulation(Exception):
    """Another run claimed this fingerprint while the caller waited for a slot."""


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
            db.execute("CREATE INDEX IF NOT EXISTS checks_by_alpha ON checks(alpha_id)")
            if version is None or version[0] in {"1", "2"}:
                _upgrade_candidates(db, version[0] if version else None)
                db.execute("INSERT OR REPLACE INTO schema_meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif version[0] != str(SCHEMA_VERSION):
                raise RuntimeError(f"Unsupported SQLite schema version: {version[0]}")
            db.execute("CREATE INDEX IF NOT EXISTS seed_queue ON idea_seeds(status, track, priority DESC, created_at)")

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.db_path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=30000")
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
        row = self.get_simulation(fingerprint)
        return row is not None and row["status"] != "CANCELLED"

    def record_simulation(self, **fields) -> int:
        return self._record("simulations", fields)

    def record_check(self, **fields) -> int:
        return self._record("checks", fields)

    def upsert_candidate(self, **fields) -> None:
        fields.setdefault("alpha_type", "SUPER" if fields["track"] == "super_alpha" else "REGULAR")
        status = fields.get("status", "READY")
        if status not in CANDIDATE_STATUSES:
            raise ValueError(f"Invalid candidate status: {status}")
        if status in {"READY", "REVIEW_B", "PURE_PPA"}:
            if fields["robustness_verdict"] == "REJECT" or self.research_blocked(fields["alpha_id"]):
                raise ValueError("Robustness REJECT cannot enter the candidate pool")
            report = fields["robustness_json"]
            pure = pure_ppa_evidence(fields.get("regular_status"), fields.get("atom_status"),
                                     fields.get("powerpool_status"), local_ppa=report.get("local_ppa") is True,
                                     ra_failed=report.get("ra_failed") is True)
            if pure:
                status = "PURE_PPA"
            elif status == "PURE_PPA":
                raise ValueError("Missing PURE_PPA evidence")
            elif fields["tier"] == "B":
                status = "REVIEW_B"
            elif status == "READY" and not _eligible_tier(fields, fields):
                raise ValueError("Missing READY qualification")
        fields.update(status=status, research_status=status)
        self._record("candidates", fields, upsert="alpha_id", updated=True)

    def mark_candidate_tagged(self, alpha_id: str) -> None:
        with self._connection() as db:
            db.execute("UPDATE candidates SET props_tagged=1, updated_at=? WHERE alpha_id=?", (_now(), alpha_id))

    def upsert_daily_report(self, report_date: str, report_path: str, summary: Mapping,
                            sent_feishu: bool = False) -> None:
        self._record("daily_reports", dict(report_date=report_date, report_path=report_path,
                    summary_json=summary, sent_feishu=int(sent_feishu)), upsert="report_date")

    def _list(self, table, order, limit, *, since=None, **filters) -> list[dict]:
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("limit must be a positive integer")
        where = [f"{key} = ?" for key, value in filters.items() if value is not None]
        args = [value for value in filters.values() if value is not None]
        if since is not None:
            where.append("created_at >= ?")
            args.append(since)
        sql = f"SELECT * FROM {table}" + (" WHERE " + " AND ".join(where) if where else "")
        with self._connection() as db:
            return [self._decoded_row(row) for row in db.execute(
                f"{sql} ORDER BY {order} LIMIT ?", (*args, -1 if limit is None else limit))]

    def list_idea_seeds(self, status=None, track=None, limit=100) -> list[dict]:
        return self._list("idea_seeds", "priority DESC, created_at, seed_id", limit, status=status, track=track)

    def claim_next_pending_seed(self, tracks=("theme",), *, seed_id=None) -> dict | None:
        tracks = tuple(tracks)
        if not tracks:
            return None
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._status(db) != "RUNNING":
                return None
            placeholders = ", ".join("?" for _ in tracks)
            suffix = " AND seed_id=?" if seed_id is not None else ""
            row = db.execute(f"SELECT * FROM idea_seeds WHERE status='PENDING' AND track IN ({placeholders})"
                             f"{suffix} ORDER BY priority DESC, created_at, seed_id LIMIT 1",
                             (*tracks, *((seed_id,) if seed_id is not None else ()))).fetchone()
            if row is None:
                return None
            seed = self._decoded_row(row)
            seed.update(status="RUNNING", updated_at=_now())
            db.execute("UPDATE idea_seeds SET status=?, updated_at=? WHERE seed_id=?",
                       (seed["status"], seed["updated_at"], seed["seed_id"]))
            return seed

    def _update_status(self, table, key, value, status, allowed, *, notes=None, expected=None) -> bool:
        if status not in allowed:
            raise ValueError(f"Invalid status: {status!r}")
        with self._connection() as db:
            sql = f"UPDATE {table} SET status=?, updated_at=?"
            args = [status, _now()]
            if notes is not None:
                sql += ", notes=?"
                args.append(notes)
            sql += f" WHERE {key}=?"
            args.append(value)
            if expected is not None:
                sql += " AND status=?"
                args.append(expected)
            changed = db.execute(sql, args).rowcount == 1
            if not changed and not db.execute(f"SELECT 1 FROM {table} WHERE {key}=?", (value,)).fetchone():
                raise KeyError(value)
            return changed

    def update_seed_status(self, seed_id: str, status: str, notes: str | None = None, *, expected=None) -> bool:
        changed = self._update_status(
            "idea_seeds", "seed_id", seed_id, status, SEED_STATUSES, notes=notes, expected=expected,
        )
        if changed and status in {"DONE", "EXHAUSTED", "CANCELLED"}:
            self.clear_seed_transient_retry(seed_id)
        return changed

    def requeue_seed_transient(
        self, seed_id: str, *, expected: str = "RUNNING", retry_limit: int | None = 6,
        lower_priority: bool = True,
    ) -> tuple[bool, int]:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            seed = db.execute(
                "SELECT status, priority FROM idea_seeds WHERE seed_id=?", (seed_id,),
            ).fetchone()
            if seed is None:
                raise KeyError(seed_id)
            if seed["status"] != expected:
                return False, 0
            retry_count = 0
            state_row = db.execute(
                "SELECT value_json FROM runtime_state WHERE key='seed_transient_retries'",
            ).fetchone()
            counts = json.loads(state_row[0]) if state_row else {}
            if not isinstance(counts, dict):
                counts = {}
            raw_count = counts.get(seed_id, 0)
            retry_count = raw_count if type(raw_count) is int and raw_count >= 0 else 0
            if retry_limit is not None:
                if retry_count >= retry_limit:
                    return False, retry_count
                retry_count += 1
                counts[seed_id] = retry_count
                self._set_state(db, "seed_transient_retries", counts)
            priority_sql = "priority=CASE WHEN priority > 1 THEN priority - 1 ELSE 1 END," if lower_priority else ""
            changed = db.execute(
                f"UPDATE idea_seeds SET status='PENDING', {priority_sql} updated_at=? WHERE seed_id=? AND status=?",
                (_now(), seed_id, expected),
            ).rowcount == 1
            return changed, retry_count

    def clear_seed_transient_retry(self, seed_id: str) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            state_row = db.execute(
                "SELECT value_json FROM runtime_state WHERE key='seed_transient_retries'",
            ).fetchone()
            counts = json.loads(state_row[0]) if state_row else {}
            if not isinstance(counts, dict) or seed_id not in counts:
                return
            counts.pop(seed_id, None)
            self._set_state(db, "seed_transient_retries", counts)

    def research_blocked(self, alpha_id):
        with self._connection() as db:
            return bool(db.execute("""
                SELECT 1 FROM candidates WHERE alpha_id=? AND
                   (robustness_verdict='REJECT' OR research_status='REJECTED' OR status='DISCARDED')
                UNION ALL SELECT 1 FROM events WHERE event_type IN ('CANDIDATE_REJECTED','B_TIER_SKIPPED')
                  AND json_extract(payload_json,'$.alpha_id')=?
                  AND (json_extract(payload_json,'$.report.verdict')='REJECT'
                       OR json_extract(payload_json,'$.gate')='submission_check') LIMIT 1
            """, (alpha_id, alpha_id)).fetchone())

    def update_candidate_status(self, alpha_id: str, status: str) -> None:
        if status in {"READY", "REVIEW_B", "PURE_PPA"} and self.research_blocked(alpha_id):
            raise ValueError("Rejected candidate")
        if status not in {"SUBMITTED", "DISCARDED"}:
            candidate = self.get_candidate(alpha_id)
            if candidate and status != candidate["research_status"]:
                raise ValueError("Candidate cannot be promoted by changing its workflow status")
        self._update_status("candidates", "alpha_id", alpha_id, status, CANDIDATE_STATUSES)

    def list_runs(self, track=None, status=None, limit=50, *, since=None) -> list[dict]:
        return self._list("runs", "created_at DESC, run_id", limit, since=since, track=track, status=status)

    def transient_stuck_candidates(self, since: str) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("""
                SELECT s.*, r.run_id, r.track AS run_track, r.status AS run_status,
                       r.created_at AS run_created_at, r.updated_at AS run_updated_at,
                       (SELECT count(*) FROM batches b WHERE b.run_id=r.run_id) AS batch_count,
                       (SELECT count(*) FROM simulations sm WHERE sm.run_id=r.run_id) AS simulation_count,
                       (SELECT e.payload_json FROM events e
                        WHERE e.run_id=r.run_id AND e.event_type LIKE '%_RUN_FINISHED'
                        ORDER BY e.id DESC LIMIT 1) AS finish_payload_json,
                       (SELECT e.payload_json FROM events e
                        WHERE e.run_id=r.run_id AND e.event_type LIKE '%_ERROR'
                        ORDER BY e.id DESC LIMIT 1) AS error_payload_json
                FROM idea_seeds s
                JOIN runs r ON r.run_id=(
                    SELECT r2.run_id FROM runs r2 WHERE r2.seed_id=s.seed_id
                    ORDER BY r2.created_at DESC, r2.run_id DESC LIMIT 1
                )
                WHERE s.status='STUCK' AND r.created_at>=?
                ORDER BY r.created_at DESC, s.seed_id
            """, (since,)).fetchall()
            return [self._decoded_row(row) for row in rows]

    def list_batches(self, run_id=None, limit=100, *, status=None) -> list[dict]:
        return self._list("batches", "created_at DESC, batch_id", limit, run_id=run_id, status=status)

    def list_simulations(self, run_id=None, limit=200, *, since=None) -> list[dict]:
        return self._list("simulations", "sim_id DESC", limit, since=since, run_id=run_id)

    def concentration_warnings(self, alpha_ids) -> dict[str, str]:
        """Historical summaries omit concentration; FAIL takes precedence across repeated checks."""
        ids = list(dict.fromkeys(alpha_ids))
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._connection() as db:
            return dict(db.execute(f"""
                SELECT alpha_id, MIN(result) FROM checks
                WHERE alpha_id IN ({placeholders}) AND check_name='CONCENTRATED_WEIGHT'
                  AND result IN ('FAIL', 'WARNING') GROUP BY alpha_id
            """, ids))

    def list_track_simulations(self, track: str, *, limit: int = 100) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("SELECT s.* FROM simulations s JOIN runs r ON s.run_id = r.run_id "
                              "WHERE r.track = ? ORDER BY s.sim_id DESC LIMIT ?", (track, limit))
            return [self._decoded_row(row) for row in rows]

    def list_candidates(self, track=None, status=None, limit=200, *, since=None) -> list[dict]:
        return self._list("candidates", "created_at DESC, alpha_id", limit, since=since, track=track, status=status)

    def list_events(self, limit=100, event_type=None, level=None, *, since=None) -> list[dict]:
        return self._list("events", "id DESC", limit, since=since, event_type=event_type, level=level)

    def list_daily_reports(self, limit=30) -> list[dict]:
        return self._list("daily_reports", "report_date DESC", limit)

    def latest_diversity_review(self) -> dict | None:
        rows = self.list_events(limit=1, event_type="PYRAMID_DIVERSITY_REVIEW")
        return rows[0]["payload_json"] if rows else None

    def list_lessons(self, region=None, category=None, limit=100) -> list[dict]:
        return self._list("lessons", "updated_at DESC, lesson_id", limit, region=region, category=category)

    def status_counts(self) -> dict:
        with self._connection() as db:
            return {
                "seeds": {status: n for status, n in db.execute("SELECT status, count(*) FROM idea_seeds GROUP BY status")},
                "candidates": [dict(row) for row in db.execute(
                    "SELECT track, tier, count(*) AS count FROM candidates GROUP BY track, tier ORDER BY track, tier")],
            }

    def simulation_throughput_stats(self, window_hours: int = 2) -> dict:
        """Return current remote concurrency and recent accepted batch throughput."""
        if type(window_hours) is not int or window_hours < 1:
            raise ValueError("window_hours must be a positive integer")
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        active_statuses = ("RESERVED", "RUNNING", "INTERRUPTED", "SUBMIT_UNKNOWN")
        placeholders = ", ".join("?" for _ in active_statuses)
        with self._connection() as db:
            db.execute("BEGIN")
            active_rows = db.execute(
                f"SELECT status, count(*) AS count FROM batches WHERE status IN ({placeholders}) "
                "GROUP BY status",
                active_statuses,
            ).fetchall()
            active_counts = {row["status"]: row["count"] for row in active_rows}
            recent = db.execute(
                "SELECT count(*) AS batch_count, avg(expression_count) AS avg_batch_size, "
                "coalesce(sum(expression_count), 0) AS total_simulations "
                "FROM batches WHERE created_at >= ? AND status <> 'NOT_SENT'",
                (cutoff,),
            ).fetchone()
        batch_count = recent["batch_count"]
        total_simulations = recent["total_simulations"]
        return {
            "window_hours": window_hours,
            "running_multisim_count": active_counts.get("RUNNING", 0),
            "active_batch_statuses": active_counts,
            "batch_count": batch_count,
            "avg_batch_size": round(recent["avg_batch_size"], 2) if recent["avg_batch_size"] is not None else None,
            "total_simulations": total_simulations,
            "sims_per_hour": round(total_simulations / window_hours, 1),
        }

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
        field_type: str, content: str, evidence_runs: Iterable[str], allow_unevidenced: bool = False,
    ) -> str:
        runs = set(evidence_runs)
        if (not runs and not allow_unevidenced) or any(not isinstance(run, str) or not run.strip() for run in runs):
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

    def set_runtime_kv(self, key: str, value: Any) -> None:
        self.set_runtime_state(key, value)

    def get_runtime_kv(self, key: str, default=None):
        return self.get_runtime_state(key, default)

    @staticmethod
    def _worker_activities(db) -> dict[str, dict]:
        row = db.execute("SELECT value_json FROM runtime_state WHERE key=?", (_WORKER_ACTIVITIES_KEY,)).fetchone()
        value = json.loads(row[0]) if row else {}
        return value if isinstance(value, dict) else {}

    def _publish_worker_activities(self, db, activities: dict[str, dict]) -> None:
        if activities:
            _, latest = max(
                activities.items(),
                key=lambda item: (item[1].get("_updated_at", ""), item[0]),
            )
            current = {key: value for key, value in latest.items() if key != "_updated_at"}
            current.update(active_runs=len(activities), active_run_ids=sorted(activities))
        else:
            current = None
        self._set_state(db, _WORKER_ACTIVITIES_KEY, activities)
        self._set_state(db, _WORKER_ACTIVITY_KEY, current)

    def update_worker_activity(self, run_id: str, activity: Mapping) -> None:
        """Atomically publish one run slot and refresh the legacy activity projection."""
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a nonempty string")
        if not isinstance(activity, Mapping):
            raise ValueError("worker activity must be a mapping")
        record = dict(activity)
        if record.get("run_id", run_id) != run_id:
            raise ValueError("worker activity run_id does not match its slot")
        record["run_id"] = run_id
        record["_updated_at"] = _now()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            activities = self._worker_activities(db)
            activities[run_id] = record
            self._publish_worker_activities(db, activities)

    def remove_worker_activity(self, run_id: str) -> None:
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a nonempty string")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            activities = self._worker_activities(db)
            if run_id in activities:
                activities.pop(run_id)
                self._publish_worker_activities(db, activities)

    def clear_worker_activities(self) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._publish_worker_activities(db, {})

    def list_worker_activities(self) -> list[dict]:
        activities = self.get_runtime_kv(_WORKER_ACTIVITIES_KEY, {})
        if not isinstance(activities, dict):
            return []
        rows = []
        for run_id, activity in activities.items():
            if not isinstance(activity, dict):
                continue
            rows.append((activity.get("_updated_at", ""), run_id, {
                key: value for key, value in activity.items() if key != "_updated_at"
            }))
        return [row for _, _, row in sorted(rows, reverse=True)]

    @staticmethod
    def _status(db) -> RuntimeStatus:
        row = db.execute("SELECT value_json FROM runtime_state WHERE key='status'").fetchone()
        return json.loads(row[0]) if row else "RUNNING"

    def get_runtime_status(self) -> RuntimeStatus:
        return self.get_runtime_state("status", "RUNNING")

    def set_runtime_status(self, status: RuntimeStatus, *, confirm_captcha_resolved=False) -> None:
        if status not in {"RUNNING", "PAUSED", "PAUSED_CAPTCHA", "STOPPED"}:
            raise ValueError(f"Invalid runtime status: {status!r}")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._status(db) == "PAUSED_CAPTCHA" and status != "PAUSED_CAPTCHA" and confirm_captcha_resolved is not True:
                raise ValueError("Confirm CAPTCHA was resolved manually before clearing PAUSED_CAPTCHA")
            self._set_state(db, "status", status)

    def get_daily_sim_count(self, ny_date: str) -> int:
        return self.get_runtime_state(_ny_date_key(ny_date), 0)

    def platform_budget_exhausted(self, ny_date: str) -> bool:
        return self.get_runtime_kv("budget_exhausted_marker") == [ny_date, "platform"]

    @staticmethod
    def _budget_marker(db):
        row = db.execute("SELECT value_json FROM runtime_state WHERE key='budget_exhausted_marker'").fetchone()
        return json.loads(row[0]) if row else None

    def mark_local_budget_exhausted(self, ny_date: str, limit: int) -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._budget_marker(db) in ([ny_date, "platform"], [ny_date, limit]):
                return False
            self._set_state(db, "budget_exhausted_marker", [ny_date, limit])
            return True

    @staticmethod
    def _track_sim_key(key: str, track: str) -> str:
        if track not in _TRACKS:
            raise ValueError("Invalid simulation track")
        return f"{key}:{track}"

    @staticmethod
    def _sim_count(db, key: str) -> int:
        row = db.execute("SELECT value_json FROM runtime_state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else 0

    def get_track_daily_sim_count(self, ny_date: str, track: str) -> int:
        return self.get_runtime_state(self._track_sim_key(_ny_date_key(ny_date), track), 0)

    def get_all_track_daily_sim_counts(self, ny_date: str) -> dict[str, int]:
        key = _ny_date_key(ny_date)
        with self._connection() as db:
            db.execute("BEGIN")
            return {track: self._sim_count(db, self._track_sim_key(key, track)) for track in _TRACKS}

    def reserve_simulations(self, ny_date: str, requested: int, limit: int, *, batch=None, jobs=(),
                            track: str | None = None, track_limit: int | None = None) -> int:
        """Charge before sending. An ambiguous transport error may already have started a batch."""
        key = _ny_date_key(ny_date)
        track_key = self._track_sim_key(key, track) if track is not None else None
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._status(db) != "RUNNING" or self._budget_marker(db) == [ny_date, "platform"]:
                return 0
            used = self._sim_count(db, key)
            remaining = max(0, limit - used)
            track_used = self._sim_count(db, track_key) if track_key is not None else 0
            if track_key is not None and track_limit is not None:
                remaining = min(remaining, max(0, track_limit - track_used))
            count = min(requested, remaining)
            if count > 0:
                stamp = _now()
                if batch is not None:
                    for job in jobs[:count]:
                        if db.execute("SELECT 1 FROM simulations WHERE fingerprint=? AND status!='CANCELLED'",
                                      (job["fingerprint"],)).fetchone():
                            raise DuplicateSimulation(job["fingerprint"])
                    self._insert(db, "batches", {**batch, "expression_count": count,
                                                "created_at": stamp, "updated_at": stamp})
                    for job in jobs[:count]:
                        db.execute("DELETE FROM simulations WHERE fingerprint=? AND status='CANCELLED'", (job["fingerprint"],))
                        self._insert(db, "simulations", {**job, "created_at": stamp})
                    db.execute("UPDATE runs SET budget_used=budget_used+?, updated_at=? WHERE run_id=?",
                               (count, stamp, batch["run_id"]))
                self._set_state(db, key, used + count)
                if track_key is not None:
                    self._set_state(db, track_key, track_used + count)
            return count

    def rollback_undelivered_batch(self, ny_date: str, batch_id: str, *, platform_limit=False) -> int:
        """Rollback an explicitly rejected submission in one quota/evidence transaction."""
        day_key = _ny_date_key(ny_date)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            batch = db.execute(
                "SELECT b.run_id, r.track FROM batches b JOIN runs r USING (run_id) WHERE b.batch_id=?",
                (batch_id,),
            ).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            track_key = self._track_sim_key(day_key, batch["track"])
            reserved = db.execute(
                "SELECT fingerprint FROM simulations WHERE batch_id=? AND run_id=? "
                "AND status='RESERVED' AND alpha_id IS NULL",
                (batch_id, batch["run_id"]),
            ).fetchall()
            count = len(reserved)
            if count:
                db.execute(
                    "UPDATE simulations SET status='CANCELLED' WHERE batch_id=? AND run_id=? "
                    "AND status='RESERVED' AND alpha_id IS NULL",
                    (batch_id, batch["run_id"]),
                )
                used = self._sim_count(db, day_key)
                track_used = self._sim_count(db, track_key)
                self._set_state(db, day_key, max(0, used - count))
                self._set_state(db, track_key, max(0, track_used - count))
                db.execute(
                    "UPDATE runs SET budget_used=max(0, budget_used-?), updated_at=? WHERE run_id=?",
                    (count, _now(), batch["run_id"]),
                )
            db.execute("UPDATE batches SET status='NOT_SENT', updated_at=? WHERE batch_id=?", (_now(), batch_id))
            if platform_limit and self._budget_marker(db) != [ny_date, "platform"]:
                self._set_state(db, "budget_exhausted_marker", [ny_date, "platform"])
                self._insert(db, "events", dict(
                    event_type="DAILY_BUDGET_EXHAUSTED", level="WARNING", track=batch["track"],
                    run_id=batch["run_id"], created_at=_now(),
                    payload_json={"ny_date": ny_date, "source": "platform", "batch_id": batch_id,
                                  "count": self._sim_count(db, day_key)},
                ))
            return count

    def update_batch(self, batch_id: str, status: str, *, location: str | None = None) -> None:
        with self._connection() as db:
            db.execute("UPDATE batches SET status=?, location=coalesce(?, location), updated_at=? WHERE batch_id=?",
                       (status, location, _now(), batch_id))

    def finish_simulation(self, fingerprint: str, fields: Mapping, checks: Iterable[Mapping] = ()) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM simulations WHERE fingerprint=?", (fingerprint,)).fetchone()
            if row is None:
                raise KeyError(fingerprint)
            self._insert(db, "simulations", {**self._decoded_row(row), **fields}, "fingerprint")
            for check in checks:
                self._insert(db, "checks", {**check, "created_at": _now()})

    def pending_super_screenings(self, seed_id: str) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("""
                SELECT s.* FROM simulations s JOIN runs r USING (run_id)
                WHERE r.seed_id=? AND s.sim_type='SUPER' AND s.alpha_id IS NOT NULL
                  AND s.status IN ('SCREEN_PENDING', 'COMPLETE')
                  AND (s.status='SCREEN_PENDING' OR json_extract(s.raw_summary_json, '$.screening')='PENDING')
                ORDER BY s.sim_id
            """, (seed_id,))
            return [self._decoded_row(row) for row in rows]

    def record_super_simulation_result(self, batch_id: str, alpha_id: str) -> None:
        """Save the result and release the remote slot in the same transaction."""
        with self._connection() as db:
            db.execute("UPDATE simulations SET status='SCREEN_PENDING', alpha_id=? "
                       "WHERE batch_id=? AND sim_type='SUPER' AND alpha_id IS NULL", (alpha_id, batch_id))
            db.execute("UPDATE batches SET status='COMPLETE', updated_at=? WHERE batch_id=?", (_now(), batch_id))

    def finish_run(self, run_id: str, status: str) -> None:
        with self._connection() as db:
            db.execute("UPDATE runs SET status=?, updated_at=? WHERE run_id=?", (status, _now(), run_id))

    def recover_interrupted_runs(self) -> None:
        """Called only while holding the worker lease; preserve charged jobs for review."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            stamp = _now()
            db.execute("UPDATE batches SET status=CASE WHEN location IS NULL THEN 'SUBMIT_UNKNOWN' ELSE 'INTERRUPTED' END, "
                       "updated_at=? WHERE status IN ('RESERVED', 'RUNNING') AND run_id IN "
                       "(SELECT run_id FROM runs WHERE status='RUNNING')", (stamp,))
            db.execute("UPDATE runs SET status='INTERRUPTED', updated_at=? WHERE status='RUNNING'", (stamp,))
            db.execute("UPDATE idea_seeds SET status='STUCK', updated_at=? WHERE status='RUNNING'",
                       (stamp,))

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
