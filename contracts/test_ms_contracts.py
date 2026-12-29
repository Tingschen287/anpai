"""MS projections and rules, tested separately from the frozen A2 examples."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from openapi_spec_validator import validate
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from core.api.events import APIError
from core.api.service import (
    BINDING_PATHS, DISPATCH_PATHS, INBOX_PATHS, OWNER_REVIEW_PATHS, RUN_RESOLUTION_PATHS, SCORECARD_PATHS,
    SUPERVISOR_PATHS,
)
from core.backend.registry import Backend
from core.backend.sessions import Connector, issue_identity, save_text
from core.identity.proofs import ProofAuthority, ProofError
from core.store import Store
from core.store.binding import BindingLedger
from core.store.dispatch import DispatchLedger
from core.store.inbox import InboxLedger
from core.store.owner_reviews import OwnerReviewLedger
from core.store.run_resolution import RunResolutionLedger
from core.store.run_stop import RunStopLedger


ROOT = Path(__file__).resolve().parent
API_PATH = ROOT / "ms.openapi.json"
API = json.loads(API_PATH.read_text())
LEGACY_PATH = ROOT / "openapi.json"
LEGACY = json.loads(LEGACY_PATH.read_text())
PROOF_SCHEMA = json.loads((ROOT / "ms-human-proof.schema.json").read_text())
REGISTRY = Registry().with_resources(
    (path.as_uri(), Resource(schema, DRAFT202012))
    for path, schema in ((API_PATH, API), (LEGACY_PATH, LEGACY))
)
VALIDATOR = Draft202012Validator({}, registry=REGISTRY, format_checker=FormatChecker())
PROOF_VALIDATOR = Draft202012Validator(PROOF_SCHEMA, format_checker=FormatChecker())
NOW = "2026-11-20T00:00:00Z"


def validator(name):
    ref = f"{API_PATH.as_uri()}#/components/schemas/{name}"
    return VALIDATOR.evolve(schema={"$ref": ref})


def legacy(name):
    return VALIDATOR.evolve(schema={"$ref": f"{LEGACY_PATH.as_uri()}#/components/schemas/{name}"})


class MSContractTests(unittest.TestCase):
    def test_openapi_and_proof_schema_compile(self):
        # The OpenAPI validator loses the base URI in nested schemas. Validate a
        # bundled copy here and exercise the original relative refs via REGISTRY.
        schemas = API["components"]["schemas"]
        legacy_schemas = LEGACY["components"]["schemas"]
        self.assertTrue(schemas.keys().isdisjoint(legacy_schemas))
        bundle = json.loads(API_PATH.read_text().replace(
            '"openapi.json#/components/schemas/', '"#/components/schemas/'
        ))
        bundle["components"]["schemas"].update(legacy_schemas)
        validate(bundle)
        for name, schema in API["components"]["schemas"].items():
            with self.subTest(name=name):
                Draft202012Validator.check_schema(schema)
        Draft202012Validator.check_schema(PROOF_SCHEMA)

    def test_ms_operations_match_runtime_routes(self):
        live_paths = {
            **INBOX_PATHS, **DISPATCH_PATHS, **SUPERVISOR_PATHS,
            **SCORECARD_PATHS, **RUN_RESOLUTION_PATHS, **BINDING_PATHS, **OWNER_REVIEW_PATHS,
        }
        expected = {
            (path, method, op["operationId"])
            for path, methods in live_paths.items()
            for method, op in methods.items()
            if op["operationId"] != "reject_thread_binding_write"
        }
        documented = {
            (path, method, op["operationId"])
            for path, item in API["paths"].items()
            for method, op in item.items()
            if method != "parameters"
        }
        self.assertEqual(documented, expected)
        self.assertTrue(API["paths"].keys().isdisjoint(LEGACY["paths"].keys()))

    def test_required_runtime_headers_and_bodies(self):
        for live_paths in (INBOX_PATHS, DISPATCH_PATHS, SUPERVISOR_PATHS,
                           SCORECARD_PATHS, RUN_RESOLUTION_PATHS, BINDING_PATHS, OWNER_REVIEW_PATHS):
            for path, methods in live_paths.items():
                for method, runtime in methods.items():
                    if runtime["operationId"] == "reject_thread_binding_write":
                        continue
                    with self.subTest(path=path, method=method):
                        contract = API["paths"][path][method]
                        required = {p["name"] for p in contract.get("parameters", []) if p.get("required")}
                        self.assertTrue(required.issuperset(
                            p["name"] for p in runtime.get("parameters", []) if p.get("required")
                        ))
                        self.assertEqual(contract.get("requestBody", {}).get("required", False),
                                         runtime.get("requestBody", {}).get("required", False))

    def test_http_errors_keep_legacy_envelope_and_scope(self):
        error = validator("MSHttpError")
        for code in ("FORBIDDEN", "HUMAN_PROOF_REQUIRED", "TURN_STOP_UNCONFIRMED",
                     "IDEMPOTENCY_CONFLICT", "INTERNAL_ERROR"):
            error.validate({"error": {"code": code, "message": "Example", "request_id": "req"}})
        self.assertFalse(error.is_valid({"error": {"code": "NO_ELIGIBLE_EXECUTOR",
                                                 "message": "Example", "request_id": "req"}}))

    def test_new_proof_purposes_and_replies(self):
        common = {"request_id": "2" * 32}
        inputs = (
            {"type": "issue_inbox_resume", "bot_id": "bot", "recovery_id": "r", "service_generation": "g"},
            {"type": "issue_run_interrupt", "run_id": "run", "turn_id": "run"},
            {"type": "issue_run_resolution", "run_id": "run", "view_id": "a" * 64,
             "choice": "keep_unknown", "note": "Check evidence"},
        )
        for request in inputs:
            with self.subTest(purpose=request["type"]):
                PROOF_VALIDATOR.validate(common | request)
                self.assertFalse(PROOF_VALIDATOR.is_valid(common | request | {"principal": "self-asserted"}))
                dropped = common | request
                del dropped[next(key for key in request if key != "type")]
                self.assertFalse(PROOF_VALIDATOR.is_valid(dropped))
        PROOF_VALIDATOR.validate(common | {"type": "issued", "proof": "0" * 64, "expires_at": NOW})
        PROOF_VALIDATOR.validate(common | {"type": "error", "code": "FORBIDDEN"})

    def test_owner_review_purpose_input_and_record_shapes(self):
        common = {"request_id": "2" * 32}
        request = common | {"type": "issue_owner_review", "task_id": "task", "revision": 1,
                            "verdict": "rework", "reason": "缺一份核对记录", "run_watermark": 3}
        PROOF_VALIDATOR.validate(request)
        for bad in (request | {"verdict": "pass"}, request | {"reviewer": "owner"},
                    request | {"task_id": "task/../other"}, request | {"run_watermark": -1},
                    {k: v for k, v in request.items() if k != "reason"},
                    {k: v for k, v in request.items() if k != "run_watermark"}):
            with self.subTest(bad=bad):
                self.assertFalse(PROOF_VALIDATOR.is_valid(bad))

        body = {"revision": 1, "verdict": "accept", "proof": "0" * 64, "run_watermark": 3}
        schema = validator("OwnerReviewInput")
        schema.validate(body)
        schema.validate(body | {"reason": "可以"})
        schema.validate(body | {"verdict": "rework", "reason": "重做"})
        for bad in ({"revision": 1, "verdict": "rework", "proof": "0" * 64, "run_watermark": 3},
                    body | {"verdict": "rework", "reason": "   "},
                    body | {"verdict": "fail"}, body | {"reviewer": "owner"}, body | {"proof": "0" * 63},
                    body | {"revision": 0}, body | {"run_watermark": -1},
                    {k: v for k, v in body.items() if k != "run_watermark"},
                    {"verdict": "accept", "proof": "0" * 64, "run_watermark": 3}):
            with self.subTest(bad=bad):
                self.assertFalse(schema.is_valid(bad))

        record = {"id": "r", "task_id": "task", "revision": 1, "verdict": "accept", "reason": "",
                  "reviewer": "owner", "decided_by": "local", "decided_at": NOW, "run_watermark": 3}
        owner = validator("OwnerReview")
        owner.validate(record)
        for bad in (record | {"reviewer": "reviewer-bot"}, record | {"reviewer_bot": "reviewer"},
                    record | {"verdict": "pass"}, record | {"id": ""}, record | {"run_watermark": -1}):
            with self.subTest(bad=bad):
                self.assertFalse(owner.is_valid(bad))
        page = validator("OwnerReviewPage")
        page.validate({"items": [record], "next_after": None, "awaiting": True, "run_watermark": 3})
        for bad in ({"items": [record | {"reviewer": "bot"}], "next_after": None, "awaiting": True,
                     "run_watermark": 3},
                    {"items": [record], "next_after": None, "awaiting": True},
                    {"items": [record], "next_after": None, "run_watermark": 3},
                    {"items": [record], "next_after": None, "awaiting": "yes", "run_watermark": 3},
                    {"items": [record], "next_after": None, "awaiting": True, "run_watermark": -1}):
            with self.subTest(bad=bad):
                self.assertFalse(page.is_valid(bad))

    def test_signed_write_inputs_reject_draft_or_mismatched_shapes(self):
        cases = (
            ("InboxResumeInput", {"recovery_id": "r", "confirm": True}, {"confirm": False}),
            ("RunInterruptInput", {"turn_id": "run"}, {"lease_id": "caller-controlled"}),
            ("RunResolutionInput", {"view_id": "a" * 64, "choice": "failed", "note": "Evidence", "confirm": True},
             {"note": "   "}),
        )
        for name, body, incorrect in cases:
            with self.subTest(name=name):
                schema = validator(name)
                self.assertFalse(schema.is_valid(body))
                request = body | {"proof": "0" * 64}
                schema.validate(request)
                self.assertFalse(schema.is_valid(request | incorrect))

    def test_ascii_resolution_note_is_bounded_in_both_schemas(self):
        common = {"view_id": "a" * 64, "choice": "keep_unknown"}
        bridge = common | {"type": "issue_run_resolution", "request_id": "2" * 32, "run_id": "run"}
        write = common | {"confirm": True, "proof": "0" * 64}
        for schema, request in ((PROOF_VALIDATOR, bridge), (validator("RunResolutionInput"), write)):
            with self.subTest(fields=tuple(request)):
                schema.validate(request | {"note": "a" * 4096})
                self.assertFalse(schema.is_valid(request | {"note": "a" * 4097}))

    def test_dispatch_report_and_rule_shapes(self):
        validator("DispatchInput").validate({"task_revision": 1, "role": "lookup"})
        self.assertFalse(validator("DispatchInput").is_valid(
            {"task_revision": 1, "role": "lookup", "executor": "caller-supplied"}
        ))
        report = {"id": "block", "task_id": "task", "task_revision": 1, "role": "lookup", "stage": "selection",
                  "reason_code": "NO_ELIGIBLE_EXECUTOR", "summary": "No candidate", "next_action": "Review rules",
                  "evidence_refs": [], "created_at": NOW, "request_id": "request"}
        validator("DispatchBlock").validate(report)
        self.assertFalse(validator("DispatchBlock").is_valid(report | {"stage": "execution", "run_id": "run"}))
        rule = {"id": "example", "since": "2026-11-01", "owner_quote": "Prefer a worker",
                "roles": ["lookup"], "prefer": ["worker"]}
        settings = {"roles": {"lookup": {"primary": ["worker"]}}, "rules": [rule]}
        validator("DispatchRulesInput").validate(settings)
        validator("DispatchRules").validate(settings | {"revision": 1})
        self.assertFalse(validator("DispatchRulesInput").is_valid(settings | {"revision": 1}))

    def test_supervisor_tool_shape_excludes_wait_and_untyped_execution(self):
        tool = validator("SupervisorToolInput")
        tool.validate({"tool": "status"})
        tool.validate({"tool": "dispatch", "task_id": "task", "input": {"task_revision": 1, "role": "code"}})
        tool.validate({"tool": "task_close", "task_id": "task", "input": {"task_revision": 1, "state": "done"}})
        tool.validate({"tool": "task_close", "task_id": "task", "input": {"task_revision": 1, "state": "dropped"}})
        tool.validate({"tool": "read_file", "input": {"path": "notes.md"}})
        tool.validate({"tool": "list_dir", "input": {}})
        for request in ({"tool": "wait"}, {"tool": "shell", "input": {}}, {"tool": "status", "input": {}},
                        {"tool": "read_file", "input": {}}, {"tool": "list_dir", "input": {"recursive": True}},
                        {"tool": "dispatch", "input": {"task_revision": 1, "role": "code"}},
                        {"tool": "task_close", "input": {"task_revision": 1, "state": "done"}},
                        {"tool": "task_close", "task_id": "task",
                         "input": {"task_revision": 1, "state": "running"}},
                        {"tool": "task_close", "task_id": "task",
                         "input": {"task_revision": 1, "state": "done", "evidence": []}}):
            with self.subTest(tool=request["tool"]):
                self.assertFalse(tool.is_valid(request))

    def test_supervisor_status_extends_status_only_for_the_typed_tool(self):
        status = next(f["response"] for f in json.loads((ROOT / "http.fixtures.json").read_text())
                      if f["method"] == "get" and f["path"] == "/v1/status")
        typed = validator("SupervisorStatus")
        run = {"task_id": "task", "task_title": "Example", "task_state": "running", "run_id": "run",
               "executor_bot_id": "worker", "executor_name": "Worker", "status": "running", "verdict": "pending",
               "session_id": "worker-session"}
        full = status | {"supervisor_bot_id": "a" * 32, "session_id": "session", "dispatch_roles": ["code", "lookup"],
                         "active_runs": [run]}
        typed.validate(full)
        typed.validate(full | {"active_runs": [run | {"session_id": None}]})
        typed.validate(full | {"active_runs": [run] * 20})
        for bad in (status, full | {"definition": {}}, full | {"dispatch_roles": ["not a role"]},
                    full | {"dispatch_roles": ["code", "code"]}, full | {"supervisor_bot_id": ""},
                    {key: value for key, value in full.items() if key != "active_runs"},
                    full | {"active_runs": [run] * 21}, full | {"active_runs": [run | {"model": "extra"}]},
                    full | {"active_runs": [run | {"task_title": "长" * 121}]},
                    full | {"active_runs": [run | {"session_id": 0}]}):
            with self.subTest(bad=bad):
                self.assertFalse(typed.is_valid(bad))
        for field in run:
            with self.subTest(missing=field):
                self.assertFalse(typed.is_valid(full | {"active_runs": [{k: v for k, v in run.items() if k != field}]}))
        response_schema = API["paths"]["/v1/supervisor/tools"]["post"]["responses"]["200"]["content"][
            "application/json"]["schema"]
        self.assertEqual(response_schema["oneOf"], [
            {"$ref": "#/components/schemas/SupervisorStatus"},
            {"$ref": "openapi.json#/components/schemas/WorkspaceReadResult"},
            {"$ref": "openapi.json#/components/schemas/WorkspaceListResult"},
        ])
        # GET /v1/status keeps both published shapes, closed as before; the typed fields stay out of it.
        public = LEGACY["paths"]["/v1/status"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        public = Draft202012Validator(public | {"components": LEGACY["components"]}, format_checker=FormatChecker())
        public.validate(status)
        brief = {"service": "anpai", "contract_version": "1.0.0-draft.1", "session_id": "s", "state": "idle"}
        public.validate(brief)
        self.assertFalse(public.is_valid(full))
        self.assertFalse(public.is_valid(status | {"supervisor_bot_id": "a" * 32}))
        self.assertFalse(public.is_valid(status | {"active_runs": []}))
        self.assertFalse(public.is_valid(brief | {"active_runs": []}))

    def test_supervisor_tool_schemas_match_the_contract_inputs(self):
        from core.connectors._supervisor_tools import COMMANDS, _problem, input_schema
        aligned = {"task": (LEGACY, "TaskInput"), "ask": (LEGACY, "DecisionInput"),
                   "task_close": (API, "TaskCloseInput"),
                   "run": (LEGACY, "RunInput"), "dispatch": (API, "DispatchInput"),
                   "read_file": (LEGACY, "WorkspaceReadInput"), "list_dir": (LEGACY, "WorkspaceListInput")}
        self.assertEqual(list(COMMANDS), ["status", "ask", "task", "task_close", "dispatch", "run",
                                          "read_file", "list_dir"])
        self.assertEqual(input_schema("status")["properties"], {})
        good = {"task": {"title": "t", "owner_bot": "a" * 32, "change": True},
                "ask": {"context": "q", "options": ["a", "b"], "recommend": "a"},
                "task_close": {"task_revision": 1, "state": "done"},
                "read_file": {"path": "notes.md", "start_line": 1, "end_line": 2},
                "list_dir": {},
                "dispatch": {"task_revision": 1, "role": "code"},
                "run": {"task_id": "t", "executor": "e", "model": "m", "effort": "low", "session_id": "s",
                        "bot_version": 1, "task_revision": 1}}
        bad = {"task": [{"title": "t", "owner_bot": "a" * 32, "change": "合并"},
                        {"title": "t", "owner_bot": "a" * 32}, {"title": "t", "owner_bot": 1, "change": True},
                        {"title": "t", "owner_bot": "a" * 32, "change": True, "executor": "e"}],
               "ask": [{"context": "q", "options": [], "recommend": "a"}, {"context": "", "options": ["a"], "recommend": "a"},
                       {"context": "q", "options": ["a", ""], "recommend": "a"}, {"context": "q", "options": "a", "recommend": "a"}],
               "task_close": [{"state": "done"}, {"task_revision": "1", "state": "done"},
                              {"task_revision": 0, "state": "done"}, {"task_revision": 1},
                              {"task_revision": 1, "state": "running"},
                              {"task_revision": 1, "state": "done", "evidence": []},
                              {"task_revision": True, "state": "done"}],
               "read_file": [{}, {"path": ""}, {"path": "a" * 513}, {"path": "a", "start_line": 0},
                             {"path": "a", "end_line": False}],
               "list_dir": [{"path": 1}, {"path": "a" * 513}, {"recursive": True}],
               "dispatch": [{"role": "code"}, {"task_revision": "1", "role": "code"}, {"task_revision": 0, "role": "code"},
                            {"task_revision": 1, "role": "bad role"}, {"task_revision": 1, "role": "code", "executor": "e"}],
               "run": [{"task_id": "t", "executor": "e", "model": "m", "effort": "low", "session_id": "s", "bot_version": "1",
                        "task_revision": 1},
                       {"task_id": "t", "executor": "e", "model": "m", "effort": "low", "session_id": "s", "bot_version": 1},
                       {"task_id": "t", "executor": "e", "model": "m", "effort": "low", "session_id": "s",
                        "bot_version": 1, "task_revision": True}]}
        for tool, (document, name) in aligned.items():
            with self.subTest(tool=tool):
                schema = input_schema(tool)
                Draft202012Validator.check_schema(schema)
                inner, component = schema["properties"]["input"], document["components"]["schemas"][name]
                self.assertEqual(sorted(inner["properties"]), sorted(component["properties"]))
                self.assertEqual(sorted(inner["required"]), sorted(component["required"]))
                self.assertIs(inner["additionalProperties"], False)
                self.assertIs(schema["additionalProperties"], False)
                needs_task = tool in ("dispatch", "task_close")
                self.assertEqual(sorted(schema["required"]), sorted(["input"] + (["task_id"] if needs_task else [])))
                contract = Draft202012Validator({"$ref": f"#/components/schemas/{name}", "components": document["components"]},
                                                format_checker=FormatChecker())
                adapter = Draft202012Validator(schema)
                arguments = {"input": good[tool]} | ({"task_id": "task"} if needs_task else {})
                self.assertIsNone(_problem(schema, arguments, tool))
                self.assertTrue(adapter.is_valid(arguments))
                self.assertTrue(contract.is_valid(good[tool]))
                for body in bad[tool]:
                    self.assertIsNotNone(_problem(schema, {"input": body}, tool), body)
                    self.assertFalse(adapter.is_valid({"input": body}), body)
                    self.assertFalse(contract.is_valid(body), body)
        # The types the model must get right are spelled out, not left to guess.
        task = input_schema("task")["properties"]["input"]["properties"]
        self.assertEqual([task[key]["type"] for key in ("title", "owner_bot", "change")], ["string", "string", "boolean"])
        dispatch = input_schema("dispatch")["properties"]["input"]["properties"]
        self.assertEqual((dispatch["task_revision"]["type"], dispatch["role"]["type"]), ("integer", "string"))
        close = input_schema("task_close")["properties"]["input"]["properties"]
        self.assertEqual((close["task_revision"]["type"], close["state"]["type"]), ("integer", "string"))
        self.assertEqual(close["state"]["enum"], ["done", "dropped"])
        run = input_schema("run")["properties"]["input"]["properties"]
        self.assertEqual([run[key]["type"] for key in ("bot_version", "task_revision")], ["integer", "integer"])

    def test_thread_binding_uses_task_and_server_managed_fields(self):
        binding = {"id": "binding", "source": "fixture", "group_id": "group", "thread_id": "thread",
                   "source_plugin_id": "plugin", "worker_bot_id": "worker", "grant_id": "grant",
                   "work_ref": {"kind": "task", "id": "task"}, "initial_session_id": "first-session",
                   "state": "active", "bound_at": NOW}
        schema = validator("ThreadBinding")
        schema.validate(binding)
        schema.validate(binding | {"state": "unbound", "unbound_at": NOW, "unbind_reason": "TASK_COMPLETED"})
        for extra in ({"state": "unbound"}, {"group_id": "x" * 257}, {"initial_event_id": "private"},
                      {"work_ref": {"kind": "external", "id": "event"}}):
            with self.subTest(extra=extra):
                self.assertFalse(schema.is_valid(binding | extra))
        self.assertFalse(validator("ThreadAssignInput").is_valid(
            {"task_id": "task", "task_revision": 1, "worker_bot_id": "worker", "source": "self-asserted"}
        ))

    def test_delivery_routes_do_not_conflate_queue_and_actual_start(self):
        schema = validator("ThreadDelivery")
        delivery = {"id": "record", "binding_id": "binding", "event_id": "event", "enqueue_seq": 1}
        schema.validate(delivery | {"state": "queued"})
        self.assertFalse(schema.is_valid(delivery | {"state": "queued", "final_route": "direct"}))
        schema.validate(delivery | {"state": "blocked", "reason": "START_UNCONFIRMED"})
        schema.validate(delivery | {"state": "blocked", "reason": "RATE_LIMITED", "final_route": "denied"})
        rerouted = delivery | {"state": "rerouted", "reason": "TASK_COMPLETED", "final_route": "triage"}
        schema.validate(rerouted)
        self.assertFalse(schema.is_valid(rerouted | {"turn_id": "old"}))
        started = delivery | {"state": "delivered", "final_route": "direct"}
        self.assertFalse(schema.is_valid(started))
        schema.validate(started | {"target_session_id": "s", "message_id": "m", "turn_id": "t"})

    def test_scorecard_reliability_and_legacy_run_stay_separate(self):
        schema = validator("ScorecardCount")
        schema.validate({"tokens": 0, "reliability": "verified"})
        schema.validate({"tokens": None, "reliability": "unknown", "reason_code": "MISSING_BASELINE"})
        self.assertFalse(schema.is_valid({"tokens": 0, "reliability": "unknown", "reason_code": "MISSING_BASELINE"}))
        old = Draft202012Validator(LEGACY)
        legacy_run = old.evolve(schema=LEGACY["components"]["schemas"]["Run"])
        example = next(row["response"] for row in json.loads((ROOT / "http.fixtures.json").read_text())
                       if row["path"] == "/v1/runs/{id}" and row["method"] == "get")
        legacy_run.validate(example)
        validator("DispatchReceipt").validate({"run": example})
        self.assertFalse(legacy_run.is_valid(example | {"actual_model": None}))

    def test_storage_ddl_matches_runtime_additions(self):
        ledger_classes = (InboxLedger, DispatchLedger, BindingLedger, RunStopLedger, RunResolutionLedger,
                          OwnerReviewLedger)

        def ddl(store):
            return {
                (row["type"], row["name"]): re.sub(r"\s+", "", row["sql"])
                for row in store._conn.execute("SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL")
            }

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (
            Store(work / "documented.db") as documented,
            Store(work / "runtime.db") as runtime,
        ):
            baseline = ddl(runtime)
            version = runtime._conn.execute("PRAGMA user_version").fetchone()[0]
            for ledger in ledger_classes:
                ledger(runtime)
            script = (ROOT / "ms.store.sql").read_text()
            for _ in range(2):
                documented._conn.executescript(script)
            self.assertEqual(ddl(documented), ddl(runtime))
            self.assertGreater(len(ddl(runtime)), len(baseline))
            self.assertEqual({key: ddl(documented)[key] for key in baseline}, baseline)
            self.assertEqual(documented._conn.execute("PRAGMA user_version").fetchone()[0], version)
            self.assertEqual(list(documented._conn.execute("PRAGMA foreign_key_check")), [])


class MSRuntimeProjectionTests(unittest.TestCase):
    """Validate real projections and signed receipts without starting connectors."""

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.work / "workspace" / "studio").mkdir(parents=True)
        self.store = self.enterContext(Store(self.work / "ledger.db"))
        self.store.register_principal("local", "human", "mac_signed")
        self.store.register_owner("local")
        self.proofs = ProofAuthority(self.store, "local", b"x" * 32)
        self.backend = Backend(self.store, self.work, connectors={}, proofs=self.proofs)
        self.addCleanup(self.backend.close)
        definition = {"type": "worker", "trust": "owner",
                      "executors": [{"cli": "fake", "model": "demo", "effort": "low"}]}
        self.store.create_bot("worker", "Worker", definition)
        self.store.create_session("session", "worker", "fake", "human", "studio")
        self.store.register_input_resource("resource", "fake")
        self.store.link_session_resource("session", "resource")

    def call(self, operation, *, body=None, key=None, **params):
        headers = {"Idempotency-Key": key} if key is not None else {}
        return self.backend.handle(operation, params, {}, body, headers)

    def run_fixture(self, *, unknown=False, change=False):
        task = self.store.create_task("task", {"title": "Example", "owner_bot": "worker", "change": change}, "local")
        inputs = {"task_id": "task", "executor": "worker", "model": "demo", "effort": "low",
                  "session_id": "session", "bot_version": 1, "task_revision": task["revision"]}
        self.store.create_run("run", inputs, status="running", workspace=self.work / "workspace")
        self.store.create_turn("run", "session")
        if unknown:
            self.store.transition_turn("run", "unknown")
            self.store.transition_run("run", "unknown")

    def test_inbox_projection_and_signed_recovery(self):
        ledger = self.backend.inbox.ledger
        item = ledger.enqueue("decision_answer", "question", ledger.locate("session"))
        ledger.reserve(ledger.find("worker", "decision_answer", "question"), "session")
        ledger.armed(item)
        ledger.recover("generation")
        status, page = self.call("get_inbox_items", bot_id="worker")
        self.assertEqual(status, 200)
        validator("InboxPage").validate(page)
        self.assertEqual(page["items"][0]["display_status"], "待核查")
        recovery = page["recovery"]
        issued = self.proofs.issue_inbox_resume(b"fixture", "2" * 32, "worker", recovery["id"], "generation")
        PROOF_VALIDATOR.validate(issued)
        body = {"recovery_id": recovery["id"], "confirm": True, "proof": issued["proof"]}
        result = self.call("post_inbox_resume", bot_id="worker", body=body, key="recovery")
        self.assertEqual(result[0], 200)
        validator("InboxRecovery").validate(result[1])
        self.assertEqual(result, self.call("post_inbox_resume", bot_id="worker", body=body, key="recovery"))
        page = self.call("get_inbox_items", bot_id="worker")[1]
        self.assertEqual(page["items"][0]["state"], "blocked")

    def test_run_interrupt_requires_targeted_proof(self):
        self.run_fixture()
        with self.assertRaises(APIError) as missing:
            self.call("post_run_interrupt", id="run", body={"turn_id": "run"}, key="stop")
        self.assertEqual((missing.exception.status, missing.exception.code), (403, "HUMAN_PROOF_REQUIRED"))
        proof = self.proofs.issue_run_interrupt(b"fixture", "1" * 32, "run", "run")
        PROOF_VALIDATOR.validate(proof)
        with self.assertRaises(APIError) as no_lease:
            self.call("post_run_interrupt", id="run", body={"turn_id": "run", "proof": proof["proof"]}, key="stop")
        self.assertEqual((no_lease.exception.status, no_lease.exception.code), (409, "TURN_STOP_UNCONFIRMED"))
        self.assertEqual(no_lease.exception.message, "LEASE_ORIGIN_UNKNOWN")

    def test_resolution_view_receipt_and_prior_record(self):
        self.run_fixture(unknown=True)
        process = {"pid": 42, "ppid": 1, "pgid": 42, "session": 42, "started": [1, 2]}
        evidence = {"pid": 42, "process_snapshot": [process], "observed_at": NOW, "returncode": 0}
        ref = save_text(self.backend, json.dumps(evidence), "connector")
        self.backend.run_resolution.observe("run", "processes", ref)
        status, view = self.call("get_run_resolution", id="run")
        self.assertEqual(status, 200)
        validator("RunResolutionView").validate(view)
        self.assertEqual(view["processes"]["main"], process)
        inputs = {"view_id": view["view_id"], "choice": "failed", "note": "Check stopping evidence"}
        issued = self.proofs.issue_run_resolution(b"fixture", "3" * 32, "run", **inputs)
        body = {**inputs, "confirm": True, "proof": issued["proof"]}
        status, receipt = self.call("post_run_resolution", id="run", body=body, key="resolution")
        self.assertEqual(status, 200)
        validator("RunResolutionReceipt").validate(receipt)
        self.assertEqual(receipt["applied_status"], "unknown")
        current = self.call("get_run_resolution", id="run")[1]
        validator("RunResolutionView").validate(current)
        self.assertEqual(current["resolution"]["id"], receipt["resolution_id"])
        self.assertNotEqual(current["view_id"], view["view_id"])

    def hand_back(self, run_id="run", mid="handoff-1"):
        """Persist the executor's real hand-back for a run's turn, the way the product links it."""
        ref = save_text(self.backend, "Synthetic handoff", "connector")
        self.store.append_message("session", {"mid": mid, "thread": "task", "from": "worker", "to": "worker",
                                              "kind": "handoff", "trust": "owner", "hop": 0, "body_ref": ref},
                                  turn_id=run_id)

    def test_owner_review_needs_the_signed_window_and_records_the_person(self):
        self.run_fixture(change=True)
        self.store.transition_run("run", "done")
        # A stopped run is not a hand-back: nothing is awaiting a verdict, and nothing can be concluded.
        page = self.call("get_task_owner_reviews", id="task")[1]
        self.assertFalse(page["awaiting"])
        with self.assertRaises(APIError) as no_handoff:
            self.call("post_task_owner_review", id="task",
                      body={"revision": 1, "verdict": "accept", "reason": "", "proof": "0" * 64,
                            "run_watermark": page["run_watermark"]}, key="no-handoff")
        self.assertEqual((no_handoff.exception.status, no_handoff.exception.code), (409, "CONFLICT"))
        self.hand_back()
        page = self.call("get_task_owner_reviews", id="task")[1]
        validator("OwnerReviewPage").validate(page)
        self.assertTrue(page["awaiting"])
        watermark = page["run_watermark"]
        body = {"revision": 1, "verdict": "accept", "reason": "", "proof": "0" * 64, "run_watermark": watermark}
        with self.assertRaises(APIError) as missing:
            self.call("post_task_owner_review", id="task", body=body, key="owner-review")
        self.assertEqual((missing.exception.status, missing.exception.code), (403, "HUMAN_PROOF_REQUIRED"))
        # Reading the records and their reasons is the signed window's alone.
        for headers in ({"Origin": "http://127.0.0.1:18761"}, {"X-Anpai-Session": "session-token"}):
            with self.assertRaises(APIError) as refused:
                self.backend.handle("get_task_owner_reviews", {"id": "task"}, {}, None, headers)
            self.assertEqual((refused.exception.status, refused.exception.code), (403, "HUMAN_PROOF_REQUIRED"))
        # A proof for another hand-back is never signed.
        with self.assertRaises(ProofError) as stale:
            self.proofs.issue_owner_review(b"fixture", "6" * 32, "task", 1, "accept", "", watermark + 1)
        self.assertEqual(stale.exception.code, "CONFLICT")
        issued = self.proofs.issue_owner_review(b"fixture", "4" * 32, "task", 1, "accept", "", watermark)
        PROOF_VALIDATOR.validate(issued)
        status, receipt = self.call("post_task_owner_review", id="task",
                                    body=body | {"proof": issued["proof"]}, key="owner-review")
        self.assertEqual(status, 201)
        validator("OwnerReview").validate(receipt)
        self.assertEqual((receipt["reviewer"], receipt["verdict"], receipt["task_id"]), ("owner", "accept", "task"))
        page = self.call("get_task_owner_reviews", id="task")[1]
        validator("OwnerReviewPage").validate(page)
        self.assertEqual(page["items"], [receipt])
        self.assertFalse(page["awaiting"])  # concluded: the window's buttons are gone
        # One verdict per hand-back: a second key for the same hand-back is a conflict.
        again = self.proofs.issue_owner_review(b"fixture", "5" * 32, "task", 1, "rework", "重做", watermark)
        with self.assertRaises(APIError) as duplicate:
            self.call("post_task_owner_review", id="task",
                      body={"revision": 1, "verdict": "rework", "reason": "重做", "proof": again["proof"],
                            "run_watermark": watermark},
                      key="owner-review-again")
        self.assertEqual((duplicate.exception.status, duplicate.exception.code), (409, "CONFLICT"))

    def test_typed_status_tool_projects_the_supervisor_status(self):
        class Capable(Connector):
            supervisor_capabilities = frozenset({"conversation", "decision", "task", "dispatch", "ledger_read_once"})

        self.backend.connectors["fake"] = Capable()
        self.store.create_bot("lead", "Lead", {"type": "supervisor", "trust": "owner",
                                              "executors": [{"cli": "fake", "model": "demo", "effort": "low"}]})
        self.store.create_session("lead-session", "lead", "fake", "human", "studio")
        self.store.register_input_resource("lead-resource", "fake")
        self.store.link_session_resource("lead-session", "lead-resource")
        issue_identity(self.backend, "lead-session", self.store.get_bot("lead"))
        headers = {"X-Anpai-Session": self.backend.identities.token("lead-session")}

        def typed_status(turn):
            self.store.create_turn(turn, "lead-session")
            status, body = self.backend.handle("post_supervisor_tool", {}, {}, {"tool": "status"}, headers)
            self.assertEqual(status, 200)
            validator("SupervisorStatus").validate(body)
            return body

        body = typed_status("lead-turn-1")
        self.assertEqual((body["supervisor_bot_id"], body["session_id"]), ("lead", "lead-session"))
        self.assertEqual(body["active_runs"], [])
        # The fixture's minimal worker is no dispatch candidate, exactly as _role_policy sees it.
        self.assertEqual(body["dispatch_roles"], [])
        self.store.create_bot("coder", "Coder", {"name": "Coder", "avatar": "C", "type": "worker", "mode": "resident",
                                                 "executors": [{"cli": "fake", "model": "demo", "effort": "low"}],
                                                 "studio": "studio", "brief": "brief.md", "listen": {"version": 1, "rules": []},
                                                 "trust": "owner"})
        task = self.store.create_task("owned", {"title": "Example", "owner_bot": "lead", "change": False}, "local")
        self.store.create_run("run", {"task_id": task["id"], "executor": "worker", "model": "demo", "effort": "low",
                                      "session_id": "session", "bot_version": 1, "task_revision": task["revision"]},
                              status="running")
        self.store.create_turn("run", "session")
        self.store.transition_turn("run", "cancel_pending")
        self.store.add_turn_stop_evidence("run", "execution_stopped", {"path": "fixture", "sha256": "a" * 64})
        self.store.transition_turn("run", "interrupted")
        self.store.transition_run("run", "failed")
        self.store.transition_turn("lead-turn-1", "succeeded")
        body = typed_status("lead-turn-2")
        self.assertEqual(body["dispatch_roles"], ["code", "lookup", "worker"])
        self.assertEqual(body["active_runs"], [{
            "task_id": "owned", "task_title": "Example", "task_state": "running", "run_id": "run",
            "executor_bot_id": "worker", "executor_name": "Worker", "status": "interrupted", "verdict": "pending",
            "session_id": "session",
        }])
        # The same supervisor reads the published Status from GET /v1/status, nothing more.
        self.store.transition_turn("lead-turn-2", "succeeded")
        self.store.create_turn("lead-turn-3", "lead-session")
        status, plain = self.backend.handle("get_status", {}, {}, None, headers, session_callback=True)
        self.assertEqual(status, 200)
        legacy("Status").validate(plain)
        self.assertFalse(legacy("Status").is_valid(body))
        self.assertEqual({key: body[key] for key in plain}, plain)
        self.assertEqual(set(body) - set(plain), {"supervisor_bot_id", "session_id", "dispatch_roles", "active_runs"})

    def test_scorecard_projects_unknown_and_verified_counts_from_ledger(self):
        self.run_fixture()
        _, before = self.call("get_run_scorecard", id="run")
        validator("RunScorecard").validate(before)
        self.assertIsNone(before["actual_model"])
        self.store.append_turn_event("run", "usage", {"_a19_usage": {
            "basis": "delta", "event_id": "usage", "input_tokens": 0, "output_tokens": 5,
        }})
        event = self.store.append_turn_event("run", "done", {"model": "actual"})
        _, after = self.call("get_run_scorecard", id="run")
        validator("RunScorecard").validate(after)
        self.assertEqual(after["usage"]["input"], {"tokens": 0, "reliability": "verified"})
        self.assertEqual(after["actual_model"], "actual")
        self.assertEqual(after["actual_model_ref"], {"turn_id": "run", "event_seq": event["seq"]})
