"""M5 storage over the existing v3 ledger; `Store` attaches it as `store.m5`.

Additive only (`m5.sql`): the ledger keeps `user_version` 3, so a build without
M5 still opens it. Lines, distributions, knowledge candidates and workspace
checks reuse their v1 tables. Request validation and the action gate stay with
the callers; this module persists and enforces what SQLite can check.

- `consume_event` commits its claim before any effect runs, so a replay never
  repeats an effect; the effect runs without the store lock. A claim left
  `processing` by a crash becomes `unknown` on recovery and is refused until
  the caller passes `recover=True`.
- `record_workspace_check` keeps one check per workspace and event key;
  `create_candidate` dedupes by business key.
- `ensure_workspace_project` gives a workspace its default project once and
  moves that workspace's projectless Decisions to it; `assign_decision_project`
  sets a new workspace-level Decision's project.
- A candidate is `accepted` only through a Decision a human answered with its
  approve option.
"""
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from .sqlite import StoreError, _json, _now

# As the Graph plugin's project ids: what every view accepts as `project`.
PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_LINE_FIELDS = ("id", "name", "lead_bot", "handbook_dir", "schedule", "inputs", "trust")
_CANDIDATE_FIELDS = ("task_id", "line_id", "target", "content_ref", "dedupe_key", "origin_trust")
_CHECK = """SELECT c.id,c.passed,c.issues,d.path,d.event_key,d.decision_id
    FROM workspace_checks c JOIN m5_workspace_check_details d ON d.check_id=c.id"""


def _check_project(project):
    if not isinstance(project, str) or not PROJECT_ID.fullmatch(project):
        raise StoreError("INVALID_REQUEST", "project id")


def _decode(row, *json_fields):
    if row is None:
        return None
    result = dict(row)
    for field in json_fields:
        result[field] = json.loads(result[field])
    for flag in ("enabled", "passed"):
        if flag in result:
            result[flag] = bool(result[flag])
    return result


class M5Ledger:
    def __init__(self, store):
        self.store = store
        self.db = store._conn
        script = Path(__file__).with_name("m5.sql").read_text(encoding="utf-8")
        with store._write():
            statement = ""
            for line in script.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    self.db.execute(statement)
                    statement = ""

    def create_line(self, line):
        with self.store._write():
            self.db.execute("INSERT INTO lines VALUES(?,?,?,?,?,?,?)",
                            (*[line[field] for field in _LINE_FIELDS[:5]], _json(line["inputs"]), line["trust"]))
        return self.get_line(line["id"])

    def get_line(self, line_id):
        with self.store._lock:
            row = self.db.execute("SELECT * FROM lines WHERE id=?", (line_id,)).fetchone()
        if row is None:
            raise StoreError("NOT_FOUND")
        return _decode(row, "inputs")

    def list_lines(self):
        with self.store._lock:
            rows = self.db.execute("SELECT * FROM lines ORDER BY rowid").fetchall()
        return [_decode(row, "inputs") for row in rows]

    def create_distribution(self, item):
        with self.store._write():
            self.store._check_content_ref(item["source"])
            self.db.execute("INSERT INTO distributions(id,kind,source,targets,enabled,last_hash) VALUES(?,?,?,?,?,NULL)",
                            (item["id"], item["kind"], _json(item["source"]), _json(item["targets"]), int(item["enabled"])))
        return self.get_distribution(item["id"])

    def get_distribution(self, item_id):
        with self.store._lock:
            row = self.db.execute("SELECT * FROM distributions WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise StoreError("NOT_FOUND")
        return _decode(row, "source", "targets")

    def list_distributions(self):
        with self.store._lock:
            rows = self.db.execute("SELECT * FROM distributions ORDER BY rowid").fetchall()
        return [_decode(row, "source", "targets") for row in rows]

    def set_distribution_enabled(self, item_id, enabled):
        """Disabling drops the success hash: a disabled item never reports one."""
        with self.store._write():
            self.get_distribution(item_id)
            self.db.execute("UPDATE distributions SET enabled=?,last_hash=CASE WHEN ? THEN last_hash END WHERE id=?",
                            (int(enabled), int(enabled), item_id))
            return self.get_distribution(item_id)

    def set_distribution_hash(self, item_id, content_hash):
        """Record the hash of the last successful sync; None clears it."""
        with self.store._write():
            if content_hash is not None and not self.get_distribution(item_id)["enabled"]:
                raise StoreError("CONFLICT", "disabled distribution cannot record a success hash")
            self.db.execute("UPDATE distributions SET last_hash=? WHERE id=?", (content_hash, item_id))
            return self.get_distribution(item_id)

    def create_candidate(self, candidate):
        """Return the candidate for this dedupe key, whatever its state.

        The same key with other content is a conflict, so a replay keeps the
        first ID and origin trust."""
        values = {field: candidate.get(field) for field in _CANDIDATE_FIELDS}
        with self.store._write():
            row = self.db.execute("SELECT * FROM knowledge_candidates WHERE dedupe_key=?", (candidate["dedupe_key"],)).fetchone()
            if row is not None:
                old = _decode(row, "content_ref")
                if any(old[field] != values[field] for field in _CANDIDATE_FIELDS):
                    raise StoreError("CONFLICT", "candidate dedupe key has different content")
                return old
            self.store._check_content_ref(candidate["content_ref"])
            self.db.execute("""INSERT INTO knowledge_candidates
                (id,task_id,line_id,target,content_ref,dedupe_key,origin_trust,state) VALUES(?,?,?,?,?,?,?,'proposed')""",
                (candidate["id"], candidate["task_id"], candidate.get("line_id"), candidate["target"],
                 _json(candidate["content_ref"]), candidate["dedupe_key"], candidate["origin_trust"]))
            return self.get_candidate(candidate["id"])

    def get_candidate(self, candidate_id):
        with self.store._lock:
            row = self.db.execute("SELECT * FROM knowledge_candidates WHERE id=?", (candidate_id,)).fetchone()
        if row is None:
            raise StoreError("NOT_FOUND")
        return _decode(row, "content_ref")

    def list_candidates(self, state=None):
        with self.store._lock:
            rows = self.db.execute("SELECT * FROM knowledge_candidates WHERE (? IS NULL OR state=?) ORDER BY rowid",
                                   (state, state)).fetchall()
        return [_decode(row, "content_ref") for row in rows]

    def _proposal(self, candidate_id):
        return self.db.execute("""SELECT p.*,c.state,c.origin_trust,c.content_ref AS source
            FROM m5_candidate_proposals p JOIN knowledge_candidates c ON c.id=p.candidate_id
            WHERE p.candidate_id=?""", (candidate_id,)).fetchone()

    def proposal(self, candidate_id):
        """The bundled diff and the Decision that decides it."""
        with self.store._lock:
            row = self._proposal(candidate_id)
        if row is None:
            raise StoreError("NOT_FOUND")
        return _decode(row, "source")

    def bundle_candidate(self, candidate_id, decision_id, path, diff):
        """Attach the reviewed diff and its Decision; the same bundle again is a no-op."""
        with self.store._write():
            existing = _decode(self._proposal(candidate_id), "source")
            if existing is not None:
                if (existing["decision_id"], existing["path"], existing["diff"]) != (decision_id, path, diff):
                    raise StoreError("CONFLICT", "candidate already has a different proposal")
                return existing
            if self.get_candidate(candidate_id)["state"] != "proposed":
                raise StoreError("CONFLICT", "only a proposed candidate can be bundled")
            self.store.get_decision(decision_id)
            self.db.execute("INSERT INTO m5_candidate_proposals VALUES(?,?,?,?,?)",
                            (candidate_id, decision_id, path, diff, hashlib.sha256(diff.encode()).hexdigest()))
            self.db.execute("UPDATE knowledge_candidates SET state='bundled' WHERE id=?", (candidate_id,))
            return self.proposal(candidate_id)

    def transition_candidate(self, candidate_id, state):
        """Move a bundled candidate to accepted or rejected.

        Acceptance requires the proposal's Decision to be answered by a human
        with its approve option (the `human_answer` trigger keeps the proof).
        Re-checking the action gate before the write stays with the caller."""
        if state not in ("accepted", "rejected"):
            raise StoreError("INVALID_REQUEST")
        with self.store._write():
            current = self.get_candidate(candidate_id)
            if current["state"] == state:
                return current
            if current["state"] != "bundled":
                raise StoreError("CONFLICT", f"only a bundled candidate can become {state}")
            if state == "accepted":
                decision = self.store.get_decision(self.proposal(candidate_id)["decision_id"])
                if (decision["state"] not in ("answered", "executed")
                        or decision["answer"] != decision["action_approve_option"]):
                    raise StoreError("HUMAN_PROOF_REQUIRED", "candidate acceptance needs its Decision approved by a human")
            self.db.execute("UPDATE knowledge_candidates SET state=? WHERE id=?", (state, candidate_id))
            return self.get_candidate(candidate_id)

    def record_workspace_check(self, check_id, path, passed, issues, *, event_key=None, decision_id=None):
        """Insert one check result.

        The same (path, event key) with the same result returns the existing
        check, so a re-delivered daily check adds no row; with another result it
        is a conflict."""
        digest = hashlib.sha256(_json((path, passed, issues, decision_id)).encode()).hexdigest()
        with self.store._write():
            row = None if event_key is None else self.db.execute(
                "SELECT check_id,request_hash FROM m5_workspace_check_details WHERE path=? AND event_key=?",
                (path, event_key)).fetchone()
            if row is not None:
                if row["request_hash"] != digest:
                    raise StoreError("CONFLICT", "workspace check for this event has a different result")
                return self.get_workspace_check(row["check_id"])
            self.db.execute("INSERT INTO workspace_checks VALUES(?,?,?)", (check_id, int(passed), _json(issues)))
            self.db.execute("INSERT INTO m5_workspace_check_details VALUES(?,?,?,?,?)",
                            (check_id, path, event_key, decision_id, digest))
            return self.get_workspace_check(check_id)

    def get_workspace_check(self, check_id):
        with self.store._lock:
            row = self.db.execute(_CHECK + " WHERE c.id=?", (check_id,)).fetchone()
        if row is None:
            raise StoreError("NOT_FOUND")
        return _decode(row, "issues")

    def list_workspace_checks(self, *, path=None, event_key=None):
        with self.store._lock:
            rows = self.db.execute(_CHECK + " WHERE (? IS NULL OR d.path=?) AND (? IS NULL OR d.event_key=?) ORDER BY c.rowid",
                                   (path, path, event_key, event_key)).fetchall()
        return [_decode(row, "issues") for row in rows]

    def workspace_project(self, path):
        """The default project of the workspace at `path`; None until one is assigned."""
        with self.store._lock:
            row = self.db.execute("SELECT project FROM m5_workspace_projects WHERE path=?", (path,)).fetchone()
        return None if row is None else row["project"]

    def ensure_workspace_project(self, path, project):
        """Return the workspace's default project, storing `project` when it has none.

        A workspace keeps its first project. That first assignment also moves
        the workspace's older projectless Decisions to it: the ones its check
        records name. Other Decisions keep no project."""
        if not isinstance(path, str) or not path or "\0" in path:
            raise StoreError("INVALID_REQUEST", "workspace path")
        _check_project(project)
        with self.store._write():
            stored = self.workspace_project(path)
            if stored is not None:
                return stored
            self.db.execute("INSERT INTO m5_workspace_projects VALUES(?,?,?)", (path, project, _now()))
            self.db.execute("""INSERT OR IGNORE INTO m5_decision_projects(decision_id,project)
                SELECT c.decision_id,? FROM m5_workspace_check_details c
                  JOIN decisions d ON d.id=c.decision_id
                 WHERE c.path=? AND json_extract(d.action,'$.arguments.project') IS NULL""", (project, path))
            return project

    def list_workspace_projects(self, *, path=None):
        """Default projects in assignment order, optionally one workspace's."""
        with self.store._lock:
            rows = self.db.execute("SELECT path,project,assigned_at FROM m5_workspace_projects "
                                   "WHERE (? IS NULL OR path=?) ORDER BY rowid", (path, path)).fetchall()
        return [dict(row) for row in rows]

    def assign_decision_project(self, decision_id, project):
        """Set the only project of a workspace-level Decision, in the Decision's own transaction."""
        _check_project(project)
        with self.store._write():
            self.store.get_decision(decision_id)
            self.db.execute("INSERT INTO m5_decision_projects VALUES(?,?)", (decision_id, project))

    def consume_event(self, consumer, event_id, request, operation, *, recover=False):
        """Run `operation` at most once for this consumer, event and request.

        The claim is committed before `operation`. `operation` runs outside
        any transaction and without the store lock, so other requests proceed
        while it runs, and a replay never repeats an effect: a replay returns
        the recorded response. If `operation` raises, or a crash leaves the
        claim `processing`, the outcome is `unknown` and refused until the
        caller has checked the effects and passes `recover=True`."""
        digest = hashlib.sha256(_json(request).encode()).hexdigest()
        key = (consumer, event_id)
        with self.store._lock:
            if self.db.in_transaction:
                raise StoreError("CONFLICT", "event consumption cannot be nested in a transaction")
            with self.store._write():
                self.store.get_event(event_id)
                row = self.db.execute("SELECT state,request_hash,response FROM m5_event_consumptions "
                                      "WHERE consumer=? AND event_id=?", key).fetchone()
                if row is not None:
                    if row["request_hash"] != digest:
                        raise StoreError("CONFLICT", "event was already consumed with a different request")
                    if row["state"] == "done":
                        return json.loads(row["response"])
                    if row["state"] != "unknown" or not recover:
                        raise StoreError("CONFLICT", "interrupted event consumption requires explicit recovery")
                    self.db.execute("UPDATE m5_event_consumptions SET state='processing' WHERE consumer=? AND event_id=?", key)
                else:
                    self.db.execute("INSERT INTO m5_event_consumptions VALUES(?,?,?,'processing',NULL)", (*key, digest))
        try:
            encoded = _json(operation())
        except BaseException:
            with self.store._write():
                self.db.execute("UPDATE m5_event_consumptions SET state='unknown' "
                                "WHERE consumer=? AND event_id=? AND state='processing'", key)
            raise
        with self.store._write():
            done = self.db.execute("UPDATE m5_event_consumptions SET state='done',response=? "
                                   "WHERE consumer=? AND event_id=? AND state='processing'", (encoded, *key))
            if done.rowcount != 1:
                raise StoreError("CONFLICT", "event consumption was interrupted during execution")
        return json.loads(encoded)

    @staticmethod
    def _consumption(row):
        result = dict(row)
        result["response"] = None if result["response"] is None else json.loads(result["response"])
        return result

    def consumption(self, consumer, event_id):
        """The consumption record with its decoded response, or None."""
        with self.store._lock:
            row = self.db.execute("SELECT * FROM m5_event_consumptions WHERE consumer=? AND event_id=?",
                                  (consumer, event_id)).fetchone()
        return None if row is None else self._consumption(row)

    def list_consumptions(self, *, consumer=None, state=None):
        """Consumption records in claim order, optionally one consumer and one state.

        Startup recovery leaves interrupted claims `unknown`; this is how an
        operator finds them before deciding to pass `recover=True`."""
        with self.store._lock:
            rows = self.db.execute("SELECT * FROM m5_event_consumptions "
                                   "WHERE (? IS NULL OR consumer=?) AND (? IS NULL OR state=?) ORDER BY rowid",
                                   (consumer, consumer, state, state)).fetchall()
        return [self._consumption(row) for row in rows]

    def recover(self):
        """Called by `Store.recover_interrupted`: a claim still processing has an unknown outcome."""
        with self.store._write():
            return self.db.execute("UPDATE m5_event_consumptions SET state='unknown' WHERE state='processing'").rowcount
