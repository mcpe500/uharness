"""Single-writer SQLite persistence with explicit attempts and committed watermarks."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .. import CONTRACT_VERSION
from ..util import canonical_bytes, new_id, sha256_bytes, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiments (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    phase TEXT NOT NULL,
    configuration_hash TEXT NOT NULL,
    dataset_revision TEXT NOT NULL,
    dataset_checksum TEXT,
    random_seed INTEGER,
    planned_slots INTEGER NOT NULL,
    protocol_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS configurations (
    hash TEXT PRIMARY KEY,
    canonical_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    description_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    benchmark TEXT NOT NULL,
    subset TEXT NOT NULL,
    split TEXT NOT NULL,
    prompt_sha256 TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS run_slots (
    id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES experiments(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    configuration_hash TEXT NOT NULL REFERENCES configurations(hash),
    replication INTEGER NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(experiment_id, task_id, configuration_hash, replication)
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    slot_id TEXT NOT NULL REFERENCES run_slots(id),
    attempt INTEGER NOT NULL,
    retry_of TEXT REFERENCES sessions(id),
    thread_id TEXT,
    task_id TEXT NOT NULL,
    configuration_hash TEXT NOT NULL,
    mode TEXT NOT NULL,
    replication INTEGER NOT NULL,
    device_id TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_ms INTEGER,
    termination TEXT,
    state TEXT NOT NULL,
    telemetry_status TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    internal_token_hash TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(slot_id, attempt)
);
CREATE INDEX IF NOT EXISTS sessions_token_idx ON sessions(internal_token_hash);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    sequence INTEGER NOT NULL,
    inbound_ref TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    UNIQUE(session_id, sequence)
);
CREATE TABLE IF NOT EXISTS model_calls (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL REFERENCES requests(id),
    attempt INTEGER NOT NULL,
    provider_request_id TEXT,
    endpoint TEXT NOT NULL,
    model_requested TEXT NOT NULL,
    model_returned TEXT,
    role TEXT NOT NULL DEFAULT 'reasoner',
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_ms INTEGER,
    status TEXT NOT NULL,
    invocation_status TEXT NOT NULL,
    streaming INTEGER NOT NULL,
    finish_reason TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_tokens INTEGER,
    reasoning_tokens INTEGER,
    raw_usage_json TEXT,
    usage_status TEXT NOT NULL DEFAULT 'missing',
    provider_credit_usage_json TEXT,
    billed_cost REAL,
    estimated_cost REAL,
    currency TEXT,
    tariff_source TEXT,
    tariff_date TEXT,
    request_ref TEXT,
    response_ref TEXT
);
CREATE INDEX IF NOT EXISTS model_calls_request_idx ON model_calls(request_id);
CREATE TABLE IF NOT EXISTS tool_actions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    originating_request_id TEXT REFERENCES requests(id),
    tool_name TEXT,
    args_ref TEXT,
    output_ref TEXT,
    exit_code INTEGER,
    status TEXT,
    started_at TEXT,
    ended_at TEXT,
    failed INTEGER NOT NULL,
    first_reported_request_id TEXT NOT NULL REFERENCES requests(id)
);
CREATE TABLE IF NOT EXISTS request_actions (
    request_id TEXT NOT NULL REFERENCES requests(id),
    action_id TEXT NOT NULL REFERENCES tool_actions(id),
    newly_reported INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    PRIMARY KEY(request_id, action_id)
);
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    timestamp TEXT NOT NULL,
    scope TEXT NOT NULL,
    process_id INTEGER,
    container_id TEXT,
    cpu_percent REAL,
    ram_bytes INTEGER,
    vram_bytes INTEGER,
    disk_bytes INTEGER,
    sampling_interval_ms INTEGER,
    peak_definition TEXT,
    raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    revision INTEGER NOT NULL,
    evaluator_revision TEXT NOT NULL,
    image_digest TEXT,
    solution_sha256 TEXT NOT NULL,
    outcome TEXT NOT NULL,
    infrastructure_error TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_ms INTEGER,
    raw_result_ref TEXT,
    result_json TEXT NOT NULL,
    UNIQUE(session_id, revision)
);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    session_id TEXT REFERENCES sessions(id),
    revision INTEGER NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exports (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    parent_export_id TEXT,
    created_at TEXT NOT NULL,
    watermark INTEGER NOT NULL,
    content_fingerprint TEXT NOT NULL,
    manifest_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telemetry_gaps (
    id TEXT PRIMARY KEY,
    session_id TEXT REFERENCES sessions(id),
    request_id TEXT REFERENCES requests(id),
    type TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    sequence INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    type TEXT NOT NULL,
    duplicate_of TEXT,
    payload_ref TEXT,
    UNIQUE(session_id, sequence)
);
"""


class Database:
    """Thread-safe single connection; all research writes use full transactions."""

    def __init__(self, path: Path, source_id: str = "vps-01") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.source_id = source_id
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=5000")
        with self._lock:
            self.connection.executescript(SCHEMA)
            columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(model_calls)")}
            for name, kind in (("http_status", "INTEGER"), ("error_type", "TEXT")):
                if name not in columns:
                    self.connection.execute(f"ALTER TABLE model_calls ADD COLUMN {name} {kind}")
            self.connection.execute("PRAGMA user_version=1")
            self.connection.execute(
                "INSERT OR IGNORE INTO metadata(key,value) VALUES ('contract_version',?)",
                (CONTRACT_VERSION,),
            )
            self.connection.execute(
                "INSERT OR IGNORE INTO metadata(key,value) VALUES ('source_id',?)", (source_id,)
            )
            self.connection.execute(
                "INSERT OR IGNORE INTO metadata(key,value) VALUES ('watermark','0')"
            )

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
                self.connection.execute(
                    "UPDATE metadata SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT) WHERE key='watermark'"
                )
                self.connection.execute("COMMIT")
            except Exception:
                self.connection.execute("ROLLBACK")
                raise

    @property
    def watermark(self) -> int:
        with self._lock:
            row = self.connection.execute(
                "SELECT value FROM metadata WHERE key='watermark'"
            ).fetchone()
            return int(row["value"])

    def query(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self.connection.execute(sql, parameters).fetchall()]

    def create_experiment(
        self,
        experiment_id: str,
        phase: str,
        configuration: dict[str, Any],
        tasks: list[dict[str, Any]],
        replications: int,
        dataset_revision: str,
        dataset_checksum: str | None,
        random_seed: int,
        protocol_version: str,
    ) -> str:
        configuration_bytes = canonical_bytes(configuration)
        configuration_hash = sha256_bytes(configuration_bytes)
        excluded = set(configuration.get("not_evaluated_ids", []))
        if excluded and (phase != "exploratory" or not configuration.get("exception_approval")):
            raise ValueError("unauthorized reference exception")
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO configurations(hash,canonical_json,created_at) VALUES(?,?,?)",
                (configuration_hash, configuration_bytes.decode("utf-8"), utc_now()),
            )
            connection.execute(
                """INSERT INTO experiments(
                    id,source_id,phase,configuration_hash,dataset_revision,dataset_checksum,
                    random_seed,planned_slots,protocol_version,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    experiment_id,
                    self.source_id,
                    phase,
                    configuration_hash,
                    dataset_revision,
                    dataset_checksum,
                    random_seed,
                    len(tasks) * replications,
                    protocol_version,
                    utc_now(),
                ),
            )
            for task in tasks:
                connection.execute(
                    "INSERT OR IGNORE INTO tasks(id,benchmark,subset,split,prompt_sha256,metadata_json) VALUES(?,?,?,?,?,?)",
                    (
                        task["id"],
                        task.get("benchmark", "bigcodebench"),
                        task.get("subset", "hard"),
                        task.get("split", "instruct"),
                        task.get("prompt_sha256"),
                        json.dumps(task.get("metadata", {}), sort_keys=True),
                    ),
                )
                for replication in range(replications):
                    slot_id = new_id("slot")
                    connection.execute(
                        """INSERT INTO run_slots(
                            id,experiment_id,task_id,configuration_hash,replication,state,created_at
                        ) VALUES(?,?,?,?,?,?,?)""",
                        (
                            slot_id,
                            experiment_id,
                            task["id"],
                            configuration_hash,
                            replication,
                            "not_evaluated" if task["id"] in excluded else "pending",
                            utc_now(),
                        ),
                    )
        return configuration_hash

    def mark_slot_retry_pending(self, slot_id: str) -> None:
        with self.transaction() as connection:
            connection.execute("UPDATE run_slots SET state='retry_pending' WHERE id=?", (slot_id,))

    def slot_attempts(self, slot_id: str) -> list[dict[str, Any]]:
        return self.query(
            "SELECT * FROM sessions WHERE slot_id=? ORDER BY attempt", (slot_id,)
        )

    def experiment(self, experiment_id: str) -> dict[str, Any] | None:
        rows = self.query("SELECT * FROM experiments WHERE id=?", (experiment_id,))
        return rows[0] if rows else None

    def next_slot(self, experiment_id: str) -> dict[str, Any] | None:
        rows = self.query(
            """SELECT * FROM run_slots
               WHERE experiment_id=? AND state IN ('pending','retry_pending')
               ORDER BY created_at,id LIMIT 1""",
            (experiment_id,),
        )
        return rows[0] if rows else None

    def start_session(
        self, slot_id: str, *, retry_of: str | None = None, token_hash: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.transaction() as connection:
            slot = connection.execute("SELECT * FROM run_slots WHERE id=?", (slot_id,)).fetchone()
            if slot is None:
                raise KeyError(f"unknown run slot: {slot_id}")
            previous = connection.execute(
                "SELECT * FROM sessions WHERE slot_id=? ORDER BY attempt DESC LIMIT 1", (slot_id,)
            ).fetchone()
            # A finished session is final unless its slot was explicitly put back for retry
            # (an infrastructure cut, such as a provider quota refusal); the summary then
            # counts the latest attempt.
            if previous is not None and (
                previous["state"] == "running"
                or (previous["state"] in {"completed", "evaluated"} and slot["state"] != "retry_pending")
            ):
                raise RuntimeError(f"slot {slot_id} already has terminal or active session")
            attempt = 1 if previous is None else previous["attempt"] + 1
            session_id = new_id("session")
            now = utc_now()
            connection.execute(
                """INSERT INTO sessions(
                    id,source_id,slot_id,attempt,retry_of,task_id,configuration_hash,mode,
                    replication,started_at,state,telemetry_status,revision,internal_token_hash
                ) VALUES(?,?,?,?,?,?,?,?,?,?,'running','pending',0,?)""",
                (
                    session_id,
                    self.source_id,
                    slot_id,
                    attempt,
                    retry_of,
                    slot["task_id"],
                    slot["configuration_hash"],
                    "baseline",
                    slot["replication"],
                    now,
                    token_hash,
                ),
            )
            connection.execute("UPDATE sessions SET metadata_json=? WHERE id=?", (json.dumps(metadata or {}), session_id))
            connection.execute("UPDATE run_slots SET state='running' WHERE id=?", (slot_id,))
        return self.session(session_id)

    def session(self, session_id: str) -> dict[str, Any]:
        rows = self.query("SELECT * FROM sessions WHERE id=?", (session_id,))
        if not rows:
            raise KeyError(session_id)
        return rows[0]

    def session_by_token(self, session_id: str, token_hash: str) -> dict[str, Any] | None:
        rows = self.query(
            "SELECT * FROM sessions WHERE id=? AND internal_token_hash=?",
            (session_id, token_hash),
        )
        return rows[0] if rows else None

    def finish_session(
        self, session_id: str, state: str, termination: str, telemetry_status: str = "complete",
        duration_ms: int | None = None, slot_state: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.transaction() as connection:
            session = connection.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise KeyError(session_id)
            ended_at = utc_now()
            connection.execute(
                """UPDATE sessions SET ended_at=?,duration_ms=?,state=?,termination=?,
                   telemetry_status=? WHERE id=?""",
                (ended_at, duration_ms, state, termination, telemetry_status, session_id),
            )
            if metadata is not None:
                connection.execute("UPDATE sessions SET metadata_json=? WHERE id=?", (json.dumps(metadata), session_id))
            if slot_state is None:
                slot_state = "completed" if state in {"completed", "evaluated"} else "incomplete"
            connection.execute(
                "UPDATE run_slots SET state=? WHERE id=?", (slot_state, session["slot_id"])
            )

    def finalize_no_solution_slots(self, experiment_id: str) -> int:
        """Close slots whose latest finished session ended without a solution.

        The attempt is final under the one-shot protocol, so the slot is processed.
        """
        with self.transaction() as connection:
            rows = connection.execute(
                """SELECT s.slot_id FROM sessions s JOIN run_slots r ON r.id=s.slot_id
                   WHERE r.experiment_id=? AND r.state='incomplete' AND s.termination='solution_missing'
                     AND s.ended_at IS NOT NULL
                     AND s.attempt=(SELECT MAX(attempt) FROM sessions WHERE slot_id=s.slot_id)""",
                (experiment_id,),
            ).fetchall()
            for row in rows:
                connection.execute("UPDATE run_slots SET state='completed' WHERE id=?", (row["slot_id"],))
            return len(rows)

    def has_evaluation_error(self, experiment_id: str) -> bool:
        return bool(self.query(
            """SELECT 1 FROM sessions s JOIN run_slots r ON r.id=s.slot_id
               WHERE r.experiment_id=? AND s.state IN ('evaluation_error','completed') LIMIT 1""",
            (experiment_id,)))

    def experiment_summary(self, experiment_id: str) -> dict[str, Any]:
        """Outcome tally scoped to one experiment."""
        slot_states = {
            row["state"]: row["count"]
            for row in self.query(
                "SELECT state,COUNT(*) AS count FROM run_slots WHERE experiment_id=? GROUP BY state",
                (experiment_id,),
            )
        }
        outcomes = {
            row["outcome"]: row["count"]
            for row in self.query(
                """SELECT e.outcome AS outcome,COUNT(DISTINCT s.id) AS count FROM evaluations e
                   JOIN sessions s ON s.id=e.session_id JOIN run_slots r ON r.id=s.slot_id
                   WHERE r.experiment_id=? AND e.outcome IN ('pass','fail','not_evaluated')
                   AND e.revision=s.revision
                   AND s.attempt=(SELECT MAX(attempt) FROM sessions WHERE slot_id=s.slot_id)
                   GROUP BY e.outcome""",
                (experiment_id,),
            )
        }
        no_solution = self.query(
            """SELECT COUNT(*) AS count FROM sessions s JOIN run_slots r ON r.id=s.slot_id
               WHERE r.experiment_id=? AND s.termination='solution_missing'
               AND s.attempt=(SELECT MAX(attempt) FROM sessions WHERE slot_id=s.slot_id)""",
            (experiment_id,),
        )[0]["count"]
        return {
            "planned_slots": sum(slot_states.values()),
            "slots": slot_states,
            "pass": outcomes.get("pass", 0),
            "fail": outcomes.get("fail", 0),
            "not_evaluated": outcomes.get("not_evaluated", 0) + slot_states.get("not_evaluated", 0),
            "reference_exceptions": slot_states.get("not_evaluated", 0),
            "no_solution": no_solution,
            "terminations": {row["termination"]: row["n"] for row in self.query(
                """SELECT s.termination, COUNT(*) AS n FROM sessions s JOIN run_slots r ON r.id=s.slot_id
                   WHERE r.experiment_id=? AND s.termination IS NOT NULL GROUP BY s.termination""", (experiment_id,))},
            "usage": self.usage_summary(experiment_id),
        }

    def reconcile_stale(self, experiment_id: str) -> list[str]:
        """Mark interrupted sessions without inventing outcomes or retrying silently."""
        with self.transaction() as connection:
            rows = connection.execute(
                """SELECT sessions.id,sessions.slot_id FROM sessions
                   JOIN run_slots ON run_slots.id=sessions.slot_id
                   WHERE run_slots.experiment_id=? AND sessions.state='running'""",
                (experiment_id,),
            ).fetchall()
            for row in rows:
                connection.execute(
                    """UPDATE sessions SET state='interrupted',termination='process_restart',
                       telemetry_status='incomplete',ended_at=? WHERE id=?""",
                    (utc_now(), row["id"]),
                )
                connection.execute(
                    "UPDATE run_slots SET state='incomplete' WHERE id=?", (row["slot_id"],)
                )
                connection.execute(
                    "INSERT INTO telemetry_gaps(id,session_id,type,detail,created_at) VALUES(?,?,?,?,?)",
                    (new_id("gap"), row["id"], "restart_interruption", "session was running at reconciliation", utc_now()),
                )
            return [row["id"] for row in rows]

    def mark_telemetry_failed(self, session_id: str, detail: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE sessions SET telemetry_status='failed' WHERE id=?", (session_id,)
            )
            connection.execute(
                "INSERT INTO telemetry_gaps(id,session_id,type,detail,created_at) VALUES(?,?,?,?,?)",
                (new_id("gap"), session_id, "telemetry_persistence_failure", detail, utc_now()),
            )

    def create_request(self, session_id: str, inbound_ref: str, request_id: str | None = None) -> dict[str, Any]:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 AS sequence FROM requests WHERE session_id=?",
                (session_id,),
            ).fetchone()
            request_id = request_id or new_id("request")
            now = utc_now()
            connection.execute(
                "INSERT INTO requests(id,session_id,sequence,inbound_ref,started_at,status) VALUES(?,?,?,?,?,'recording')",
                (request_id, session_id, row["sequence"], inbound_ref, now),
            )
            return {"id": request_id, "sequence": row["sequence"], "started_at": now}

    def update_request(self, request_id: str, status: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE requests SET status=?,ended_at=? WHERE id=?", (status, utc_now(), request_id)
            )

    def start_model_call(self, request_id: str, endpoint: str, model: str, streaming: bool, request_ref: str) -> str:
        call_id = new_id("call")
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO model_calls(
                    id,request_id,attempt,endpoint,model_requested,started_at,status,
                    invocation_status,streaming,request_ref
                ) VALUES(?,?,1,?,?,?,'pending','unknown',?,?)""",
                (call_id, request_id, endpoint, model, utc_now(), int(streaming), request_ref),
            )
        return call_id

    def update_model_call(self, call_id: str, **fields: Any) -> None:
        allowed = {
            "provider_request_id", "model_returned", "ended_at", "duration_ms", "status",
            "invocation_status", "finish_reason", "input_tokens", "output_tokens", "cached_tokens",
            "reasoning_tokens", "raw_usage_json", "usage_status", "provider_credit_usage_json",
            "response_ref", "role", "http_status", "error_type",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unsupported model call fields: {sorted(unknown)}")
        if not fields:
            return
        assignments = ",".join(f"{key}=?" for key in fields)
        with self.transaction() as connection:
            connection.execute(
                f"UPDATE model_calls SET {assignments} WHERE id=?",  # noqa: S608 - whitelist above
                (*fields.values(), call_id),
            )

    def record_action(
        self,
        session_id: str,
        request_id: str,
        action_id: str,
        failed: bool,
        *,
        tool_name: str | None = None,
        output_ref: str | None = None,
        exit_code: int | None = None,
        status: str | None = None,
    ) -> bool:
        """Record first observation and replay edges; return newly_reported."""
        with self.transaction() as connection:
            existing = connection.execute("SELECT failed FROM tool_actions WHERE id=?", (action_id,)).fetchone()
            if existing is not None and bool(existing["failed"]) != failed:
                raise ValueError(f"conflicting outcomes for action {action_id!r}")
            newly_reported = existing is None
            if newly_reported:
                connection.execute(
                    """INSERT INTO tool_actions(
                        id,session_id,originating_request_id,tool_name,output_ref,exit_code,
                        status,failed,first_reported_request_id
                    ) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        action_id,
                        session_id,
                        request_id,
                        tool_name,
                        output_ref,
                        exit_code,
                        status,
                        int(failed),
                        request_id,
                    ),
                )
            connection.execute(
                "INSERT OR IGNORE INTO request_actions(request_id,action_id,newly_reported,failed) VALUES(?,?,?,?)",
                (request_id, action_id, int(newly_reported), int(failed)),
            )
            return newly_reported

    def repair_rounds(self, session_id: str) -> int:
        rows = self.query(
            """SELECT COUNT(DISTINCT request_actions.request_id) AS count
               FROM request_actions JOIN requests ON requests.id=request_actions.request_id
               WHERE requests.session_id=? AND request_actions.newly_reported=1
               AND request_actions.failed=1""",
            (session_id,),
        )
        return int(rows[0]["count"])

    def record_evaluation(
        self, session_id: str, revision: int, evaluator_revision: str, solution_sha256: str,
        outcome: str, result: dict[str, Any], raw_result_ref: str | None,
        image_digest: str | None = None, infrastructure_error: str | None = None,
    ) -> str:
        evaluation_id = new_id("evaluation")
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO evaluations(
                    id,session_id,revision,evaluator_revision,image_digest,solution_sha256,
                    outcome,infrastructure_error,started_at,raw_result_ref,result_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    evaluation_id, session_id, revision, evaluator_revision, image_digest,
                    solution_sha256, outcome, infrastructure_error, utc_now(), raw_result_ref,
                    canonical_bytes(result).decode("utf-8"),
                ),
            )
            if infrastructure_error is None:
                connection.execute("UPDATE sessions SET state='evaluated',revision=? WHERE id=?", (revision, session_id))
                connection.execute(
                    "UPDATE run_slots SET state='completed' WHERE id=(SELECT slot_id FROM sessions WHERE id=?)",
                    (session_id,),
                )
            else:
                connection.execute("UPDATE sessions SET state='evaluation_error',revision=? WHERE id=?", (revision, session_id))
                connection.execute(
                    "UPDATE run_slots SET state='incomplete' WHERE id=(SELECT slot_id FROM sessions WHERE id=?)",
                    (session_id,),
                )
        return evaluation_id

    def record_resource(
        self, session_id: str, sample: dict[str, Any]
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO resources(
                    id,session_id,timestamp,scope,process_id,container_id,cpu_percent,ram_bytes,
                    vram_bytes,disk_bytes,sampling_interval_ms,peak_definition,raw_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_id("resource"),
                    session_id,
                    sample["timestamp"],
                    sample["scope"],
                    sample.get("pid"),
                    sample.get("container_id"),
                    sample.get("cpu_percent"),
                    sample.get("ram_bytes"),
                    sample.get("vram_bytes"),
                    sample.get("disk_bytes"),
                    sample.get("sampling_interval_ms", 1000),
                    "process_resident_peak_over_samples",
                    canonical_bytes(sample).decode("utf-8"),
                ),
            )

    def record_event(
        self, event_id: str, session_id: str, event_type: str,
        payload_ref: str, duplicate_of: str | None = None,
    ) -> bool:
        with self.transaction() as connection:
            existing = connection.execute("SELECT payload_ref FROM events WHERE event_id=?", (event_id,)).fetchone()
            if existing is not None:
                if existing["payload_ref"] != payload_ref:
                    raise ValueError(f"conflicting duplicate event: {event_id}")
                return False
            sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO events(event_id,session_id,sequence,timestamp,type,duplicate_of,payload_ref) VALUES(?,?,?,?,?,?,?)",
                (event_id, session_id, sequence, utc_now(), event_type, duplicate_of, payload_ref),
            )
            return True

    def record_gap(self, session_id: str | None, gap_type: str, detail: str, request_id: str | None = None) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO telemetry_gaps(id,session_id,request_id,type,detail,created_at) VALUES(?,?,?,?,?,?)",
                (new_id("gap"), session_id, request_id, gap_type, detail, utc_now()),
            )

    def published_sessions(self) -> list[dict[str, Any]]:
        sessions = self.query(
            """SELECT experiments.id AS experiment_id,sessions.id AS session_id,sessions.revision
               FROM sessions JOIN run_slots ON run_slots.id=sessions.slot_id
               JOIN experiments ON experiments.id=run_slots.experiment_id
               WHERE sessions.state!='running' ORDER BY sessions.started_at,sessions.id"""
        )
        return [{**session, "revision": revision} for session in sessions
                for revision in range(session["revision"] + 1)]

    def usage_summary(self, experiment_id: str | None = None) -> dict[str, Any]:
        row = self.query(
            """SELECT COUNT(*) AS calls, COUNT(CASE WHEN m.usage_status!='complete' THEN 1 END) AS missing,
                      COALESCE(SUM(m.input_tokens),0)+COALESCE(SUM(m.output_tokens),0) AS known_subtotal
               FROM model_calls m JOIN requests q ON q.id=m.request_id
               JOIN sessions s ON s.id=q.session_id JOIN run_slots r ON r.id=s.slot_id
               WHERE ? IS NULL OR r.experiment_id=?""", (experiment_id, experiment_id))[0]
        row["total"] = None if row["missing"] or not row["calls"] else row["known_subtotal"]
        return row

    def coverage(self) -> dict[str, Any]:
        planned = self.query("SELECT COUNT(*) AS count FROM run_slots")[0]["count"]
        states = {row["state"]: row["count"] for row in self.query("SELECT state,COUNT(*) AS count FROM sessions GROUP BY state")}
        missing_usage = self.query(
            "SELECT COUNT(*) AS count FROM model_calls WHERE usage_status!='complete'"
        )[0]["count"]
        evaluator_pending = self.query(
            """SELECT COUNT(*) AS count FROM sessions
               LEFT JOIN evaluations ON evaluations.session_id=sessions.id
               WHERE sessions.state IN ('completed','evaluated') AND evaluations.id IS NULL"""
        )[0]["count"]
        counts = self.query(
            """SELECT COUNT(CASE WHEN s.state='evaluated' THEN 1 END) AS completed,
                      COUNT(CASE WHEN s.state IN ('failed','telemetry_failed','interrupted') THEN 1 END) AS failed
               FROM sessions s WHERE s.attempt=(SELECT MAX(attempt) FROM sessions WHERE slot_id=s.slot_id)""")[0]
        completed, failed = counts["completed"], counts["failed"]
        incomplete = planned - completed - failed
        return {
            "planned_slots": planned,
            "completed": completed,
            "incomplete": incomplete,
            "failed": failed,
            "missing_usage": missing_usage,
            "missing_events": self.query(
                "SELECT COUNT(*) AS n FROM telemetry_gaps WHERE type!='missing_or_partial_provider_usage'")[0]["n"],
            "evaluator_pending": evaluator_pending,
            "session_states": states,
        }

    def logical_fingerprint(self) -> str:
        """Hash canonical logical rows, excluding publication bookkeeping."""
        with self._lock:
            tables = [
                row["name"] for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall() if row["name"] != "exports"
            ]
            logical: dict[str, Any] = {}
            for table in tables:
                columns = [row["name"] for row in self.connection.execute(f"PRAGMA table_info({table})")]
                rows = self.connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()  # noqa: S608
                logical[table] = {"columns": columns, "rows": [[row[column] for column in columns] for row in rows]}
            return sha256_bytes(canonical_bytes(logical))

    def backup_to(self, destination: Path) -> None:
        """Use SQLite's online backup API for a committed standalone snapshot."""
        if destination.exists():
            raise FileExistsError(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(destination)
            try:
                self.connection.backup(target)
                result = target.execute("PRAGMA quick_check").fetchone()[0]
                if result != "ok":
                    raise RuntimeError(f"snapshot quick_check failed: {result}")
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
