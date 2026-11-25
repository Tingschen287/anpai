"""Host-owned Graph bindings, immutable observations, and local application."""
import json


STATES = {
    "planned": "new", "ready": "new", "running": "running",
    "submitted": "waiting", "rework": "waiting", "blocked": "waiting", "failed": "waiting",
    "accepted": "done", "superseded": "dropped",
}
MAX_REVISION = (1 << 63) - 1


class GraphProjection:
    def __init__(self, store):
        self.store = store
        self.db = store._conn

    def bindings(self, plugin_id):
        """Register existing and new Graph Tasks through the trusted built-in adapter."""
        with self.store._write():
            self.db.execute(
                "INSERT INTO projection_owners(task_id,plugin_id) "
                "SELECT id,? FROM tasks t WHERE graph_ref IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM projection_owners o WHERE o.task_id=t.id)", (plugin_id,))
            return {row["id"]: json.loads(row["graph_ref"]) for row in self.db.execute(
                "SELECT t.id,t.graph_ref FROM projection_owners o JOIN tasks t ON t.id=o.task_id "
                "WHERE o.plugin_id=? ORDER BY t.id", (plugin_id,))}

    def latest(self, task_id):
        row = self.db.execute(
            "SELECT o.*, EXISTS(SELECT 1 FROM task_projection_applications a "
            "WHERE a.task_id=o.task_id AND a.source_revision=o.source_revision) AS applied "
            "FROM task_projection_observations o WHERE o.task_id=? ORDER BY o.source_revision DESC LIMIT 1",
            (task_id,)).fetchone()
        if row is None:
            return None
        return {**dict(row), "source_ref": json.loads(row["source_ref"]), "applied": bool(row["applied"])}

    def confirmed(self, plugin_id, bindings):
        """Latest durable observations for the owner's current bindings."""
        found = self.db.execute(
            "SELECT o.*, EXISTS(SELECT 1 FROM task_projection_applications a "
            "WHERE a.task_id=o.task_id AND a.source_revision=o.source_revision) AS applied "
            "FROM task_projection_observations o JOIN projection_owners p ON p.task_id=o.task_id "
            "WHERE o.plugin_id=? AND p.plugin_id=? AND o.source_revision="
            "(SELECT max(n.source_revision) FROM task_projection_observations n WHERE n.task_id=o.task_id)",
            (plugin_id, plugin_id))
        result = {}
        for row in found:
            ref = json.loads(row["source_ref"])
            if bindings.get(row["task_id"]) != ref:
                continue
            params = {key: row[key] for key in ("task_id", "source_revision", "source_state", "state")}
            params["source_ref"] = ref
            result[row["task_id"]] = (params, bool(row["applied"]))
        return result

    def observe(self, plugin_id, params):
        """Join the caller's transaction containing the live connection/grant check."""
        from .sqlite import StoreError, _json

        task_id = params["task_id"]
        task = self.store.get_task(task_id)
        owner = self.db.execute("SELECT plugin_id FROM projection_owners WHERE task_id=?", (task_id,)).fetchone()
        if not owner or owner["plugin_id"] != plugin_id or task["graph_ref"] != params["source_ref"]:
            raise StoreError("FORBIDDEN")
        revision = params["source_revision"]
        if revision > MAX_REVISION or STATES.get(params["source_state"]) != params["state"]:
            raise StoreError("INVALID_REQUEST")
        latest = self.latest(task_id)
        if latest and revision <= latest["source_revision"]:
            if any(latest[key] != value for key, value in params.items()):
                raise StoreError("CONFLICT")
            return
        self.db.execute(
            "INSERT INTO task_projection_observations"
            "(task_id,plugin_id,source_ref,source_revision,source_state,state) VALUES(?,?,?,?,?,?)",
            (task_id, plugin_id, _json(params["source_ref"]), revision, params["source_state"], params["state"]))

    def closure_blocked(self, task, state):
        """Review evidence and the Run set must still match at application time."""
        from .sqlite import StoreError

        if state not in ("done", "dropped") or state == task["state"]:
            return False
        watermark, open_run = self.db.execute(
            "SELECT COALESCE(max(rowid),0),COALESCE(max(status NOT IN ('done','failed')),0) "
            "FROM runs WHERE task_id=?", (task["id"],)).fetchone()
        if open_run or state == "dropped":
            return bool(open_run)
        review = self.db.execute(
            "SELECT r.*, NOT EXISTS (SELECT 1 FROM runs WHERE task_id=r.task_id AND executor=r.reviewer_bot) "
            "AS independent FROM reviews r WHERE task_id=? AND revision=? ORDER BY rowid DESC LIMIT 1",
            (task["id"], task["revision"] + int(task["state"] == "dropped"))).fetchone()
        if (not review or review["verdict"] != "pass" or review["reviewer_bot"] == task["owner_bot"]
                or not review["independent"] or review["run_watermark"] != watermark):
            return True
        try:
            self.store._check_review_content([json.loads(review["notes_ref"]), *task["evidence"]])
        except StoreError:
            return True
        return False

    def apply(self, task_id, revision):
        """Apply via the frozen SQL trigger and enqueue notifications atomically."""
        from .sqlite import StoreError

        latest = self.latest(task_id)
        if not latest or latest["source_revision"] != revision:
            raise StoreError("CONFLICT")
        if latest["applied"]:
            return True, None
        task = self.store.get_task(task_id)
        if self.closure_blocked(task, latest["state"]):
            return False, None
        self.db.execute("INSERT INTO task_projection_applications VALUES(?,?)", (task_id, revision))
        updated = self.store.get_task(task_id)
        self.store._task_lifecycle("task.updated", updated)
        self.store.append_stream_event("task.updated", updated)
        return True, updated

    def read(self, task_id):
        from .sqlite import StoreError

        with self.store._lock:
            task = self.store.get_task(task_id)
            observation = self.latest(task_id)
            if observation is None:
                raise StoreError("NOT_FOUND")
            applied = observation["applied"]
            if not applied and observation["state"] not in ("done", "dropped"):
                # A nonterminal observation cannot be blocked by the Review gate.
                raise StoreError("CONFLICT")
            # The only contracted pending reason is REVIEW_REQUIRED. Keep the
            # saved terminal observation readable while it awaits host retry.
            return {**observation, "blocked_reason": None if applied else "REVIEW_REQUIRED"}
