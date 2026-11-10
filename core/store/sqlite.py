import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .backup import daily as copy_ledger


_TURN_LINK = ("@anpai-turns", "INTERNAL", "/messages/turn")
_FOREVER = "9999-12-31T23:59:59Z"
_UNSET = object()
_LOG = logging.getLogger(__name__)


class StoreError(Exception):
    def __init__(self, code, message=None):
        super().__init__(message or code)
        self.code = code


class TerminalLeaseUnconfirmed(StoreError):
    """An expired terminal lease has no service-confirmed disconnected proxy."""

    def __init__(self):
        super().__init__("CONFLICT", "Expired terminal lease: cannot confirm that the terminal proxy exited or disconnected")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _sql_error(error):
    message = str(error)
    codes = (
        "IDEMPOTENCY_CONFLICT", "TURN_STOP_UNCONFIRMED", "HUMAN_PROOF_REQUIRED",
        "REVIEW_REQUIRED", "GRAPH_OWNED", "GATE_REQUIRED", "FORBIDDEN", "CONFLICT",
    )
    code = next((item for item in codes if item in message), "CONFLICT")
    return StoreError(code, message)


class Store:
    def __init__(self, path, *, epoch="local", schema_path=None, backup_keep=7):
        if not epoch:
            raise ValueError("epoch is required")
        self.path = Path(path)
        self.epoch = epoch
        self.backup_keep = backup_keep
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        schema = Path(schema_path) if schema_path else Path(__file__).parents[2] / "contracts" / "store.sql"
        try:
            self._migrate(schema)
        except Exception:
            self._conn.close()
            raise
        self._backup_on_start()

    def daily_backup(self, directory=None, *, keep=None, now=None):
        """One ledger copy per day in directory (default <ledger dir>/backups);
        None when today's copy already exists."""
        with self._lock:
            return copy_ledger(self._conn, directory or self.path.parent / "backups",
                               keep=self.backup_keep if keep is None else keep, now=now)

    def _backup_on_start(self):
        """Startup keeps one copy per day; a backup that fails only logs, it never
        keeps the service from starting on a ledger that is otherwise fine."""
        try:
            self.daily_backup()
        except Exception:
            _LOG.warning("daily backup of %s failed", self.path, exc_info=True)

    def close(self):
        with self._lock:
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    @contextmanager
    def _write(self):
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                yield
                self._conn.commit()
            except sqlite3.Error as error:
                self._conn.rollback()
                raise _sql_error(error) from error
            except Exception:
                self._conn.rollback()
                raise

    def _migrate(self, schema):
        with self._lock:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise StoreError("UNSUPPORTED_VERSION", f"database version {version} is newer than 1")
            if version == 0:
                has_tables = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
                ).fetchone()
                if has_tables:
                    backup = sqlite3.connect(f"{self.path}.v0.backup")
                    try:
                        self._conn.backup(backup)
                    finally:
                        backup.close()
                self._conn.executescript(schema.read_text(encoding="utf-8"))
            row = self._conn.execute("SELECT version, checksum FROM schema_migrations ORDER BY version DESC LIMIT 1").fetchone()
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version != 1 or row is None or row["version"] != 1 or row["checksum"] != "draft-1":
                raise StoreError("CONFLICT", "schema migration metadata does not match v1")
            violations = self._conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise StoreError("CONFLICT", "database has foreign key violations")

    def execute_idempotent(self, principal, method, path, key, request, operation, *, created_at=None, expires_at=None):
        request_hash = hashlib.sha256(_json(request).encode("utf-8")).hexdigest()
        with self._write():
            row = self._conn.execute(
                "SELECT * FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?",
                (principal, method, path, key),
            ).fetchone()
            if row:
                if row["request_hash"] != request_hash:
                    raise StoreError("IDEMPOTENCY_CONFLICT")
                return row["status_code"], json.loads(row["response"])
            status_code, response = operation()
            created = created_at or _now()
            expires = expires_at or (_parse_time(created) + timedelta(days=7)).isoformat().replace("+00:00", "Z")
            self._conn.execute(
                "INSERT INTO idempotency VALUES(?,?,?,?,?,?,?,?,?)",
                (principal, method, path, key, request_hash, status_code, created, expires, _json(response)),
            )
            return status_code, response

    def create_bot(self, bot_id, name, definition, *, created_at=None):
        content = _json(definition)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with self._write():
            self._conn.execute("INSERT INTO bots VALUES(?,?,?,?)", (bot_id, name, 1, content))
            self._conn.execute("INSERT INTO bot_versions VALUES(?,?,?,?)", (bot_id, 1, digest, created_at or _now()))
        return self.get_bot(bot_id)

    def update_bot(self, bot_id, definition, expected_version, *, name=None, created_at=None):
        content = _json(definition)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with self._write():
            old = self._conn.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
            if not old:
                raise StoreError("NOT_FOUND")
            if old["version"] != expected_version:
                raise StoreError("CONFLICT", "stale bot version")
            version = expected_version + 1
            self._conn.execute(
                "INSERT INTO bot_versions VALUES(?,?,?,?)", (bot_id, version, digest, created_at or _now())
            )
            self._conn.execute(
                "UPDATE bots SET name=?,version=?,definition=? WHERE id=? AND version=?",
                (name if name is not None else old["name"], version, content, bot_id, expected_version),
            )
        return self.get_bot(bot_id)

    def get_bot(self, bot_id, version=None):
        with self._lock:
            if version is None:
                row = self._conn.execute(
                    "SELECT b.*,v.content_hash,v.created_at FROM bots b JOIN bot_versions v ON v.bot_id=b.id AND v.version=b.version WHERE b.id=?",
                    (bot_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT b.id,b.name,v.version,b.definition,v.content_hash,v.created_at FROM bots b JOIN bot_versions v ON v.bot_id=b.id WHERE b.id=? AND v.version=?",
                    (bot_id, version),
                ).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        result = dict(row)
        result["definition"] = json.loads(result["definition"])
        return result

    def create_session(self, session_id, bot_id, cli, origin, workdir, *, bot_version=None, cli_session_id=None, started_at=None):
        with self._write():
            if bot_version is None:
                row = self._conn.execute("SELECT version FROM bots WHERE id=?", (bot_id,)).fetchone()
                if not row:
                    raise StoreError("NOT_FOUND")
                bot_version = row["version"]
            self._conn.execute(
                "INSERT INTO sessions(id,bot_id,bot_version,cli,cli_session_id,state,origin,workdir,started_at) VALUES(?,?,?,?,?,'starting',?,?,?)",
                (session_id, bot_id, bot_version, cli, cli_session_id, origin, workdir, started_at or _now()),
            )
        return self.get_session(session_id)

    def get_session(self, session_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        return dict(row)

    def transition_session(self, session_id, state):
        with self._write():
            self._conn.execute("UPDATE sessions SET state=? WHERE id=?", (state, session_id))
            if not self._get_exists("sessions", session_id):
                raise StoreError("NOT_FOUND")
        return self.get_session(session_id)

    def _get_exists(self, table, row_id):
        return self._conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (row_id,)).fetchone() is not None

    def recover_interrupted(self):
        with self._write():
            sessions = self._conn.execute(
                "UPDATE sessions SET state='unknown' WHERE state IN ('starting','idle','busy')"
            ).rowcount
            turns = self._conn.execute(
                "UPDATE session_turns SET state='unknown' WHERE state IN ('running','cancel_pending')"
            ).rowcount
            active_runs = self._conn.execute("SELECT id FROM runs WHERE status='running'").fetchall()
            for run in active_runs:
                self.transition_run(run["id"], "unknown")
            runs = len(active_runs)
            actions = self._conn.execute(
                "UPDATE action_invocations SET status='unknown' WHERE status IN ('queued','running')"
            ).rowcount
            leases = self._conn.execute("SELECT resource_id FROM input_leases").fetchall()
            for lease in leases:
                self._conn.execute("UPDATE input_resources SET generation=generation+1 WHERE id=?", (lease["resource_id"],))
            self._conn.execute("DELETE FROM input_leases")
        return {"sessions": sessions, "turns": turns, "runs": runs, "actions": actions, "leases": len(leases)}

    def create_turn(self, turn_id, session_id, *, started_at=None):
        with self._write():
            self._conn.execute(
                "INSERT INTO session_turns VALUES(?,?,'running',?)", (turn_id, session_id, started_at or _now())
            )
        return self.get_turn(turn_id)

    def get_turn(self, turn_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM session_turns WHERE id=?", (turn_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        return dict(row)

    def transition_turn(self, turn_id, state):
        with self._write():
            self._conn.execute("UPDATE session_turns SET state=? WHERE id=?", (state, turn_id))
            if not self._get_exists("session_turns", turn_id):
                raise StoreError("NOT_FOUND")
        return self.get_turn(turn_id)

    def add_turn_stop_evidence(self, turn_id, kind, evidence_ref):
        with self._write():
            self._conn.execute("INSERT INTO turn_stop_evidence VALUES(?,?,?)", (turn_id, kind, _json(evidence_ref)))

    def resolve_unknown_turn(self, turn_id, principal_id):
        with self._write():
            self._conn.execute("INSERT INTO turn_unknown_resolutions VALUES(?,?)", (turn_id, principal_id))

    def append_turn_event(self, turn_id, kind, payload):
        with self._write():
            turn = self._conn.execute("SELECT state FROM session_turns WHERE id=?", (turn_id,)).fetchone()
            if not turn:
                raise StoreError("NOT_FOUND")
            cursor = self._conn.execute(
                "INSERT INTO turn_events(turn_id,kind,late,payload) VALUES(?,?,?,?)",
                (turn_id, kind, int(turn["state"] != "running"), _json(payload)),
            )
            return {"seq": cursor.lastrowid, "turn_id": turn_id, "kind": kind, "late": bool(cursor.lastrowid and turn["state"] != "running"), "payload": payload}

    def register_principal(self, principal_id, kind, via):
        with self._write():
            self._conn.execute("INSERT INTO principals VALUES(?,?,?)", (principal_id, kind, via))

    def register_owner(self, principal_id):
        with self._write():
            self._conn.execute("INSERT INTO owner_principals VALUES(?)", (principal_id,))

    def create_decision(self, decision_id, context, options, recommend, *, action=None, action_approve_option=None):
        with self._write():
            self._conn.execute(
                "INSERT INTO decisions(id,context,options,recommend,action,action_approve_option,state) VALUES(?,?,?,?,?,?,'open')",
                (decision_id, context, _json(options), recommend, _json(action) if action is not None else None, action_approve_option),
            )
        return self.get_decision(decision_id)

    def get_decision(self, decision_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        result = dict(row)
        result["options"] = json.loads(result["options"])
        if result["action"] is not None:
            result["action"] = json.loads(result["action"])
        return result

    def list_decisions(self, state=None):
        with self._lock:
            if state is None:
                ids = self._conn.execute("SELECT id FROM decisions ORDER BY rowid").fetchall()
            else:
                ids = self._conn.execute("SELECT id FROM decisions WHERE state=? ORDER BY rowid", (state,)).fetchall()
        return [self.get_decision(row["id"]) for row in ids]

    def answer_decision(self, decision_id, answer, principal_id, via):
        with self._write():
            row = self._conn.execute("SELECT options FROM decisions WHERE id=?", (decision_id,)).fetchone()
            if not row:
                raise StoreError("NOT_FOUND")
            if answer not in json.loads(row["options"]):
                raise StoreError("CONFLICT", "answer is not an option")
            self._conn.execute(
                "UPDATE decisions SET state='answered',answer=?,answered_by=?,answered_via=? WHERE id=?",
                (answer, principal_id, via, decision_id),
            )
        return self.get_decision(decision_id)

    def expire_decision(self, decision_id):
        with self._write():
            self._conn.execute("UPDATE decisions SET state='expired' WHERE id=?", (decision_id,))
        return self.get_decision(decision_id)

    def mark_decision_executed(self, decision_id):
        with self._write():
            self._conn.execute("UPDATE decisions SET state='executed' WHERE id=?", (decision_id,))
        return self.get_decision(decision_id)

    def create_action_invocation(self, invocation_id, principal, target, action, arguments, *, effect,
                                 outcome, status, shadow, decision_id=None, created_at=None):
        """The gate's first verdict is check 1 of the invocation, committed with it."""
        with self._write():
            self._conn.execute(
                "INSERT INTO action_invocations(id,principal,target_kind,plugin_id,action,arguments,effect,outcome,status,shadow,executed,decision_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
                (invocation_id, principal, target["kind"], target.get("plugin_id"), action, _json(arguments), effect,
                 outcome, status, int(shadow), decision_id, created_at or _now()),
            )
            self._conn.execute(
                "INSERT INTO action_gate_checks(invocation_id,seq,outcome,shadow) VALUES(?,1,?,?)",
                (invocation_id, outcome, int(shadow)),
            )
        return self.get_action_invocation(invocation_id)

    def record_gate_check(self, invocation_id, outcome, *, shadow, decision_id=None, decision_proof=None, status=None):
        """Append the next gate verdict; status moves the invocation to it in the same transaction.
        The schema enforces order, the decision binding and that external work stays shadowed."""
        with self._write():
            seq = self._conn.execute(
                "SELECT COALESCE(max(seq),0)+1 FROM action_gate_checks WHERE invocation_id=?", (invocation_id,)
            ).fetchone()[0]
            self._conn.execute(
                "INSERT INTO action_gate_checks VALUES(?,?,?,?,?,?)",
                (invocation_id, seq, decision_id, outcome, int(shadow), decision_proof),
            )
            if status is not None:
                self._conn.execute(
                    "UPDATE action_invocations SET status=?,outcome=?,shadow=? WHERE id=?",
                    (status, outcome, int(shadow), invocation_id),
                )
        return self.get_action_invocation(invocation_id)

    def get_action_invocation(self, invocation_id=None, *, decision_id=None):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM action_invocations WHERE id=? OR (? IS NOT NULL AND decision_id=?) ORDER BY rowid LIMIT 1",
                (invocation_id, decision_id, decision_id),
            ).fetchone()
            checks = [] if not row else self._conn.execute(
                "SELECT seq,decision_id,outcome,shadow,decision_proof FROM action_gate_checks WHERE invocation_id=? ORDER BY seq",
                (row["id"],),
            ).fetchall()
        if not row:
            raise StoreError("NOT_FOUND")
        result = dict(row)
        result["arguments"] = json.loads(result["arguments"])
        result["checks"] = [dict(check) for check in checks]
        return result

    def put_content(self, sha256, path, created_by, *, principals=()):
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise StoreError("INVALID_REQUEST", "invalid content hash")
        with self._write():
            old = self._conn.execute("SELECT path FROM content_objects WHERE sha256=?", (sha256,)).fetchone()
            if old and old["path"] != path:
                raise StoreError("CONFLICT", "content hash already has another path")
            if not old:
                self._conn.execute("INSERT INTO content_objects VALUES(?,?,?)", (sha256, path, created_by))
            for principal in principals:
                self.grant_content(sha256, principal)
        return {"sha256": sha256, "path": path}

    def grant_content(self, sha256, principal_id):
        with self._write():
            if not self._get_exists("principals", principal_id):
                raise StoreError("CONFLICT", "unknown principal")
            self._conn.execute(
                "INSERT OR IGNORE INTO content_grants SELECT ?,? WHERE EXISTS(SELECT 1 FROM content_objects WHERE sha256=?)",
                (sha256, principal_id, sha256),
            )
            if not self._conn.execute("SELECT 1 FROM content_grants WHERE sha256=? AND principal=?", (sha256, principal_id)).fetchone():
                raise StoreError("CONFLICT", "unknown content object")

    def append_message(self, session_id, message, *, created_at=None, turn_id=None):
        """turn_id links the message to the turn it started or produced, in the same transaction.
        v1 has no column for it, so the link is an internal row of the idempotency ledger."""
        body_ref = message["body_ref"]
        created = created_at or _now()
        with self._write():
            content = self._conn.execute("SELECT path FROM content_objects WHERE sha256=?", (body_ref["sha256"],)).fetchone()
            if not content or content["path"] != body_ref.get("path"):
                raise StoreError("INVALID_REQUEST", "unknown content reference")
            self._conn.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                (message["mid"], message["thread"], message["from"], message["to"], message["kind"], message["trust"], message["hop"], _json(body_ref)),
            )
            cursor = self._conn.execute(
                "INSERT INTO session_messages(session_id,mid,created_at) VALUES(?,?,?)",
                (session_id, message["mid"], created),
            )
            if turn_id is not None:
                link = _json({"turn_id": turn_id})
                self._conn.execute(
                    "INSERT INTO idempotency VALUES(?,?,?,?,?,200,?,?,?)",
                    (*_TURN_LINK, message["mid"], hashlib.sha256(link.encode("utf-8")).hexdigest(), created, _FOREVER, link),
                )
            return {"seq": cursor.lastrowid, **message}

    def list_messages(self, session_id, *, after=0, limit=50):
        if after < 0 or not 1 <= limit <= 100:
            raise StoreError("INVALID_REQUEST")
        with self._lock:
            rows = self._conn.execute(
                "SELECT sm.seq,sm.session_id,sm.created_at,m.*,json_extract(i.response,'$.turn_id') AS turn_id"
                " FROM session_messages sm JOIN messages m ON m.mid=sm.mid LEFT JOIN idempotency i"
                " ON i.principal=? AND i.method=? AND i.path=? AND i.key=sm.mid"
                " WHERE sm.session_id=? AND sm.seq>? ORDER BY sm.seq LIMIT ?",
                (*_TURN_LINK, session_id, after, limit + 1),
            ).fetchall()
        items = []
        for row in rows[:limit]:
            item = dict(row)
            item["body_ref"] = json.loads(item["body_ref"])
            items.append(item)
        return {"items": items, "next_after": items[-1]["seq"] if len(rows) > limit else None}

    def record_event(self, event_id, source, sender_id, raw_ref, dedupe_key, trust, *, received_at=None):
        values = (event_id, source, sender_id, _json(raw_ref), dedupe_key, trust, received_at or _now())
        with self._write():
            old = self._conn.execute("SELECT * FROM events WHERE source=? AND dedupe_key=?", (source, dedupe_key)).fetchone()
            if old:
                expected = (old["source"], old["sender_id"], old["raw_ref"], old["dedupe_key"], old["trust"])
                if expected != values[1:6]:
                    raise StoreError("CONFLICT", "event dedupe key has different content")
                return self.get_event(old["id"])
            self._conn.execute(
                "INSERT INTO events(id,source,sender_id,raw_ref,dedupe_key,trust,received_at) VALUES(?,?,?,?,?,?,?)", values
            )
        return self.get_event(event_id)

    def get_event(self, event_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        result = dict(row)
        result["raw_ref"] = json.loads(result["raw_ref"])
        result["triage"] = json.loads(result["triage"]) if result["triage"] else None
        return result

    def _task_lifecycle(self, kind, data):
        """Persist the event and its subscriber outbox inside the caller's transaction."""
        event_id = secrets.token_hex(16)
        self._conn.execute("INSERT INTO lifecycle_events(event_id,kind,cause_id,data) VALUES(?,?,NULL,?)",
                           (event_id, kind, _json(data)))
        self._conn.execute(
            "INSERT INTO lifecycle_deliveries(plugin_id,event_id,status) "
            "SELECT plugin_id,?,'pending' FROM lifecycle_subscriptions WHERE kind=?", (event_id, kind))

    def get_task(self, task_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        result = dict(row)
        result["change"] = bool(result["change"])
        result["graph_ref"] = json.loads(result["graph_ref"]) if result["graph_ref"] else None
        result["evidence"] = json.loads(result["evidence"])
        return result

    def create_task(self, task_id, data, created_by):
        with self._write():
            self.get_bot(data["owner_bot"])
            self._conn.execute(
                "INSERT INTO tasks(id,title,owner_bot,change,line_id,graph_ref,created_by) VALUES(?,?,?,?,?,?,?)",
                (task_id, data["title"], data["owner_bot"], int(data["change"]), data.get("line_id"),
                 _json(data["graph_ref"]) if data.get("graph_ref") is not None else None, created_by))
            task = self.get_task(task_id)
            self._task_lifecycle("task.created", task)
            self.append_stream_event("task.updated", task)
            return task

    def update_task(self, task_id, patch, expected_revision):
        with self._write():
            old = self.get_task(task_id)
            if old["revision"] != expected_revision:
                raise StoreError("CONFLICT")
            evidence = patch.get("evidence", old["evidence"])
            state = patch.get("state", old["state"])
            # A successful non-terminal update advances the concurrency token. Completion
            # keeps it only if the reviewed evidence is unchanged, so its pass remains valid.
            bump = state != "done" or evidence != old["evidence"]
            self._conn.execute("UPDATE tasks SET state=?,evidence=?,revision=? WHERE id=?",
                               (state, _json(evidence), old["revision"] + int(bump), task_id))
            task = self.get_task(task_id)
            self._task_lifecycle("task.updated", task)
            self.append_stream_event("task.updated", task)
            return task

    def get_run(self, run_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise StoreError("NOT_FOUND")
            result = dict(row)
            event = self._conn.execute(
                "SELECT data FROM lifecycle_events WHERE kind='run.created' AND json_extract(data,'$.id')=? "
                "ORDER BY seq LIMIT 1", (run_id,)).fetchone()
            if event and 'dispatch_context' in (data := json.loads(event['data'])):
                result['dispatch_context'] = data['dispatch_context']
            return result

    def create_run(self, run_id, data, *, status="queued"):
        with self._write():
            task = self.get_task(data["task_id"])
            session = self.get_session(data["session_id"])
            if (session["bot_id"] != data["executor"] or session["bot_version"] != data["bot_version"]
                    or session["state"] in ("ended", "unknown") or task["revision"] != data["task_revision"]):
                raise StoreError("CONFLICT")
            self._conn.execute(
                "INSERT INTO runs(id,task_id,executor,model,effort,status,tokens_in,tokens_out,out_dir,verdict,"
                "session_id,bot_version,task_revision) VALUES(?,?,?,?,?,?,NULL,NULL,?,'pending',?,?,?)",
                (run_id, data["task_id"], data["executor"], data["model"], data["effort"], status,
                 "runs/" + run_id, data["session_id"], data["bot_version"], data["task_revision"]))
            run = self.get_run(run_id)
            if 'dispatch_context' in data:
                run['dispatch_context'] = data['dispatch_context']
            self._task_lifecycle("run.created", run)
            if status == "running":
                self._task_lifecycle("run.started", run)
            self.append_stream_event("task.updated", task)
            return run

    def transition_run(self, run_id, status, *, tokens_in=_UNSET, tokens_out=_UNSET, out_dir=None, verdict=None):
        """Record a verified execution transition. Unknown is never automatically retried."""
        with self._write():
            old = self.get_run(run_id)
            if old["status"] in ("done", "failed") and status == old["status"] and all((
                    tokens_in is _UNSET or tokens_in == old["tokens_in"],
                    tokens_out is _UNSET or tokens_out == old["tokens_out"],
                    out_dir is None or out_dir == old["out_dir"],
                    verdict is None or verdict == old["verdict"])):
                return old
            self._conn.execute("UPDATE runs SET status=?,tokens_in=?,tokens_out=?,out_dir=?,verdict=? WHERE id=?",
                               (status, old["tokens_in"] if tokens_in is _UNSET else tokens_in,
                                old["tokens_out"] if tokens_out is _UNSET else tokens_out,
                                out_dir if out_dir is not None else old["out_dir"],
                                verdict if verdict is not None else old["verdict"], run_id))
            run = self.get_run(run_id)
            if status != old["status"]:
                if status == "running":
                    self._task_lifecycle("run.started", run)
                elif status in ("done", "failed", "unknown"):
                    self._task_lifecycle("run.finished", run)
                    self.append_stream_event("run.finished", run)
            return run

    def get_review(self, review_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        result = dict(row)
        result["notes_ref"] = json.loads(result["notes_ref"])
        return result

    def create_review(self, review_id, data, reviewer_bot):
        with self._write():
            task = self.get_task(data["task_id"])
            if task["state"] in ("done", "dropped"):
                raise StoreError("CONFLICT")
            watermark = self._conn.execute("SELECT COALESCE(max(rowid),0) FROM runs WHERE task_id=?",
                                           (data["task_id"],)).fetchone()[0]
            self._conn.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?,?)",
                               (review_id, data["task_id"], data["revision"], reviewer_bot,
                                data["verdict"], _json(data["notes_ref"]), watermark))
            review = self.get_review(review_id)
            # The frozen stream schema has no review event; this invalidates task views.
            self.append_stream_event("task.updated", task)
            return review

    def get_task_projection(self, task_id):
        with self._lock:
            task = self.get_task(task_id)
            row = self._conn.execute(
                "SELECT o.*,EXISTS(SELECT 1 FROM task_projection_applications a "
                "WHERE a.task_id=o.task_id AND a.source_revision=o.source_revision) AS applied "
                "FROM task_projection_observations o WHERE o.task_id=? ORDER BY o.source_revision DESC LIMIT 1",
                (task_id,)).fetchone()
            if not row:
                raise StoreError("NOT_FOUND")
            result = dict(row)
            if not result["applied"]:
                # The contract has no generic pending reason. Only report REVIEW_REQUIRED
                # when the current completion gate actually fails; otherwise fail closed.
                if result["state"] != "done" or task["state"] == "done":
                    raise StoreError("CONFLICT")
                target_revision = task["revision"] + int(task["state"] == "dropped")
                watermark, unsettled = self._conn.execute(
                    "SELECT COALESCE(max(rowid),0),COALESCE(max(status IN ('queued','running','unknown')),0) "
                    "FROM runs WHERE task_id=?", (task_id,)).fetchone()
                review = self._conn.execute(
                    "SELECT * FROM reviews WHERE task_id=? AND revision=? ORDER BY rowid DESC LIMIT 1",
                    (task_id, target_revision)).fetchone()
                independent = review and review["reviewer_bot"] != task["owner_bot"] and not self._conn.execute(
                    "SELECT 1 FROM runs WHERE task_id=? AND executor=? LIMIT 1",
                    (task_id, review["reviewer_bot"])).fetchone()
                valid = independent and review["verdict"] == "pass" and review["run_watermark"] == watermark
                if not unsettled and (not task["change"] or valid):
                    raise StoreError("CONFLICT")
        result["source_ref"] = json.loads(result["source_ref"])
        result["applied"] = bool(result["applied"])
        result["blocked_reason"] = None if result["applied"] else "REVIEW_REQUIRED"
        return result

    def append_stream_event(self, event_type, data):
        with self._write():
            cursor = self._conn.execute(
                "INSERT INTO stream_events(epoch,type,data) VALUES(?,?,?)", (self.epoch, event_type, _json(data))
            )
            return {"seq": cursor.lastrowid, "epoch": self.epoch, "type": event_type, "data": data}

    def stream_events(self, *, after=0, limit=50, epoch=None):
        if after < 0 or not 1 <= limit <= 100:
            raise StoreError("INVALID_REQUEST")
        epoch = epoch or self.epoch
        if epoch != self.epoch:
            raise StoreError("CURSOR_EXPIRED")
        with self._lock:
            maximum = self._conn.execute("SELECT COALESCE(max(seq),0) FROM stream_events WHERE epoch=?", (epoch,)).fetchone()[0]
            if after > maximum:
                raise StoreError("INVALID_REQUEST", "future cursor")
            first = self._conn.execute("SELECT min(seq) FROM stream_events WHERE epoch=?", (epoch,)).fetchone()[0]
            if first is not None and after and after < first - 1:
                raise StoreError("CURSOR_EXPIRED")
            rows = self._conn.execute(
                "SELECT * FROM stream_events WHERE epoch=? AND seq>? ORDER BY seq LIMIT ?", (epoch, after, limit + 1)
            ).fetchall()
        items = [{"seq": row["seq"], "epoch": row["epoch"], "type": row["type"], "data": json.loads(row["data"])} for row in rows[:limit]]
        return {"items": items, "next_after": items[-1]["seq"] if len(rows) > limit else None}

    def register_input_resource(self, resource_id, connector_id, native_session_id=None):
        with self._write():
            self._conn.execute(
                "INSERT INTO input_resources(id,connector_id,native_session_id) VALUES(?,?,?)",
                (resource_id, connector_id, native_session_id),
            )

    def link_session_resource(self, session_id, resource_id):
        with self._write():
            self._conn.execute("INSERT INTO session_input_resources VALUES(?,?)", (session_id, resource_id))

    def acquire_lease(self, resource_id, principal, holder, expires_at):
        with self._write():
            resource = self._conn.execute("SELECT generation FROM input_resources WHERE id=?", (resource_id,)).fetchone()
            if not resource:
                raise StoreError("NOT_FOUND")
            previous = self._conn.execute("SELECT holder,expires_at FROM input_leases WHERE resource_id=?", (resource_id,)).fetchone()
            if previous:
                if _parse_time(previous["expires_at"]) > _parse_time(_now()):
                    raise StoreError("CONFLICT", "resource already leased")
                if previous["holder"] == "terminal":
                    raise TerminalLeaseUnconfirmed()
                if holder == "terminal" and self._conn.execute(
                    "SELECT 1 FROM session_turns t JOIN session_input_resources s ON s.session_id=t.session_id "
                    "WHERE s.resource_id=? AND t.state IN ('running','cancel_pending') LIMIT 1", (resource_id,)
                ).fetchone():
                    raise StoreError("CONFLICT", "terminal takeover requires the running turn to stop")
                # Window writes are fenced by the same lock at every actual CLI write.
                # Delete and advance the fence within this transaction; turn gates are unchanged.
                self._conn.execute("DELETE FROM input_leases WHERE resource_id=?", (resource_id,))
            generation = resource["generation"] + 1
            lease_id = secrets.token_hex(16)
            self._conn.execute("UPDATE input_resources SET generation=? WHERE id=?", (generation, resource_id))
            self._conn.execute(
                "INSERT INTO input_leases VALUES(?,?,?,?,?,?)",
                (resource_id, lease_id, generation, principal, holder, expires_at),
            )
        return {"resource_id": resource_id, "lease_id": lease_id, "generation": generation, "principal": principal, "holder": holder, "expires_at": expires_at}

    def _lease(self, resource_id, lease_id, generation):
        row = self._conn.execute("SELECT * FROM input_leases WHERE resource_id=?", (resource_id,)).fetchone()
        if not row or row["lease_id"] != lease_id or row["generation"] != generation:
            raise StoreError("CONFLICT", "stale lease")
        return row

    def renew_lease(self, resource_id, lease_id, generation, expires_at, *, now=None):
        with self._write():
            lease = self._lease(resource_id, lease_id, generation)
            if _parse_time(lease["expires_at"]) <= _parse_time(now or _now()):
                raise StoreError("CONFLICT", "expired lease")
            self._conn.execute(
                "UPDATE input_leases SET expires_at=? WHERE resource_id=?", (expires_at, resource_id)
            )
        return {**dict(lease), "expires_at": expires_at}

    def release_lease(self, resource_id, lease_id, generation):
        with self._write():
            self._lease(resource_id, lease_id, generation)
            self._conn.execute("DELETE FROM input_leases WHERE resource_id=?", (resource_id,))

    def lease_status(self, session_id, *, lease_id=None, generation=None, principal=None, now=None):
        with self._lock:
            row = self._conn.execute(
                "SELECT r.id resource_id,r.generation resource_generation,l.* FROM session_input_resources sr JOIN input_resources r ON r.id=sr.resource_id LEFT JOIN input_leases l ON l.resource_id=r.id WHERE sr.session_id=?",
                (session_id,),
            ).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        owned = (row["lease_id"] is not None and row["lease_id"] == lease_id and row["generation"] == generation
                 and (principal is None or row["principal"] == principal))
        current = _parse_time(now or _now())
        return {
            "resource_id": row["resource_id"],
            "generation": row["resource_generation"],
            "can_write": bool(owned and _parse_time(row["expires_at"]) > current),
            "lease_id": row["lease_id"] if owned else None,
            "holder": row["holder"] if owned else None,
            "expires_at": row["expires_at"] if owned else None,
        }
