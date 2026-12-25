import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .backup import daily as copy_ledger
from .graph_projection import GraphProjection


_LEASE_EXPIRY = ("@anpai-leases", "INTERNAL", "/leases/expired")
_TURN_LINK = ("@anpai-turns", "INTERNAL", "/messages/turn")
_FOREVER = "9999-12-31T23:59:59Z"
_UNSET = object()
_LOG = logging.getLogger(__name__)
DEFAULT_STREAM_MAX_EVENTS = 10000
_STORE_SCHEMA = Path(__file__).parents[2] / "contracts" / "store.sql"
_SCHEMA_MIGRATIONS = ((1, "draft-1"), (2, "m3-1"), (3, "stream-retention-1"), (4, "turn-timing-1"))
SUPERVISOR_TYPES = frozenset(("supervisor", "lead"))
# As in backend.redact, match 32-byte unpadded base64url values embedded in text.
_ISSUED = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048][A-Za-z0-9_-]*")

# Keep the v1 definition used for seeding and historical hash checks identical.
_DEFAULT_SUPERVISOR_V1 = {
    "name": "主管",
    "avatar": "主",
    "type": "supervisor",
    "mode": "resident",
    "executors": [{"cli": "claude-code", "model": "sonnet", "effort": "low"}],
    "studio": ".",
    "brief": "brief.md",
    "listen": {"version": 1, "rules": []},
    "trust": "owner",
}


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


def _mask_issued(value):
    if isinstance(value, str):
        return _ISSUED.sub("[REDACTED]", value)
    if isinstance(value, dict):
        masked = {}
        pending = {}
        for key, item in value.items():
            masked_key = _mask_issued(key)
            if masked_key == key:
                masked[key] = _mask_issued(item)
            else:
                pending[key] = masked_key

        # Reserve unchanged keys first and assign placeholders the same way in every copy.
        next_suffix = {}
        for key in sorted(pending):
            masked_key = unique_key = pending[key]
            suffix = next_suffix.get(masked_key, 2)
            while unique_key in masked:
                unique_key = f"{masked_key}#{suffix}"
                suffix += 1
            next_suffix[masked_key] = suffix
            masked[unique_key] = _mask_issued(value[key])
        return masked
    if isinstance(value, list):
        return [_mask_issued(item) for item in value]
    return value


def _mask_issued_json(text):
    if not isinstance(text, str) or len(text) < 43:
        return text
    value = json.loads(text)
    masked = _mask_issued(value)
    return _json(masked) if masked != value else text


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
    def __init__(self, path, *, epoch="local", schema_path=None, backup_keep=7,
                 stream_max_events=DEFAULT_STREAM_MAX_EVENTS, turn_clock=None):
        if not epoch:
            raise ValueError("epoch is required")
        if type(stream_max_events) is not int or stream_max_events < 1:
            raise ValueError("stream_max_events must be a positive integer")
        self.path = Path(path)
        self.epoch = epoch
        self.backup_keep = backup_keep
        self.stream_max_events = stream_max_events
        self._turn_clock = turn_clock or _now
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        schema = Path(schema_path) if schema_path else _STORE_SCHEMA
        try:
            self._migrate(schema)
            from .m5 import M5Ledger
            self.m5 = M5Ledger(self)
            from .images import ImageLedger
            self.images = ImageLedger(self)
        except Exception:
            self._conn.close()
            raise
        self._backup_on_start()
        self.prune_stream_events()
        self.graph_projection = GraphProjection(self)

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

    def in_transaction(self):
        """Report whether the caller is already inside a ledger transaction."""
        with self._lock:
            return self._conn.in_transaction

    @contextmanager
    def _write(self):
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            self._observed_expiries = {}
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute("SAVEPOINT store_write")
                yield
                self._conn.commit()
            except Exception as error:
                try:
                    if self._observed_expiries and self._conn.in_transaction:
                        # A rejected operation must roll back its changes, while
                        # observed expiries must survive under the same writer lock.
                        self._conn.execute("ROLLBACK TO store_write")
                        for (resource, lease_id, deadline), observed_at in self._observed_expiries.items():
                            if self._conn.execute(
                                "SELECT 1 FROM input_leases WHERE resource_id=? AND lease_id=? AND expires_at=?",
                                (resource, lease_id, deadline),
                            ).fetchone():
                                self._remember_lease_expiry(lease_id, observed_at)
                        self._conn.commit()
                finally:
                    self._conn.rollback()
                if isinstance(error, sqlite3.Error):
                    raise _sql_error(error) from error
                raise

    def _migrate(self, schema):
        with self._lock:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            latest = _SCHEMA_MIGRATIONS[-1][0]
            if version > latest:
                raise StoreError("UNSUPPORTED_VERSION", f"database version {version} is newer than {latest}")
            existing_v1 = version == 1
            existing_v2 = version == 2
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
            def validate(expected):
                if not 1 <= expected <= latest:
                    raise StoreError("CONFLICT", "schema migration metadata does not match database version")
                try:
                    rows = self._conn.execute("SELECT version,checksum FROM schema_migrations ORDER BY version").fetchall()
                except sqlite3.Error as error:
                    raise StoreError("CONFLICT", "missing schema migration metadata") from error
                required = _SCHEMA_MIGRATIONS[:expected]
                if tuple(map(tuple, rows)) != required:
                    raise StoreError("CONFLICT", "schema migration metadata does not match database version")
            with self._write():
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                if version > latest:
                    raise StoreError("UNSUPPORTED_VERSION", f"database version {version} is newer than {latest}")
                validate(version)
                if self._conn.execute("PRAGMA foreign_key_check").fetchall():
                    raise StoreError("CONFLICT", "database has foreign key violations")
                if version == 1:
                    if existing_v1:
                        # Hold the write lock while a separate read connection backs up
                        # the exact v1 ledger, including commits before this lock.
                        backup_path = Path(f"{self.path}.v1-{secrets.token_hex(8)}.backup")
                        fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        os.close(fd)
                        try:
                            source = sqlite3.connect(str(self.path))
                            try:
                                backup = sqlite3.connect(str(backup_path))
                                try:
                                    source.backup(backup)
                                finally:
                                    backup.close()
                            finally:
                                source.close()
                        except Exception:
                            backup_path.unlink(missing_ok=True)
                            raise
                    statements = Path(__file__).with_name("m3.sql").read_text(encoding="utf-8")
                    for statement in statements.split(";\n"):
                        if statement.strip():
                            self._conn.execute(statement)
                    self._conn.execute("INSERT INTO schema_migrations VALUES(2,'m3-1',?)", (_now(),))
                    self._conn.execute("PRAGMA user_version=2")
                if version in (1, 2):
                    if existing_v2:
                        self._migration_backup(2)
                    self._conn.execute("CREATE TABLE stream_retention(epoch TEXT PRIMARY KEY, floor INTEGER NOT NULL CHECK(floor>=0), high INTEGER NOT NULL CHECK(high>=floor))")
                    self._conn.execute("INSERT INTO stream_retention SELECT epoch,0,max(seq) FROM stream_events GROUP BY epoch")
                    self._conn.execute("CREATE INDEX stream_events_epoch_seq ON stream_events(epoch,seq)")
                    # Older versions had no timestamp. Start their seven-day window
                    # at upgrade rather than discarding potentially recent events.
                    self._conn.execute("ALTER TABLE stream_events ADD COLUMN created_at TEXT NOT NULL DEFAULT ''")
                    self._conn.execute("UPDATE stream_events SET created_at=?", (_now(),))
                    self._conn.execute("CREATE TABLE stream_panels(epoch TEXT NOT NULL, plugin_id TEXT NOT NULL, panel_id TEXT NOT NULL, data TEXT NOT NULL CHECK(json_valid(data)), PRIMARY KEY(epoch,plugin_id,panel_id))")
                    self._conn.execute("""INSERT OR REPLACE INTO stream_panels
                        SELECT epoch,json_extract(data,'$.plugin_id'),json_extract(data,'$.panel.id'),data
                        FROM stream_events WHERE type='panel.updated'
                        AND json_type(data,'$.plugin_id')='text' AND json_type(data,'$.panel.id')='text'
                        ORDER BY seq""")
                    self._conn.execute("INSERT INTO schema_migrations VALUES(3,'stream-retention-1',?)", (_now(),))
                    self._conn.execute("PRAGMA user_version=3")
                if version < 4:
                    if version == 3:
                        self._migration_backup(3)
                    self._install_turn_timing()
                    self._conn.execute("INSERT INTO schema_migrations VALUES(4,'turn-timing-1',?)", (_now(),))
                    self._conn.execute("PRAGMA user_version=4")
                self._scrub_legacy_action_arguments()
            validate(latest)

    def _install_turn_timing(self):
        # The current bootstrap contract already includes these columns. Upgrades
        # of earlier ledgers run the same DDL under the existing writer lock.
        if any(row["name"] == "duration_source" for row in self._conn.execute("PRAGMA table_info(session_turns)")):
            return
        ddl = _STORE_SCHEMA.read_text(encoding="utf-8").split("-- BEGIN TURN TIMING\n", 1)[1]
        statement = ""
        for line in ddl.split("-- END TURN TIMING", 1)[0].splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                self._conn.execute(statement)
                statement = ""

    def _scrub_legacy_action_arguments(self):
        # Already-version-3 ledgers can contain these values. Scrub only argument
        # payloads and their copies, leaving action identities and references intact.
        triggers = sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER
        triggers_enabled = self._conn.getconfig(triggers)
        secure_delete = self._conn.execute("PRAGMA secure_delete").fetchone()[0]
        self._conn.create_function("mask_issued", 1, _mask_issued_json, deterministic=True)
        try:
            # The migration holds the writer lock. Restore the connection's guards
            # after these payload-only updates to otherwise immutable records.
            self._conn.setconfig(triggers, False)
            self._conn.execute("PRAGMA secure_delete=ON")
            self._conn.execute("""UPDATE action_invocations SET arguments=mask_issued(arguments)
                WHERE arguments != mask_issued(arguments)""")
            for table, column, path in (
                ("decisions", "action", "$.arguments"),
                ("idempotency", "response", "$.arguments"),
                ("idempotency", "response", "$.action.arguments"),
                ("stream_events", "data", "$.action.arguments"),
            ):
                arguments = f"CASE WHEN json_type({column}, '{path}')='object' THEN json_extract({column}, '{path}') END"
                self._conn.execute(f"""UPDATE {table}
                    SET {column}=json_set({column}, '{path}', json(mask_issued({arguments})))
                    WHERE {arguments} != mask_issued({arguments})""")
        finally:
            self._conn.setconfig(triggers, triggers_enabled)
            self._conn.execute(f"PRAGMA secure_delete={secure_delete}")
            self._conn.create_function("mask_issued", 1, None)

    def _migration_backup(self, version):
        """Back up the pre-migration database while the writer lock is held."""
        backup_path = Path(f"{self.path}.v{version}-{secrets.token_hex(8)}.backup")
        fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        try:
            with closing(sqlite3.connect(str(self.path))) as source, closing(sqlite3.connect(str(backup_path))) as backup:
                source.backup(backup)
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise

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

    def bind_native_session(self, session_id, native_id):
        """Bind a CLI-assigned id once, on the session and its fenced input resource."""
        with self._write():
            session = self.get_session(session_id)
            if session['cli_session_id'] == native_id:
                return None
            if session['cli_session_id'] is not None:
                raise StoreError('CONFLICT', 'session already has a different native id')
            updated = self._conn.execute(
                "UPDATE input_resources SET native_session_id=? WHERE native_session_id IS NULL "
                "AND id=(SELECT resource_id FROM session_input_resources WHERE session_id=?)",
                (native_id, session_id),
            )
            if updated.rowcount != 1:
                raise StoreError('CONFLICT', 'resource cannot bind the native id')
            self._conn.execute("UPDATE sessions SET cli_session_id=? WHERE id=?", (native_id, session_id))
            return self.get_session(session_id)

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
            self.m5.recover()
        return {"sessions": sessions, "turns": turns, "runs": runs, "actions": actions, "leases": len(leases)}

    def _read_turn_clock(self):
        try:
            timestamp = self._turn_clock()
            instant = _parse_time(timestamp)
            if instant.utcoffset() is not None:
                return timestamp, instant
        except (AttributeError, OverflowError, TypeError, ValueError, OSError):
            pass
        return None, None

    def create_turn(self, turn_id, session_id, *, started_at=None):
        with self._write():
            if not started_at:
                sample, _ = self._read_turn_clock()
                started_at = sample or _now()
            self._conn.execute(
                "INSERT INTO session_turns(id,session_id,state,started_at) VALUES(?,?,'running',?)",
                (turn_id, session_id, started_at),
            )
        return self.get_turn(turn_id)

    def get_turn(self, turn_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM session_turns WHERE id=?", (turn_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        return {name: value for name, value in dict(row).items() if value is not None}

    def turn_timing(self, turn, native_duration_ms):
        """Sample service wall time once. A trusted native duration wins independently."""
        timing = {}
        ended_at, ended = self._read_turn_clock()
        if ended is not None:
            try:
                elapsed = ended - _parse_time(turn["started_at"])
            except (OverflowError, TypeError, ValueError):
                pass
            else:
                if elapsed >= timedelta(0):
                    timing["ended_at"] = ended_at
                    timing.update(duration_ms=elapsed // timedelta(milliseconds=1), duration_source="service")
        if native_duration_ms is not None:
            timing.update(duration_ms=native_duration_ms, duration_source="native")
        return timing

    def transition_turn(self, turn_id, state, *, timing=None):
        with self._write():
            if timing:
                updated = self._conn.execute(
                    "UPDATE session_turns SET state=?,ended_at=?,duration_ms=?,duration_source=? WHERE id=?",
                    (state, timing.get("ended_at"), timing.get("duration_ms"), timing.get("duration_source"), turn_id),
                )
            else:
                updated = self._conn.execute("UPDATE session_turns SET state=? WHERE id=?", (state, turn_id))
            if updated.rowcount != 1:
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
        """Keep expiry idempotent while retaining the executed-state transition guard."""
        with self._write():
            self._conn.execute("UPDATE decisions SET state='expired' WHERE id=? AND state!='expired'", (decision_id,))
        return self.get_decision(decision_id)

    def mark_decision_executed(self, decision_id):
        with self._write():
            self._conn.execute("UPDATE decisions SET state='executed' WHERE id=?", (decision_id,))
        return self.get_decision(decision_id)

    def create_action_invocation(self, invocation_id, principal, target, action, arguments, *, effect,
                                 outcome, status, shadow, decision_id=None, created_at=None, output_ref=None):
        """The gate's first verdict is check 1 of the invocation, committed with it."""
        with self._write():
            self._conn.execute(
                "INSERT INTO action_invocations(id,principal,target_kind,plugin_id,action,arguments,effect,outcome,status,shadow,executed,decision_id,created_at,output_ref)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
                (invocation_id, principal, target["kind"], target.get("plugin_id"), action, _json(arguments), effect,
                 outcome, status, int(shadow), decision_id, created_at or _now(), _json(output_ref) if output_ref is not None else None),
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

    def start_local_action(self, invocation_id):
        """After the gate rechecks allow, atomically record it and start a local action."""
        with self._write():
            row = self._conn.execute(
                "SELECT effect,status,outcome,shadow,executed,decision_id FROM action_invocations WHERE id=?",
                (invocation_id,),
            ).fetchone()
            if row is None or tuple(row) != ('local', 'queued', 'allow', 0, 0, None):
                raise StoreError('CONFLICT')
            seq = self._conn.execute(
                "SELECT COALESCE(max(seq),0)+1 FROM action_gate_checks WHERE invocation_id=?", (invocation_id,)
            ).fetchone()[0]
            self._conn.execute("INSERT INTO action_gate_checks VALUES(?,?,NULL,'allow',0,NULL)",
                               (invocation_id, seq))
            self._conn.execute("UPDATE action_invocations SET status='running',executed=1 WHERE id=?",
                               (invocation_id,))
        return self.get_action_invocation(invocation_id)

    def finish_local_action(self, invocation_id, status, *, output_ref=None):
        """Move a local action to a terminal state, attaching its output in the same transaction.

        `succeeded` and `failed` require the invocation to be running and take the
        registered content Ref of its receipt (`output_ref`, or None). `unknown`
        fences an invocation that is still queued or running and carries no output.
        The final allow check, the output and the status commit together, or not at
        all. Repeating the same status with the same output returns the saved
        invocation without another check; another status or output conflicts."""
        if status not in ("succeeded", "failed", "unknown"):
            raise StoreError("INVALID_REQUEST", "unknown terminal action status")
        if status == "unknown" and output_ref is not None:
            raise StoreError("INVALID_REQUEST", "an unknown action cannot have output")
        with self._write():
            row = self._conn.execute(
                "SELECT effect,shadow,status,output_ref FROM action_invocations WHERE id=?",
                (invocation_id,),
            ).fetchone()
            if row is None:
                raise StoreError("NOT_FOUND")
            if (row["effect"], row["shadow"]) != ("local", 0):
                raise StoreError("CONFLICT", "only a local action finishes here")
            saved_ref = json.loads(row["output_ref"]) if row["output_ref"] is not None else None
            if row["status"] == status:
                if saved_ref != output_ref:
                    raise StoreError("CONFLICT", "action already finished with another output")
                return self.get_action_invocation(invocation_id)
            allowed = ("queued", "running") if status == "unknown" else ("running",)
            if row["status"] not in allowed:
                raise StoreError("CONFLICT", f"only a {' or '.join(allowed)} action can become {status}")
            if output_ref is not None:
                self._check_content_ref(output_ref)
                self._conn.execute("UPDATE action_invocations SET output_ref=? WHERE id=?",
                                   (_json(output_ref), invocation_id))
            seq = self._conn.execute(
                "SELECT COALESCE(max(seq),0)+1 FROM action_gate_checks WHERE invocation_id=?", (invocation_id,)
            ).fetchone()[0]
            self._conn.execute("INSERT INTO action_gate_checks VALUES(?,?,NULL,'allow',0,NULL)",
                               (invocation_id, seq))
            self._conn.execute("UPDATE action_invocations SET status=? WHERE id=?", (status, invocation_id))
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
        result["output_ref"] = json.loads(result["output_ref"]) if result["output_ref"] is not None else None
        result["checks"] = [dict(check) for check in checks]
        return result

    def list_action_invocations(self, *, after=0, limit=50, event_id=None):
        """Action history in insertion order; caller performs principal authorization."""
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise StoreError("INVALID_REQUEST")
        with self._lock:
            rows = self._conn.execute(
                "SELECT rowid,* FROM action_invocations a WHERE rowid>? "
                "AND (? IS NULL OR EXISTS(SELECT 1 FROM event_links l WHERE l.action_id=a.id AND l.event_id=?)) "
                "ORDER BY rowid LIMIT ?", (after, event_id, event_id, limit + 1)).fetchall()
        items = []
        for row in rows[:limit]:
            target = {"kind": row["target_kind"]}
            if row["plugin_id"] is not None:
                target["plugin_id"] = row["plugin_id"]
            items.append({"id": row["id"], "target": target, "action": row["action"],
                          "arguments": json.loads(row["arguments"]), "effect": row["effect"],
                          "outcome": row["outcome"], "status": row["status"],
                          "shadow": bool(row["shadow"]), "executed": bool(row["executed"]),
                          "output_ref": json.loads(row["output_ref"]) if row["output_ref"] else None,
                          "decision_id": row["decision_id"], "created_at": row["created_at"]})
        return {"items": items, "next_after": rows[limit - 1]["rowid"] if len(rows) > limit else None}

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

    def require_forward(self, source, body_ref, *, bot_id, principal, target):
        if target["origin"] == "event":
            raise StoreError("FORBIDDEN", "不能向外部事件会话转发")
        target_bot = self.get_bot(target["bot_id"])["definition"]
        sender = self.get_bot(bot_id)["definition"]
        participants = (source["from"], source["to"])
        is_peer = bot_id in participants and target["bot_id"] in participants
        if (target["bot_id"] != bot_id and not is_peer
                and (sender.get("trust") != "owner" or target_bot.get("trust") != "owner")):
            raise StoreError("FORBIDDEN", "这个 bot 无权向目标会话转发")
        if target["state"] in ("ended", "unknown"):
            raise StoreError("CONFLICT", "目标会话已结束或状态不明，不能转发")
        for ref in (source["body_ref"], body_ref):
            digest = ref["sha256"]
            content = self._conn.execute(
                "SELECT path,created_by FROM content_objects WHERE sha256=?", (digest,)).fetchone()
            if not content or content["path"] != ref["path"]:
                raise StoreError("INVALID_REQUEST", "转发引用的正文不存在")
            if content["created_by"] in (bot_id, principal):
                continue
            if self._conn.execute(
                    "SELECT 1 FROM content_grants WHERE sha256=? AND principal=?", (digest, principal)).fetchone():
                continue
            if self._conn.execute(
                    "SELECT 1 FROM messages m WHERE json_extract(m.body_ref,'$.sha256')=? "
                    "AND (m.\"from\"=? OR (m.\"to\"=? AND EXISTS("
                    "SELECT 1 FROM session_messages sm JOIN sessions s ON s.id=sm.session_id "
                    "WHERE sm.mid=m.mid AND s.bot_id=?))) LIMIT 1", (digest, bot_id, bot_id, bot_id)).fetchone():
                continue
            raise StoreError("FORBIDDEN", "这个 bot 无权读取要转发的正文")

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

    def record_event(self, event_id, source, sender_id, raw_ref, dedupe_key, trust, *, received_at=None,
                     group_id=None, thread_id=None):
        if not isinstance(raw_ref, dict) or set(raw_ref) != {"path", "sha256"}:
            raise StoreError("INVALID_REQUEST", "invalid content reference")
        context = {k: v for k, v in (("group_id", group_id), ("thread_id", thread_id)) if v is not None}
        if any(not isinstance(v, str) or not 1 <= len(v) <= 256 for v in context.values()):
            raise StoreError("INVALID_REQUEST", "invalid source context")
        values = (event_id, source, sender_id, _json(raw_ref), dedupe_key, trust, received_at or _now())
        with self._write():
            old = self._conn.execute("SELECT * FROM events WHERE source=? AND dedupe_key=?", (source, dedupe_key)).fetchone()
            if old:
                if (old["sender_id"] != sender_id or old["trust"] != trust
                        or json.loads(old["raw_ref"])["sha256"] != raw_ref.get("sha256")
                        or {k: self.get_event(old["id"])[k] for k in ("group_id", "thread_id")
                            if k in self.get_event(old["id"])} != context):
                    raise StoreError("CONFLICT", "event dedupe key has different content")
                return self.get_event(old["id"])
            self._check_content_ref(raw_ref)
            self._conn.execute(
                "INSERT INTO events(id,source,sender_id,raw_ref,dedupe_key,trust,received_at,processing) VALUES(?,?,?,?,?,?,?,?)",
                (*values, _json({"stage": "received", "status": "pending"}))
            )
            if context:
                digest, _ = self._operation(event_id, "source_context", "context", context)
                self._remember_operation(event_id, "source_context", "context", digest, context)
            return self._emit_event(event_id)

    def get_event(self, event_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if not row:
                raise StoreError("NOT_FOUND")
            links = self._conn.execute("SELECT bot_id,session_id,message_id,action_id,decision_id FROM event_links WHERE event_id=? ORDER BY rowid", (event_id,)).fetchall()
            result = dict(row)
            context = self._conn.execute("SELECT response FROM event_operations WHERE event_id=? AND kind='source_context' AND operation_key='context'", (event_id,)).fetchone()
            if context:
                result.update(json.loads(context["response"]))
            result["raw_ref"] = json.loads(result["raw_ref"])
            result["triage"] = json.loads(result["triage"]) if result["triage"] else None
            if result["processing"] is None:
                del result["processing"]
            else:
                result["processing"] = json.loads(result["processing"])
            if links:
                result["links"] = [{k: v for k, v in dict(link).items() if v is not None} for link in links]
            return result

    def event_thread(self, event_id):
        key, started, _ = self.event_thread_origin(event_id)
        return key, started

    def event_thread_origin(self, event_id):
        """Resolve the service-authorized source tuple and its first receipt."""
        with self._lock:
            event = self.get_event(event_id)
            if "thread_id" not in event:
                return "event-" + event_id, event["received_at"], event_id
            group = event.get("group_id", "")
            key = "source-" + hashlib.sha256(_json([event["source"], group, event["thread_id"]]).encode()).hexdigest()
            first = self._conn.execute(
                "SELECT e.id,e.received_at FROM events e JOIN event_operations o ON o.event_id=e.id "
                "WHERE e.source=? AND o.kind='source_context' AND o.operation_key='context' "
                "AND json_extract(o.response,'$.thread_id')=? "
                "AND coalesce(json_extract(o.response,'$.group_id'),'')=? ORDER BY e.rowid LIMIT 1",
                (event["source"], event["thread_id"], group)).fetchone()
            return key, first["received_at"], first["id"]

    def _check_content_ref(self, ref):
        if not isinstance(ref, dict) or set(ref) != {"path", "sha256"}:
            raise StoreError("INVALID_REQUEST", "invalid content reference")
        row = self._conn.execute("SELECT path FROM content_objects WHERE sha256=?", (ref["sha256"],)).fetchone()
        if not row or row["path"] != ref["path"]:
            raise StoreError("INVALID_REQUEST", "unknown content reference")

    def _emit_event(self, event_id):
        event = self.get_event(event_id)
        self.append_stream_event("event.received", event)
        return event

    def _operation(self, event_id, kind, key, request):
        digest = hashlib.sha256(_json(request).encode("utf-8")).hexdigest()
        row = self._conn.execute("SELECT request_hash,response FROM event_operations WHERE event_id=? AND kind=? AND operation_key=?", (event_id, kind, key)).fetchone()
        if row:
            if row["request_hash"] != digest:
                raise StoreError("CONFLICT", "event operation key has different content")
            return digest, json.loads(row["response"])
        return digest, None

    def _remember_operation(self, event_id, kind, key, digest, result):
        self._conn.execute("INSERT INTO event_operations VALUES(?,?,?,?,?)", (event_id, kind, key, digest, _json(result)))

    def _add_event_link(self, event_id, link):
        fields = ("bot_id", "session_id", "message_id", "action_id", "decision_id")
        if not isinstance(link, dict) or not link or set(link) - set(fields) or any(not isinstance(v, str) or not v for v in link.values()):
            raise StoreError("INVALID_REQUEST", "invalid event link")
        if link.get("bot_id") and link.get("session_id"):
            if not self._conn.execute("SELECT 1 FROM sessions WHERE id=? AND bot_id=?", (link["session_id"], link["bot_id"])).fetchone():
                raise StoreError("CONFLICT", "session belongs to a different bot")
        if link.get("session_id") and link.get("message_id"):
            if not self._conn.execute("SELECT 1 FROM session_messages WHERE session_id=? AND mid=?", (link["session_id"], link["message_id"])).fetchone():
                raise StoreError("CONFLICT", "message belongs to a different session")
        digest = hashlib.sha256(_json(link).encode("utf-8")).hexdigest()
        self._conn.execute("INSERT OR IGNORE INTO event_links VALUES(?,?,?,?,?,?,?)", (event_id, digest, *(link.get(key) for key in fields)))

    def set_event_processing(self, event_id, processing, *, triage=_UNSET):
        if (not isinstance(processing, dict) or set(processing) - {"stage", "status", "reason"}
                or processing.get("stage") not in {"received", "triaged", "routed"}
                or processing.get("status") not in {"pending", "processing", "failed", "limited", "recovered"}
                or ("reason" in processing and (not isinstance(processing["reason"], str) or not processing["reason"]))):
            raise StoreError("INVALID_REQUEST", "invalid event processing state")
        if triage is not _UNSET and triage is not None:
            if (not isinstance(triage, dict) or set(triage) != {"category", "urgency", "summary"}
                    or triage["urgency"] not in {"low", "normal", "high"}
                    or any(not isinstance(triage[k], str) or not triage[k] for k in ("category", "summary"))):
                raise StoreError("INVALID_REQUEST", "invalid triage")
        with self._write():
            old = self.get_event(event_id)
            value = old["triage"] if triage is _UNSET else triage
            stages = {"received": 0, "triaged": 1, "routed": 2}
            if old.get("processing") and stages[processing["stage"]] < stages[old["processing"]["stage"]]:
                raise StoreError("CONFLICT", "event processing stage cannot move backwards")
            if old["triage"] is not None and value is None:
                raise StoreError("CONFLICT", "event triage cannot be erased")
            if old.get("processing") == processing and old["triage"] == value:
                return old
            self._conn.execute("UPDATE events SET processing=?,triage=? WHERE id=?", (_json(processing), _json(value) if value is not None else None, event_id))
            return self._emit_event(event_id)

    def route_event(self, event_id, route, *, links=(), processing=None):
        if route not in {"ignore", "list", "wake", "escalate"} or not isinstance(links, (list, tuple)):
            raise StoreError("INVALID_REQUEST")
        if processing is not None and (not isinstance(processing, dict) or processing.get("stage") != "routed"):
            raise StoreError("INVALID_REQUEST", "routing requires routed processing stage")
        if processing is None:
            processing = {"stage": "routed", "status": "pending"}
        request = {"route": route, "links": list(links), "processing": processing}
        with self._write():
            event = self.get_event(event_id)
            digest, prior = self._operation(event_id, "route", "route", request)
            if prior is not None:
                return self.get_event(event_id)
            if event["route"] is not None and event["route"] != route:
                raise StoreError("CONFLICT", "event already routed")
            for link in links:
                self._add_event_link(event_id, link)
            self._conn.execute("UPDATE events SET route=? WHERE id=?", (route, event_id))
            # set_event_processing publishes the fully updated row, even if the
            # processing value itself did not change.
            self.set_event_processing(event_id, processing)
            if event.get("processing") == processing:
                self._emit_event(event_id)
            result = self.get_event(event_id)
            self._remember_operation(event_id, "route", "route", digest, result)
            return result

    def link_event(self, event_id, link, *, link_key):
        """Add an independently produced association once, with its stream event."""
        if not isinstance(link_key, str) or not link_key:
            raise StoreError("INVALID_REQUEST")
        with self._write():
            self.get_event(event_id)
            digest, prior = self._operation(event_id, "link", link_key, link)
            if prior is not None:
                return self.get_event(event_id)
            self._add_event_link(event_id, link)
            result = self._emit_event(event_id)
            self._remember_operation(event_id, "link", link_key, digest, result)
            return result

    def list_events(self, *, after=0, limit=50, bot_id=None):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise StoreError("INVALID_REQUEST")
        with self._lock:
            rows = self._conn.execute("SELECT rowid,id FROM events e WHERE rowid>? AND (? IS NULL OR EXISTS(SELECT 1 FROM event_links l WHERE l.event_id=e.id AND l.bot_id=?)) ORDER BY rowid LIMIT ?", (after, bot_id, bot_id, limit + 1)).fetchall()
            return {"items": [self.get_event(row["id"]) for row in rows[:limit]], "next_after": rows[limit - 1]["rowid"] if len(rows) > limit else None}

    def event_snapshot(self):
        """Read all events and their stream watermark from one transaction."""
        with self._write():
            high = self.stream_high_watermark()
            ids = self._conn.execute("SELECT id FROM events ORDER BY rowid").fetchall()
            return {"epoch": self.epoch, "high_watermark": high, "events": [self.get_event(row["id"]) for row in ids]}

    def save_event_draft(self, event_id, invocation_id, principal, target, action, arguments, *, effect,
                         outcome, status, shadow, output_ref, decision_id=None, draft_key="default"):
        """Commit a draft, its first gate check and event links as one operation."""
        if not isinstance(draft_key, str) or not draft_key:
            raise StoreError("INVALID_REQUEST")
        request = {"principal": principal, "target": target, "action": action, "arguments": arguments,
                   "effect": effect, "outcome": outcome, "status": status, "shadow": shadow,
                   "output_ref": output_ref, "decision_id": decision_id}
        with self._write():
            self.get_event(event_id)
            digest, prior = self._operation(event_id, "draft", draft_key, request)
            if prior is not None:
                return self.get_action_invocation(prior["id"])
            self._check_content_ref(output_ref)
            result = self.create_action_invocation(invocation_id, principal, target, action, arguments, effect=effect,
                                                   outcome=outcome, status=status, shadow=shadow,
                                                   decision_id=decision_id, output_ref=output_ref)
            link = {"action_id": invocation_id}
            if decision_id is not None:
                link["decision_id"] = decision_id
            self._add_event_link(event_id, link)
            self._emit_event(event_id)
            self._remember_operation(event_id, "draft", draft_key, digest, {"id": invocation_id})
            return result

    def commit_event_quota(self, event_id, charge_id, charges):
        """Atomically admit all caller-resolved buckets or none; replay is stable."""
        fields = ("scope", "key", "metric", "period", "timezone", "window_start")
        if not isinstance(charge_id, str) or not charge_id or not isinstance(charges, list) or not charges:
            raise StoreError("INVALID_REQUEST")
        seen = set()
        for item in charges:
            if (not isinstance(item, dict) or set(item) != set(fields) | {"maximum", "amount"}
                    or any(not isinstance(item[key], str) or not item[key] for key in fields)
                    or type(item["maximum"]) is not int or item["maximum"] < 0
                    or type(item["amount"]) is not int or item["amount"] <= 0):
                raise StoreError("INVALID_REQUEST", "invalid quota charge")
            key = tuple(item[name] for name in fields)
            if key in seen:
                raise StoreError("INVALID_REQUEST", "duplicate quota bucket")
            seen.add(key)
        where = "scope=? AND key=? AND metric=? AND period=? AND timezone=? AND window_start=?"
        with self._write():
            event = self.get_event(event_id)
            digest, prior = self._operation(event_id, "quota", charge_id, charges)
            if prior is not None:
                return prior
            buckets = []
            for item in charges:
                key = tuple(item[name] for name in fields)
                self._conn.execute("INSERT OR IGNORE INTO limits VALUES(?,?,?,?,?,?,?,?,?)", (*key, item["maximum"], 0, 0))
                row = self._conn.execute("SELECT * FROM limits WHERE " + where, key).fetchone()
                if row is None:
                    raise StoreError("INVALID_REQUEST", "invalid quota bucket")
                if row["maximum"] != item["maximum"]:
                    raise StoreError("CONFLICT", "quota maximum differs from stored bucket")
                buckets.append((item, key, dict(row)))
            rejected = any(row["tripped"] or row["used"] + item["amount"] > row["maximum"] for item, _, row in buckets)
            for item, key, row in buckets:
                if not rejected:
                    self._conn.execute("UPDATE limits SET used=used+? WHERE " + where, (item["amount"], *key))
                elif not row["tripped"] and row["used"] + item["amount"] > row["maximum"]:
                    self._conn.execute("UPDATE limits SET tripped=1 WHERE " + where, key)
                    tripped = {**row, "tripped": True}
                    self.append_stream_event("limit.tripped", tripped)
            if rejected:
                processing = dict(event.get("processing", {"stage": "received"}))
                processing.update(status="limited", reason="quota limit reached")
                self.set_event_processing(event_id, processing)
            limits = []
            for _, key, _ in buckets:
                row = dict(self._conn.execute("SELECT * FROM limits WHERE " + where, key).fetchone())
                row["tripped"] = bool(row["tripped"])
                limits.append(row)
            result = {"accepted": not rejected, "limits": limits}
            self._remember_operation(event_id, "quota", charge_id, digest, result)
            return result

    def record_event_usage(self, event_id, execution_id, charges):
        """Record spent usage, including overage/unknowns; never authorize work.

        execution_id identifies one final report globally, not a retry or a
        cumulative usage sample. The caller binds it to its originating event.
        """
        fields = ("scope", "key", "metric", "period", "timezone", "window_start")
        if not isinstance(execution_id, str) or not execution_id or not isinstance(charges, list) or not charges:
            raise StoreError("INVALID_REQUEST")
        seen = set()
        for item in charges:
            if (not isinstance(item, dict) or set(item) != set(fields) | {"maximum", "amount"}
                    or any(not isinstance(item[key], str) or not item[key] for key in fields)
                    or type(item["maximum"]) is not int or not 0 <= item["maximum"] <= 2**63 - 1
                    or (item["amount"] is not None
                        and (type(item["amount"]) is not int or not 0 <= item["amount"] <= 2**63 - 1))):
                raise StoreError("INVALID_REQUEST", "invalid actual usage charge")
            key = tuple(item[name] for name in fields)
            if key in seen:
                raise StoreError("INVALID_REQUEST", "duplicate usage bucket")
            seen.add(key)
        where = "scope=? AND key=? AND metric=? AND period=? AND timezone=? AND window_start=?"
        with self._write():
            self.get_event(event_id)
            # A final execution cannot be charged again under a different event.
            owner = self._conn.execute("SELECT event_id FROM event_operations WHERE kind='usage' AND operation_key=?",
                                       (execution_id,)).fetchone()
            if owner and owner["event_id"] != event_id:
                raise StoreError("CONFLICT", "execution usage belongs to a different event")
            digest, prior = self._operation(event_id, "usage", execution_id, charges)
            if prior is not None:
                return prior
            limits = []
            for item in charges:
                key = tuple(item[name] for name in fields)
                self._conn.execute("INSERT OR IGNORE INTO limits VALUES(?,?,?,?,?,?,?,?,?)", (*key, item["maximum"], 0, 0))
                row = self._conn.execute("SELECT * FROM limits WHERE " + where, key).fetchone()
                if row is None:
                    raise StoreError("INVALID_REQUEST", "invalid usage bucket")
                # Usage already happened. A changed bucket maximum must not
                # prevent accounting; retain the stored maximum and trip rule.
                used = row["used"] if item["amount"] is None else row["used"] + item["amount"]
                if used > 2**63 - 1:
                    raise StoreError("INVALID_REQUEST", "usage total exceeds SQLite integer range")
                tripped = bool(row["tripped"] or used >= row["maximum"])
                self._conn.execute("UPDATE limits SET used=?,tripped=? WHERE " + where, (used, tripped, *key))
                limit = {**dict(row), "used": used, "tripped": tripped}
                if tripped and not row["tripped"]:
                    self.append_stream_event("limit.tripped", limit)
                limits.append(limit)
            result = {"execution_id": execution_id,
                      "charges": [{**item, "unknown": item["amount"] is None} for item in charges],
                      "limits": limits}
            self._remember_operation(event_id, "usage", execution_id, digest, result)
            return result

    def list_event_usage(self, event_id):
        """Read final reports, including explicit null amounts and unknown flags."""
        with self._lock:
            self.get_event(event_id)
            rows = self._conn.execute("SELECT response FROM event_operations WHERE event_id=? AND kind='usage' ORDER BY rowid",
                                      (event_id,)).fetchall()
            return [json.loads(row["response"]) for row in rows]

    def reserved_global_runs(self, timezone, window_start, *, except_event=None):
        """Count committed event starts in this bucket with no known run settlement yet."""
        with self._lock:
            return self._conn.execute(
                "SELECT count(DISTINCT t.id) FROM event_links l "
                "JOIN sessions s ON s.id=l.session_id AND s.origin='event' "
                "JOIN session_turns t ON t.session_id=s.id "
                "JOIN idempotency i ON i.path='/quota/start/' || l.event_id "
                "JOIN json_each(i.response, '$.snapshot') b "
                "WHERE i.principal='@anpai-quota' AND i.method='INTERNAL' AND i.key='start' "
                "AND l.message_id IS NOT NULL AND (? IS NULL OR l.event_id<>?) "
                "AND json_extract(b.value,'$.scope')='global' AND json_extract(b.value,'$.metric')='runs' "
                "AND json_extract(b.value,'$.timezone')=? AND json_extract(b.value,'$.window_start')=? "
                "AND NOT EXISTS (SELECT 1 FROM event_operations o, json_each(o.response, '$.charges') c "
                "WHERE o.event_id=l.event_id AND o.kind='usage' AND o.operation_key=t.id "
                "AND json_extract(c.value,'$.scope')='global' AND json_extract(c.value,'$.metric')='runs' "
                "AND json_type(c.value,'$.amount')='integer')",
                (except_event, except_event, timezone, window_start),
            ).fetchone()[0]

    def list_limits(self):
        with self._lock:
            result = [dict(row) for row in self._conn.execute("SELECT * FROM limits ORDER BY scope,key,metric,window_start")]
        for row in result:
            row["tripped"] = bool(row["tripped"])
        return result

    def configure_limits(self, limits):
        """Apply trusted startup maxima without clearing usage or latched trips."""
        with self._write():
            for (scope, metric), maximum in limits.items():
                if type(maximum) is not int or not 0 <= maximum <= 2**63 - 1:
                    raise StoreError("INVALID_REQUEST")
                self._conn.execute("UPDATE limits SET maximum=? WHERE scope=? AND metric=?",
                                   (maximum, scope, metric))

    def limits_reset_after_admission(self, event_id, keys):
        """Compare permanent receipts in the same ledger, including pre-upgrade receipts."""
        with self._lock:
            # SQLite serializes these writes. A successful replay may add another
            # receipt, so use the first successful admission's insertion order.
            admission = self._conn.execute(
                "SELECT min(rowid) FROM idempotency WHERE principal='@anpai-quota' AND method='INTERNAL' "
                "AND path=? AND json_extract(response,'$.quota.accepted')=1",
                ("/quota/route/" + event_id,)).fetchone()[0]
            if admission is None:
                return True
            resets = self._conn.execute(
                "SELECT json_extract(response,'$.scope'),json_extract(response,'$.key') FROM idempotency "
                "WHERE principal='@anpai-limits' AND method='INTERNAL' AND path='/limits/reset' AND rowid>?",
                (admission,))
            return any(tuple(reset) in keys for reset in resets)

    def reset_limits(self, scope, key, maximums, principal, *, clock_window=None,
                     unverified_window=False, reset_at=None):
        """Owner authorization belongs to the caller; reset and audit commit together.

        Tests may pass reset_at to timestamp the audit and its idempotency row.
        """
        with self._write():
            if self._conn.execute("SELECT 1 FROM events WHERE json_extract(processing,'$.reason')='USAGE_UNRECORDED' LIMIT 1").fetchone():
                raise StoreError("CONFLICT", "USAGE_UNRECORDED")
            unknown = self._conn.execute(
                "SELECT 1 FROM event_operations o,json_each(o.response,'$.charges') c "
                "WHERE o.kind='usage' AND json_extract(c.value,'$.amount') IS NULL "
                "AND json_extract(c.value,'$.scope')=? AND json_extract(c.value,'$.key')=? LIMIT 1",
                (scope, key)).fetchone()
            if unknown:
                raise StoreError("CONFLICT", "USAGE_UNRECORDED")
            before = [r for r in self.list_limits() if r["scope"] == scope and r["key"] == key]
            if not (unverified_window and before) and not any(r["tripped"] for r in before):
                raise StoreError("CONFLICT", "quota bucket is not tripped")
            for row in before:
                maximum = maximums[row["metric"]]
                if type(maximum) is not int or not 0 <= maximum <= 2**63 - 1:
                    raise StoreError("INVALID_REQUEST")
                self._conn.execute("UPDATE limits SET used=0,tripped=0,maximum=? WHERE scope=? AND key=? AND metric=?",
                                   (maximum, scope, key, row["metric"]))
            result = {"scope": scope, "key": key, "principal": principal, "reset_at": reset_at or _now(), "before": before,
                      "limits": [r for r in self.list_limits() if r["scope"] == scope and r["key"] == key]}
            result["through_operation"] = self._conn.execute(
                "SELECT coalesce(max(rowid),0) FROM event_operations").fetchone()[0]
            if clock_window:
                result["clock_window"] = clock_window
            self.execute_idempotent("@anpai-limits", "INTERNAL", "/limits/reset", secrets.token_hex(16),
                                    result, lambda: (200, result), expires_at=_FOREVER,
                                    created_at=reset_at)
            return result

    def admit_event_route(self, event_id, charge_id, charges, route, *, links=(), processing=None):
        """Admit the quota and record the corresponding route atomically."""
        with self._write():
            event = self.get_event(event_id)
            request = {"charges": charges, "route": route, "links": list(links), "processing": processing}
            attempt_digest, attempt = self._operation(event_id, "admission_attempt", charge_id, request)
            if attempt is not None:
                return attempt
            digest, prior = self._operation(event_id, "admission", "route", request)
            if prior is not None:
                return {"quota": prior["quota"], "event": self.get_event(event_id)}
            if event["route"] is not None:
                raise StoreError("CONFLICT", "event was already routed without this admission")
            if self._conn.execute("SELECT 1 FROM event_operations WHERE event_id=? AND kind='quota' AND operation_key=?", (event_id, charge_id)).fetchone():
                raise StoreError("CONFLICT", "quota was committed separately from routing")
            result = self.commit_event_quota(event_id, charge_id, charges)
            if result["accepted"]:
                event = self.route_event(event_id, route, links=links, processing=processing)
                self._remember_operation(event_id, "admission", "route", digest, {"quota": result})
            else:
                event = self.get_event(event_id)
            response = {"quota": result, "event": event}
            self._remember_operation(event_id, "admission_attempt", charge_id, attempt_digest, response)
            return response

    def set_plugin_runtime(self, plugin_id, state, *, reason=None):
        if state not in {"running", "disconnected", "crashed", "timed_out", "quarantined"} or (reason is not None and (not isinstance(reason, str) or not reason)):
            raise StoreError("INVALID_REQUEST")
        with self._write():
            self._conn.execute("INSERT INTO plugin_runtime VALUES(?,?,?) ON CONFLICT(plugin_id) DO UPDATE SET state=excluded.state,reason=excluded.reason", (plugin_id, state, reason))
            return self.get_plugin_runtime(plugin_id)

    @staticmethod
    def _plugin_permissions(permissions):
        if (not isinstance(permissions, (list, tuple))
                or any(not isinstance(item, str) or not item for item in permissions)):
            raise StoreError("INVALID_REQUEST", "invalid permissions")
        return sorted(set(permissions))

    def register_plugin(self, plugin_id, manifest_hash, *, enabled=True, declared_permissions=_UNSET):
        """Bind verified declarations to the unchanged, host-validated manifest hash."""
        if (not isinstance(plugin_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", plugin_id)
                or not isinstance(manifest_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", manifest_hash)
                or type(enabled) is not bool):
            raise StoreError("INVALID_REQUEST")
        declared = (_UNSET if declared_permissions is _UNSET
                    else self._plugin_permissions(declared_permissions))
        with self._write():
            inserted = self._conn.execute("INSERT OR IGNORE INTO plugins VALUES(?,?,?)", (plugin_id, manifest_hash, int(enabled))).rowcount == 1
            row = self._conn.execute("SELECT * FROM plugins WHERE id=?", (plugin_id,)).fetchone()
            if row["manifest_hash"] != manifest_hash or bool(row["enabled"]) != enabled:
                raise StoreError("CONFLICT", "plugin registration differs")
            self._conn.execute("INSERT OR IGNORE INTO plugin_access VALUES(?,NULL,1)", (plugin_id,))
            access = self.get_plugin_access(plugin_id)
            if declared is not _UNSET:
                if not set(access["grants"]).issubset(declared):
                    raise StoreError("CONFLICT", "existing grants exceed declared permissions")
                if access["declared_permissions"] is not None and access["declared_permissions"] != declared:
                    raise StoreError("CONFLICT", "manifest declarations differ")
                if access["declared_permissions"] is None:
                    self._conn.execute("UPDATE plugin_access SET declared_permissions=?,revision=revision+? WHERE plugin_id=?",
                                       (_json(declared), 0 if inserted else 1, plugin_id))
            return self.get_plugin_access(plugin_id)

    def upgrade_bundled_plugin(self, plugin_id, previous, current, permissions):
        """Update a verified built-in release without changing enablement or grants."""
        declared = self._plugin_permissions(permissions)
        with self._write():
            previous_access = self.get_plugin_access(plugin_id)
            if (previous_access["manifest_hash"] != previous
                    or not set(previous_access["grants"]).issubset(declared)):
                raise StoreError("CONFLICT", "plugin upgrade differs")
            self._conn.execute("UPDATE plugins SET manifest_hash=? WHERE id=?", (current, plugin_id))
            self._conn.execute(
                "UPDATE plugin_access SET declared_permissions=?,revision=revision+1 WHERE plugin_id=?",
                (_json(declared), plugin_id))

    def get_plugin_access(self, plugin_id):
        """Read manifest binding, enablement and grants from one SQLite snapshot."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT p.id,p.manifest_hash,p.enabled,a.declared_permissions,a.revision,g.permission "
                "FROM plugins p LEFT JOIN plugin_access a ON a.plugin_id=p.id "
                "LEFT JOIN grants g ON g.plugin_id=p.id WHERE p.id=? ORDER BY g.permission", (plugin_id,)).fetchall()
        if not rows:
            raise StoreError("NOT_FOUND")
        row = rows[0]
        return {"id": row["id"], "manifest_hash": row["manifest_hash"], "enabled": bool(row["enabled"]),
                "declared_permissions": json.loads(row["declared_permissions"]) if row["declared_permissions"] is not None else None,
                "grants": [item["permission"] for item in rows if item["permission"] is not None],
                "revision": row["revision"] if row["revision"] is not None else 1}

    def update_plugin_access(self, plugin_id, *, expected_revision, enabled=None, grants=None):
        """Compare-and-swap enablement and verified grants in one transaction."""
        if (type(expected_revision) is not int or expected_revision < 1
                or (enabled is not None and type(enabled) is not bool)
                or (enabled is None and grants is None)):
            raise StoreError("INVALID_REQUEST")
        requested = self._plugin_permissions(grants) if grants is not None else None
        with self._write():
            access = self.get_plugin_access(plugin_id)
            if access["revision"] != expected_revision:
                raise StoreError("CONFLICT", "plugin revision changed")
            effective = access["grants"] if requested is None else requested
            declared = access["declared_permissions"]
            if ((requested is not None or enabled is True) and effective
                    and (declared is None or not set(effective).issubset(declared))):
                raise StoreError("CONFLICT", "grants exceed declared permissions")
            self._conn.execute("INSERT OR IGNORE INTO plugin_access VALUES(?,NULL,1)", (plugin_id,))
            if enabled is not None:
                self._conn.execute("UPDATE plugins SET enabled=? WHERE id=?", (int(enabled), plugin_id))
            if requested is not None:
                self._conn.execute("DELETE FROM grants WHERE plugin_id=?", (plugin_id,))
                self._conn.executemany("INSERT INTO grants VALUES(?,?)", ((plugin_id, item) for item in requested))
            self._conn.execute("UPDATE plugin_access SET revision=revision+1 WHERE plugin_id=?", (plugin_id,))
            return self.get_plugin_access(plugin_id)

    def get_plugin_runtime(self, plugin_id):
        with self._lock:
            row = self._conn.execute("SELECT state,reason FROM plugin_runtime WHERE plugin_id=?", (plugin_id,)).fetchone()
        if row is None:
            raise StoreError("NOT_FOUND")
        return {key: value for key, value in dict(row).items() if value is not None}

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

    def _session_bot_definition(self, session, bot):
        bot_id, version = session["bot_id"], session["bot_version"]
        if version == bot["version"]:
            return bot["definition"]
        # Bot versions retain hashes; the HTTP write receipts retain the definitions.
        with self._lock:
            row = self._conn.execute(
                "SELECT response FROM idempotency WHERE "
                "((method='POST' AND path='/v1/bots') OR (method='PUT' AND path=?)) "
                "AND json_extract(response,'$.id')=? AND json_extract(response,'$.version')=?",
                (f"/v1/bots/{bot_id}", bot_id, version)).fetchone()
            if row:
                return json.loads(row["response"])
            # The first-start supervisor has no HTTP write receipt.
            if version == 1:
                digest = hashlib.sha256(_json(_DEFAULT_SUPERVISOR_V1).encode("utf-8")).hexdigest()
                if self.get_bot(bot_id, version)["content_hash"] == digest:
                    return _DEFAULT_SUPERVISOR_V1
        return {}

    def require_resume_executor(self, session, executor):
        # The creation event freezes the request; runs.model may later be the actual model.
        with self._lock:
            mismatch = self._conn.execute(
                "SELECT 1 FROM runs r WHERE r.session_id=? AND NOT EXISTS "
                "(SELECT 1 FROM lifecycle_events e WHERE e.kind='run.created' "
                "AND json_extract(e.data,'$.id')=r.id AND json_extract(e.data,'$.model')=? "
                "AND json_extract(e.data,'$.effort')=?) LIMIT 1",
                (session['id'], executor['model'], executor['effort'])).fetchone()
        if mismatch:
            raise StoreError('CONFLICT', '会话实际使用的配置与账面版本不一致，请新建会话')

    def require_task_supervisor(self, task, principal):
        if principal == "local":
            return
        if isinstance(principal, str) and principal.startswith("session:"):
            session = self.get_session(principal.removeprefix("session:"))
            if (session["bot_id"] == task["owner_bot"] and session["origin"] != "event"
                    and session["state"] not in ("unknown", "ended")):
                bot = self.get_bot(session["bot_id"])
                if all(definition.get("type") in SUPERVISOR_TYPES and definition.get("trust") == "owner"
                       for definition in (bot["definition"], self._session_bot_definition(session, bot))):
                    return
        raise StoreError("FORBIDDEN", "只有这件活的主管或 owner 能派活、改活")

    def require_dispatch_executor(self, bot_id, session=None):
        bot = self.get_bot(bot_id)
        if bot["definition"].get("type") in SUPERVISOR_TYPES:
            raise StoreError("FORBIDDEN", "主管 bot 不能被选作执行者")
        if session:
            locked = self._session_bot_definition(session, bot)
            if locked.get("type") in SUPERVISOR_TYPES:
                raise StoreError("FORBIDDEN", "主管会话不能被选作执行者")
            if session["bot_version"] != bot["version"] and not locked.get("type"):
                raise StoreError("FORBIDDEN", "无法确认旧会话的执行者角色")

    def update_task(self, task_id, patch, expected_revision, *, principal="local"):
        with self._write():
            old = self.get_task(task_id)
            self.require_task_supervisor(old, principal)
            if old["revision"] != expected_revision:
                raise StoreError("CONFLICT")
            if old["graph_ref"] is not None and "state" in patch:
                raise StoreError("GRAPH_OWNED")
            evidence = patch.get("evidence", old["evidence"])
            state = patch.get("state", old["state"])
            if state == "dropped" and self._conn.execute(
                "SELECT 1 FROM runs WHERE task_id=? AND status NOT IN ('done','failed') LIMIT 1",
                (task_id,),
            ).fetchone():
                raise StoreError("TURN_STOP_UNCONFIRMED", "这件活仍在执行或状态未知，请先停止并确认停稳。")
            # A successful non-terminal update advances the concurrency token. Completion
            # keeps it only if the reviewed evidence is unchanged, so its pass remains valid.
            bump = state != "done" or evidence != old["evidence"]
            # Dispatch uses ordinary work sessions. Claude's enforced tool policy
            # is only used for external event turns, which cannot execute a Run.
            if state == "done" and old["state"] != "done":
                review = self._conn.execute(
                    "SELECT verdict,run_watermark,notes_ref FROM reviews WHERE task_id=? AND revision=? "
                    "ORDER BY rowid DESC LIMIT 1", (task_id, old["revision"] + int(bump))).fetchone()
                if review and review["verdict"] == "pass":
                    try:
                        self._check_review_content([json.loads(review["notes_ref"]), *evidence])
                    except StoreError:
                        raise StoreError("REVIEW_REQUIRED", "验收说明或产物不存在或已损坏，请重新验收") from None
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

    def _check_task_run_available(self, task_id):
        if self._conn.execute(
            "SELECT 1 FROM runs WHERE task_id=? AND status NOT IN ('done','failed') LIMIT 1", (task_id,),
        ).fetchone():
            raise StoreError("CONFLICT", "TASK_RUN_ACTIVE：这件活仍在执行或状态未知，请先停止或处理后再派。")

    def create_run(self, run_id, data, *, status="queued", principal="local",
                   workspace=None, workdirs=None, tracked_clis=()):
        with self._write():
            task = self.get_task(data["task_id"])
            self.require_task_supervisor(task, principal)
            session = self.get_session(data["session_id"])
            self._check_task_run_available(task["id"])
            if task["change"]:
                occupied = self._conn.execute(
                    "SELECT s.id,s.cli,s.workdir FROM runs r JOIN tasks t ON t.id=r.task_id "
                    "JOIN sessions s ON s.id=r.session_id WHERE r.task_id!=? AND t.change=1 "
                    "AND r.status NOT IN ('done','failed')", (task["id"],),
                ).fetchall()
                try:
                    root = Path(workspace or self.path.parent.parent / "workspace").resolve()
                    paths = workdirs or {}

                    def actual_dir(item):
                        if item["id"] in paths:
                            path = Path(paths[item["id"]])
                            resolved = path.resolve(strict=True)
                            if not path.is_absolute() or path != resolved or not resolved.is_dir():
                                raise ValueError("session workdir changed")
                            return resolved
                        if item["cli"] in tracked_clis:
                            raise ValueError("session workdir unavailable")
                        path = (root / item["workdir"]).resolve(strict=True)
                        if not path.is_dir():
                            raise ValueError("session workdir unavailable")
                        return path

                    def identities(path):
                        info = (part.stat() for part in (path, *path.parents))
                        return [(item.st_dev, item.st_ino) for item in info]

                    current = identities(actual_dir(session))
                    for other in occupied:
                        previous = identities(actual_dir(other))
                        if current[0] in previous or previous[0] in current:
                            raise StoreError("CONFLICT", "WORKDIR_BUSY：工作目录与另一件未停稳的改动任务重叠，请先停止或处理。")
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    raise StoreError("CONFLICT", "WORKDIR_UNCONFIRMED：无法确认工作目录，请先检查路径。") from exc
            if (session["bot_id"] != data["executor"] or session["bot_version"] != data["bot_version"]
                    or session["state"] in ("ended", "unknown") or task["revision"] != data["task_revision"]):
                raise StoreError("CONFLICT")
            self.require_dispatch_executor(data["executor"], session)
            self._conn.execute(
                "INSERT INTO runs(id,task_id,executor,model,effort,status,tokens_in,tokens_out,out_dir,verdict,"
                "session_id,bot_version,task_revision) VALUES(?,?,?,?,?,?,NULL,NULL,?,'pending',?,?,?)",
                (run_id, data["task_id"], data["executor"], data["model"], data["effort"], status,
                 "runs/" + run_id, data["session_id"], data["bot_version"], data["task_revision"]))
            if task["state"] == "new" and task["graph_ref"] is None:
                self._conn.execute("UPDATE tasks SET state='running' WHERE id=?", (task["id"],))
                task = self.get_task(task["id"])
                self._task_lifecycle("task.updated", task)
            run = self.get_run(run_id)
            if 'dispatch_context' in data:
                run['dispatch_context'] = data['dispatch_context']
            self._task_lifecycle("run.created", run)
            if status == "running":
                self._task_lifecycle("run.started", run)
            self.append_stream_event("task.updated", task)
            return run

    def confirmed_dispatch_failure(self, run_id):
        """Return this Run's terminal failure code only while retry is still safe."""
        with self._write():
            run = self._conn.execute(
                "SELECT r.rowid AS position,r.task_id,r.status,t.state FROM runs r "
                "LEFT JOIN session_turns t ON t.id=r.id WHERE r.id=?", (run_id,),
            ).fetchone()
            if not run or run["status"] != "failed" or run["state"] != "failed":
                return None
            if self._conn.execute(
                "SELECT 1 FROM runs r LEFT JOIN session_turns t ON t.id=r.id "
                "WHERE r.task_id=? AND (r.rowid>? OR r.status='unknown' "
                "OR t.state IN ('cancel_pending','interrupted','unknown') "
                "OR EXISTS(SELECT 1 FROM turn_stop_evidence e WHERE e.turn_id=r.id)) LIMIT 1",
                (run["task_id"], run["position"]),
            ).fetchone():
                return None
            if self._conn.execute(
                "SELECT 1 FROM messages WHERE thread=? AND kind='handoff' LIMIT 1", (run["task_id"],),
            ).fetchone():
                return None
            event = self._conn.execute(
                "SELECT kind,payload FROM turn_events WHERE turn_id=? AND late=0 ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if not event or event["kind"] != "error":
                return None
            payload = json.loads(event["payload"])
            if not isinstance(payload, dict):
                return None
            return str(payload.get("code") or payload.get("reason") or "").upper() or None

    def reported_run_model(self, run_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT json_extract(payload,'$.model') AS model FROM turn_events "
                "WHERE turn_id=? AND late=0 AND kind IN ('done','error') "
                "AND json_type(payload,'$.model')='text' AND length(json_extract(payload,'$.model'))>0 "
                "ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
        return row['model'] if row else None

    def transition_run(self, run_id, status, *, tokens_in=_UNSET, tokens_out=_UNSET, out_dir=None, verdict=None,
                       model=None):
        """Record a verified execution transition. Unknown is never automatically retried."""
        with self._write():
            old = self.get_run(run_id)
            if old["status"] in ("done", "failed") and status == old["status"] and all((
                    tokens_in is _UNSET or tokens_in == old["tokens_in"],
                    tokens_out is _UNSET or tokens_out == old["tokens_out"],
                    out_dir is None or out_dir == old["out_dir"],
                    verdict is None or verdict == old["verdict"],
                    model is None or model == old["model"])):
                return old
            self._conn.execute("UPDATE runs SET status=?,model=?,tokens_in=?,tokens_out=?,out_dir=?,verdict=? WHERE id=?",
                               (status, model if model is not None else old["model"],
                                old["tokens_in"] if tokens_in is _UNSET else tokens_in,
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
                    if status == "done":
                        self._close_read_only_task(run["task_id"])
            return run

    def _close_read_only_task(self, task_id):
        """Close a finished read-only task when no other unsettled Run remains."""
        task = self.get_task(task_id)
        if task["change"] or task["graph_ref"] is not None or task["state"] not in ("running", "waiting"):
            return
        if self._conn.execute(
            "SELECT 1 FROM runs WHERE task_id=? AND status IN ('queued','running','unknown') LIMIT 1",
            (task_id,),
        ).fetchone():
            return
        review = self._conn.execute(
            "SELECT verdict,notes_ref FROM reviews WHERE task_id=? AND revision=? "
            "ORDER BY rowid DESC LIMIT 1", (task_id, task["revision"]),
        ).fetchone()
        if review and review["verdict"] == "pass":
            try:
                self._check_review_content([json.loads(review["notes_ref"]), *task["evidence"]])
            except StoreError:
                return
        self._conn.execute("UPDATE tasks SET state='done' WHERE id=?", (task_id,))
        updated = self.get_task(task_id)
        self._task_lifecycle("task.updated", updated)
        self.append_stream_event("task.updated", updated)

    def get_review(self, review_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        result = dict(row)
        result["notes_ref"] = json.loads(result["notes_ref"])
        return result

    def _check_review_content(self, refs):
        # Validate exactly what the content reader can open, within this transaction.
        from core.intake.content import ContentFiles
        for ref in refs:
            try:
                self._check_content_ref(ref)
                directory = self.path.parent / 'content' / ref['sha256'][:2]
                if not directory.is_dir():
                    raise StoreError('CONFLICT')
                ContentFiles(self.path.parent).read(ref)
            except (StoreError, OSError, TypeError, KeyError):
                raise StoreError('CONFLICT', '验收说明或产物不存在、已损坏或无法读取') from None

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
            self._check_review_content([data["notes_ref"], *task["evidence"]])
            review = self.get_review(review_id)
            # The frozen stream schema has no review event; this invalidates task views.
            self.append_stream_event("task.updated", task)
            return review

    def get_task_projection(self, task_id):
        return self.graph_projection.read(task_id)

    def append_stream_event(self, event_type, data):
        with self._write():
            cursor = self._conn.execute(
                "INSERT INTO stream_events(epoch,type,data,created_at) VALUES(?,?,?,?)", (self.epoch, event_type, _json(data), _now())
            )
            self._conn.execute(
                "INSERT INTO stream_retention VALUES(?,0,?) ON CONFLICT(epoch) DO UPDATE SET high=excluded.high",
                (self.epoch, cursor.lastrowid),
            )
            if event_type == "panel.updated" and isinstance(data, dict) and isinstance(data.get("plugin_id"), str) and isinstance(data.get("panel"), dict) and isinstance(data["panel"].get("id"), str):
                self._conn.execute("INSERT OR REPLACE INTO stream_panels VALUES(?,?,?,?)",
                                   (self.epoch, data["plugin_id"], data["panel"]["id"], _json(data)))
            self.prune_stream_events()
            return {"seq": cursor.lastrowid, "epoch": self.epoch, "type": event_type, "data": data}

    def prune_stream_events(self):
        """Keep at most the configured count and seven days, recording the floor."""
        with self._write():
            cutoff = self._conn.execute(
                "SELECT seq FROM stream_events WHERE epoch=? ORDER BY seq DESC LIMIT 1 OFFSET ?",
                (self.epoch, self.stream_max_events - 1),
            ).fetchone()
            count_floor = self._conn.execute(
                "SELECT max(seq) FROM stream_events WHERE epoch=? AND seq<?", (self.epoch, cutoff[0])
            ).fetchone()[0] if cutoff else None
            expiry = (_parse_time(_now()) - timedelta(days=7)).isoformat().replace('+00:00', 'Z')
            first_fresh = self._conn.execute(
                "SELECT seq FROM stream_events WHERE epoch=? AND julianday(created_at)>=julianday(?) ORDER BY seq LIMIT 1",
                (self.epoch, expiry),
            ).fetchone()
            if first_fresh:
                age_floor = self._conn.execute(
                    "SELECT max(seq) FROM stream_events WHERE epoch=? AND seq<?", (self.epoch, first_fresh[0])
                ).fetchone()[0]
            else:
                age_floor = self._conn.execute(
                    "SELECT max(seq) FROM stream_events WHERE epoch=?", (self.epoch,)
                ).fetchone()[0]
            last = max(count_floor or 0, age_floor or 0)
            if not last:
                return 0
            deleted = self._conn.execute(
                "DELETE FROM stream_events WHERE epoch=? AND seq<=?", (self.epoch, last)
            ).rowcount
            self._conn.execute(
                "UPDATE stream_retention SET floor=max(floor,?) WHERE epoch=?", (last, self.epoch),
            )
            return deleted

    def stream_high_watermark(self):
        with self._lock:
            row = self._conn.execute("SELECT high FROM stream_retention WHERE epoch=?", (self.epoch,)).fetchone()
            return row[0] if row else 0

    def stream_panel(self, plugin_id, panel_id):
        with self._lock:
            row = self._conn.execute("SELECT data FROM stream_panels WHERE epoch=? AND plugin_id=? AND panel_id=?",
                                     (self.epoch, plugin_id, panel_id)).fetchone()
            return json.loads(row[0])["panel"] if row else None

    def stream_events(self, *, after=0, limit=50, epoch=None):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise StoreError("INVALID_REQUEST")
        epoch = epoch or self.epoch
        if epoch != self.epoch:
            raise StoreError("CURSOR_EXPIRED")
        error = None
        rows = []
        with self._write():
            self.prune_stream_events()
            maximum = self.stream_high_watermark()
            if after > maximum:
                error = StoreError("INVALID_REQUEST", "future cursor")
            else:
                floor = self._conn.execute("SELECT floor FROM stream_retention WHERE epoch=?", (epoch,)).fetchone()
                if floor is not None and after < floor[0]:
                    error = StoreError("CURSOR_EXPIRED")
                else:
                    rows = self._conn.execute(
                        "SELECT * FROM stream_events WHERE epoch=? AND seq>? ORDER BY seq LIMIT ?", (epoch, after, limit + 1)
                    ).fetchall()
        # A failed read must not roll back time-based cleanup performed above.
        if error is not None:
            raise error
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

    def _remember_lease_expiry(self, lease_id, observed_at):
        self.execute_idempotent(*_LEASE_EXPIRY, lease_id, {}, lambda: (200, {}),
                                created_at=observed_at, expires_at=_FOREVER)

    def _lease_expired(self, lease, now):
        if self._conn.execute(
            "SELECT 1 FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?",
            (*_LEASE_EXPIRY, lease["lease_id"]),
        ).fetchone():
            return True
        if _parse_time(lease["expires_at"]) > _parse_time(now):
            return False
        key = lease["resource_id"], lease["lease_id"], lease["expires_at"]
        self._observed_expiries[key] = now
        self._remember_lease_expiry(lease["lease_id"], now)
        return True

    def check_lease_available(self, resource_id, holder):
        """Apply the same reclaim checks before acquiring or replacing a session."""
        with self._write():
            if not self._conn.execute("SELECT 1 FROM input_resources WHERE id=?", (resource_id,)).fetchone():
                raise StoreError("NOT_FOUND")
            previous = self._conn.execute("SELECT * FROM input_leases WHERE resource_id=?", (resource_id,)).fetchone()
            if previous:
                if not self._lease_expired(previous, _now()):
                    raise StoreError("CONFLICT", "resource already leased")
                if previous["holder"] == "terminal":
                    raise TerminalLeaseUnconfirmed()
                if holder == "terminal" and self._conn.execute(
                    "SELECT 1 FROM session_turns t JOIN session_input_resources s ON s.session_id=t.session_id "
                    "WHERE s.resource_id=? AND t.state IN ('running','cancel_pending') LIMIT 1", (resource_id,)
                ).fetchone():
                    raise StoreError("CONFLICT", "terminal takeover requires the running turn to stop")
            return bool(previous)

    def acquire_lease(self, resource_id, principal, holder, expires_at):
        with self._write():
            resource = self._conn.execute("SELECT generation FROM input_resources WHERE id=?", (resource_id,)).fetchone()
            if not resource:
                raise StoreError("NOT_FOUND")
            if self.check_lease_available(resource_id, holder):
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
            if self._lease_expired(lease, now or _now()):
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
        with self._write():
            row = self._conn.execute(
                "SELECT r.id resource_id,r.generation resource_generation,l.* FROM session_input_resources sr JOIN input_resources r ON r.id=sr.resource_id LEFT JOIN input_leases l ON l.resource_id=r.id WHERE sr.session_id=?",
                (session_id,),
            ).fetchone()
            if not row:
                raise StoreError("NOT_FOUND")
            expired = row["lease_id"] is None or self._lease_expired(row, now or _now())
        owned = (row["lease_id"] is not None and row["lease_id"] == lease_id and row["generation"] == generation
                 and (principal is None or row["principal"] == principal))
        return {
            "resource_id": row["resource_id"],
            "generation": row["resource_generation"],
            "can_write": bool(owned and not expired),
            "lease_id": row["lease_id"] if owned else None,
            "holder": row["holder"] if owned else None,
            "expires_at": row["expires_at"] if owned else None,
        }
