"""Headless ms_build acceptance, using the product service and offline fixtures."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile
import time
import unittest


POINTS = (
    "ask_returns", "late_answer", "restart_confirmation", "two_part_stop",
    "stream_history", "find_worker", "owner_rules", "handoff", "inbox_order",
    "supervisor_tools", "direct_followup", "busy_worker", "unbind",
    "unrelated_sources", "direct_gates", "idempotency", "review_and_board",
    "unknown_resolution", "scorecard", "background_stop",
)
# Proposed public paths with spelling still open in contract-additions-v1.md.
RULES = "/v1/dispatch/rules"
ASSIGN = "/v1/events/{id}/assign"
REVOKE = "/v1/thread-bindings/{id}/revoke"
TOOLS = ("Read", "Glob", "Grep", "Write", "Bash", "Python", "HTTP", "MCP")
LIMITS = {
    "bot": {"tokens": 1000, "runs": 40}, "source": {"wakeups": 40},
    "thread": {"turns": 40, "hops": 8}, "global": {"tokens": 10000, "runs": 80, "wakeups": 80},
}
DONE = {"succeeded", "interrupted", "failed", "unknown"}
WORK_FILES = ("ms-first.txt", "ms-second.txt")


class CheckFailure(AssertionError):
    """The message is safe to include in the acceptance report."""


def require(condition, message):
    if not condition:
        raise CheckFailure(message)


def nonce():
    return os.urandom(12).hex()


def text_step(text):
    return {"text": text, "split": 3}


def turn_end(text="已收"):
    return [text_step(text), {"result": "success"}, {"exit": 0}]


def product_case(repo):
    """Reuse the read-only HTTP/WS, earlier M2 cases and M1 process driver."""
    sys.path[:0] = [str(repo / "tests/acceptance/m2"), str(repo)]
    legacy = importlib.import_module("test_m2").M2Acceptance
    fixture = importlib.import_module("support").driver.m1
    control = importlib.import_module("core.testing.control").call
    spec = importlib.util.spec_from_file_location("ms_point16_extra", Path(__file__).with_name("point16_extra.py"))
    extra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(extra)

    class Driver(fixture.Driver):
        def stop(self, crash=False):
            try:
                return super().stop(crash=crash)
            finally:
                self.reap_synthetic_plugins()

        def reap_synthetic_plugins(self):
            for record in (self.root / "data/run/test/m3/p").glob("*/pid"):
                pid = int(record.read_text(encoding="ascii"))
                info = fixture.ps(pid)
                if not info:
                    continue
                # Separate process groups are spawned by the real plugin host.
                # A recycled PID or foreign group is never signalled.
                expected = str(repo / "core/testing/synthetic_plugin.py")
                if expected not in info["command"] or "--home " + str(record.parent) not in info["command"]:
                    continue
                require(info["pgid"] == pid, "合成插件进程组身份不符")
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
                deadline = time.monotonic() + 5
                while fixture.ps(pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                remain = fixture.ps(pid)
                require(not remain or remain["birth"] != info["birth"], "合成插件清理超时")

    class Case(Scenarios, extra.Point16Extra, legacy):
        def __init__(self, method, number, run_root):
            super().__init__(method)
            self.point, self.run_root = number, run_root
            self.stage = "启动隔离服务"
            self.evidence = ""

        def setUp(self):
            tmp = tempfile.TemporaryDirectory(prefix="c-", dir=self.run_root)
            self.addCleanup(tmp.cleanup)
            self.root = Path(tmp.name).resolve()
            self.timeout = 15
            self.tag = nonce()
            self.serial = 0
            self.brief_text = "岗位说明 " + self.tag
            cfg = fixture.configure(self.root, "ms-" + self.point, self.root / "calls.jsonl")
            for directory in ("a", "b", "c", "d"):
                (self.root / "workspace/m2" / directory).mkdir(parents=True)
            (self.root / "workspace/m2/brief.md").write_text(self.brief_text, encoding="utf-8")
            home = self.root / "h"
            home.mkdir(mode=0o700)
            os.environ["HOME"] = str(home)
            os.environ["TMPDIR"] = str(self.root)
            self.cfg = {**cfg, "real_enabled": False, "claude": None}
            fixture.dump(self.root / "config.json", self.cfg)
            fake = {
                "scripts": [
                    {"match": r"MS_HOLD|MS_RUN_HOLD|M2_WAIT", "steps": [{"wait": True}]},
                    {"match": r"MS_STOP", "steps": [text_step("第一段\n"), {"result": "success"}, {"wait": True}]},
                    {"match": r"MS_STREAM", "steps": turn_end("中文第一行\n第二行🙂 " + self.tag)},
                    {"match": r"M2_IDLE", "steps": turn_end("idle")},
                    {"match": r"MS_WORK", "steps": self.work_steps(self.tag)},
                    {"match": r"MS_ONCE", "steps": [
                        {"run": [sys.executable, "-I", "-B", "-c",
                                 "from pathlib import Path\n"
                                 "with Path('ms-once-effects.txt').open('a', encoding='utf-8') as f:\n"
                                 "    f.write('effect\\n')\n"]},
                        *turn_end(),
                    ]},
                ],
                "default": {"steps": turn_end()},
                "turn_timeout": 60, "cancel_timeout": 3,
            }
            fixture.dump(self.root / "test-config.json", {"fake": fake, "recovery_interval": 0.1,
                                                           "ms": {"fake_external_only": True}})
            self.driver = Driver(self.cfg)
            self.addCleanup(self.cleanup)
            self.base = cfg["base_url"]
            self.control("launch_service")

        def cleanup(self):
            try:
                self.driver.control("cleanup")
            finally:
                self.driver.reap_synthetic_plugins()

        def control(self, operation, **values):
            self.stage = "测试控制 " + operation
            result = self.driver.control(operation, **values)
            if operation in ("launch_service", "restart_service"):
                # Only the ephemeral service token generated under this case's data dir.
                self.token = Path(self.cfg["token_file"]).read_text(encoding="ascii").strip()
            return result

        def private(self, op, **values):
            label = op + "." + values.get("cmd", values.get("action", ""))
            self.stage = "私有夹具 " + label
            result = control(self.root / "data/run/test/control.sock", {"op": op, **values}, timeout=15)
            require(result.get("ok") is True, "夹具入口缺失或拒绝：" + label)
            return result

        def sql(self, query, args=()):
            self.stage = "只读核对活账"
            require(query.lstrip().upper().startswith(("SELECT ", "PRAGMA INTEGRITY_CHECK", "PRAGMA FOREIGN_KEY_CHECK")),
                    "只允许只读账本查询")
            db = sqlite3.connect(Path(self.cfg["db"]).as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                db.row_factory = sqlite3.Row
                return [dict(row) for row in db.execute(query, args)]
            finally:
                db.close()

        def alive(self, pid):
            return fixture.ps(pid) is not None

    return Case


class Scenarios:
    """Cases use actual product entries. Private hooks only observe or inject faults."""

    def http(self, method, route, data=None, expected=200, headers=None, key=None):
        self.stage = method + " " + route.split("?")[0]
        status, value = self.raw(method, route, data, headers, key)
        if status in (404, 501) and method in ("GET", "POST", "PUT") and not self.route_known(method, route):
            require(status in (expected if isinstance(expected, tuple) else (expected,)),
                    f"入口未实现：{self.stage} HTTP {status}")
        codes = (expected,) if type(expected) is int else tuple(expected)
        require(status in codes, f"{self.stage} 返回 HTTP {status}，预期 {codes}")
        return value

    def wait(self, probe, what="产品可观察状态"):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            value = probe()
            if value:
                return value
            time.sleep(0.05)
        raise CheckFailure("等待超时：" + what)

    def ms(self, cmd, **fields):
        return self.private("ms", cmd=cmd, **fields)

    def m3(self, cmd, **fields):
        return self.private("m3", cmd=cmd, **fields)

    def cycles(self):
        seen = self.private("recovery", wait=2, timeout=5)
        require(seen.get("reached") is True and seen.get("orphans") == [], "未观测到两个完整调度观察周期")

    def block_at(self, boundary, **scope):
        result = self.ms("fault", action="arm", boundary=boundary, **scope)
        require(result.get("armed") == boundary, "故障挂点未武装：" + boundary)

    def hit(self, boundary):
        self.wait(lambda: boundary in self.ms("fault", action="status")["hits"], "真实命中 " + boundary)

    def clear(self):
        self.ms("fault", action="clear")

    def proof(self, use, **payload):
        # The test-mode adapter talks to ProofAuthority on behalf of a synthetic human.
        # It may only sign in the service's new temporary runtime.
        proof = self.ms("proof", use=use, **payload)["proof"]
        require(isinstance(proof, str) and len(proof) >= 32, "未取得本次隔离测试证明")
        return proof

    def audit_rows(self, event, native=None):
        return [r for r in self.audit() if r["event"] == event and (native is None or r["native_id"] == native)]

    def sessions(self):
        return self.http("GET", "/v1/sessions")["items"]

    def current_session(self, sid):
        return next(s for s in self.sessions() if s["id"] == sid)

    def finished(self, session, sent, state="succeeded"):
        turn = self.wait(lambda: (t if (t := self.turn(session, sent))["state"] in DONE else None), "轮次结束")
        require(turn["state"] == state, f'轮次实际状态 {turn["state"]}，预期 {state}')
        return turn

    def history(self, sid):
        return self.http("GET", f"/v1/sessions/{sid}/messages")["items"]

    def body(self, ref):
        return self.http("GET", "/v1/content/" + ref["sha256"])["text"]

    def start_hold(self, session, lease=None):
        lease = lease or self.lease(session)
        native = session["cli_session_id"]
        before = len(self.audit_rows("start", native))
        sent, _ = self.send(session, lease, "MS_HOLD")
        self.wait(lambda: len(self.audit_rows("start", native)) == before + 1, "假 CLI 开始当前轮")
        return lease, sent

    def inject(self, sid, steps, **fields):
        self.control("fault", scenario="inject", session_id=sid, steps=steps, **fields)
        self.wait(lambda: self.control("injection_taken", session_id=sid), "假 CLI 取走注入")

    def tool(self, session, argv, body=None, key=None):
        native = session["cli_session_id"]
        before = len(self.audit_rows("run", native))
        step = {"run": ["anpai", *argv]}
        if key:
            step["run"] += ["--idempotency-key", key]
        if body is not None:
            step["stdin"] = json.dumps(body, ensure_ascii=False)
        self.inject(session["id"], [step, {"wait": True}])
        return self.wait(lambda: self.audit_rows("run", native)[before:] or None, "主管实际调用 anpai")[0]

    def lead(self):
        bot, _ = self.bot("supervisor", studio="m2/a")
        return bot, self.session(bot, "m2/a")

    def question(self, sid, marker, lease=None):
        lease, sent = self.start_hold(sid, lease)
        ran = self.tool(sid, ["ask", "--context", marker, "--option", "选择甲", "--option", "选择乙", "--recommend", "选择甲"])
        require(ran["returncode"] == 0, "真实 anpai ask 没有成功")
        open_items = [d for d in self.http("GET", "/v1/decisions")["items"] if d["context"] == marker]
        require(len(open_items) == 1 and open_items[0]["state"] == "open" and open_items[0]["answer"] is None,
                "同一问题应只出现一条未答决定")
        self.inject(sid["id"], turn_end())
        self.finished(sid, sent)
        return open_items[0], lease, sent

    def answer_payload(self, decision):
        return {"answer": "选择乙", "proof": self.proof("issue", decision_id=decision["id"], answer="选择乙")}

    def answer(self, decision):
        data = self.answer_payload(decision)
        key = nonce()
        route = f'/v1/decisions/{decision["id"]}/answer'
        reply = self.http("POST", route, data, 201, key=key)
        require(reply["id"] == decision["id"] and reply["answer"] == "选择乙"
                and reply["state"] == "answered" and reply["answered_via"] == "mac_signed"
                and bool(reply["answered_by"]), "答复的决定、答案或证明状态不符")
        return route, data, key, reply

    def inbox(self, bot_id):
        return self.http("GET", f"/v1/inbox/{bot_id}/items")

    def inbox_item(self, bot_id, kind, source):
        found = [
            i for i in self.inbox(bot_id)["items"]
            if i["source_kind"] == kind and i["source_id"] == source
        ]
        require(len(found) <= 1, "同一接收者的来源重复入队")
        return found[0] if found else None

    def delivered(self, bot, kind, source, target):
        item = self.wait(lambda: (i if (i := self.inbox_item(bot, kind, source))
                                   and i["state"] == "delivered" else None), "等待一次真实启动回执")
        require(item["recipient_bot_id"] == bot and item.get("receipt_id"), "待收记录缺真实送达回执")
        receipt = item["receipt"]
        require(receipt["target_session_id"] == target["id"] and receipt["started_at"],
                "回送错会话或无实际启动")
        linked = [row for row in self.history(target["id"])
                  if row["message"]["mid"] == receipt["message_id"] and row.get("turn_id") == receipt["turn_id"]]
        require(len(linked) == 1, "回执与实际产品历史未一对一关联")
        turn = self.http("GET", f'/v1/sessions/{target["id"]}/turns/{receipt["turn_id"]}')
        require(turn["session_id"] == target["id"], "回执与实际 Turn 未关联")
        body = self.body(linked[0]["message"]["body_ref"])
        launched = self.wait(lambda: self.ms("launches", turn_id=turn["id"])["items"], "确认连接器实际消费正文")
        require(len(launched) == 1 and launched[0]["session_id"] == target["id"]
                and launched[0]["message_id"] == receipt["message_id"] and body in launched[0]["input_text"],
                "回执正文未进入关联的真实新轮")
        return item, body

    def work_steps(self, marker):
        # Fixture payload fixed by the driver. It never evaluates incoming text.
        code = ("import pathlib,sys\n"
                "for index, name in enumerate(sys.argv[2:], 1):\n"
                "    pathlib.Path(name).write_text(sys.argv[1] + '-' + str(index), encoding='utf-8')\n")
        return [{"run": [sys.executable, "-I", "-B", "-c", code, marker, *WORK_FILES]},
                *turn_end("已交回 " + marker)]

    def tasks(self, bot):
        return self.http("GET", "/v1/tasks?bot=" + bot)["items"]

    def runs(self, task):
        return self.http("GET", f'/v1/tasks/{task["id"]}/runs')["items"]

    def dispatch_path(self, task):
        return f'/v1/tasks/{task["id"]}/dispatch'

    def new_task(self, bot, session, title, change=True):
        body = {**self.task_body(bot, change), "title": title}
        action = self.tool(session, ["task"], body)
        require(action["returncode"] == 0, "主管未能从 anpai task 建活")
        found = [t for t in self.tasks(bot["id"]) if t["title"] == title]
        require(len(found) == 1, "派工前应该只有一个新 Task")
        return found[0]

    def request_dispatch(self, task, lead, role="code", key=None):
        token = self.control("session_identity", session_id=lead["id"])["anpai_session"]
        # The caller is the real issued fixture session, never a forged principal.
        return self.http("POST", self.dispatch_path(task), {"task_revision": task["revision"], "role": role},
                         201, {"X-Anpai-Session": token}, key)["run"]

    def dispatch_flow(self, title, worker=None, *, change=True, role="code", lead=None, lease=None, key=None):
        bot, session = lead or self.lead()
        if worker is None:
            worker, _ = self.bot("worker", studio="m2/b")
        lease, sent = self.start_hold(session, lease)
        task = self.new_task(bot, session, title, change)
        run = self.request_dispatch(task, session, role, key=key)
        require(run["task_id"] == task["id"] and run["executor"] == worker["id"], "服务派给了错误执行者")
        self.inject(session["id"], turn_end())
        self.finished(session, sent)
        return task, run, session, lease

    def role_rules(self, role, order, *, prefer=(), demote=(), disable=()):
        return {
            "roles": {role: {"strategy": "fallback", "primary": list(order), "overflow": []}},
            "rules": [{"id": "ms-owner-rule", "since": "1970-01-01", "until": None,
                       "owner_quote": "合成分工规则", "roles": [role], "prefer": list(prefer),
                       "demote": list(demote), "disable": list(disable)}],
        }

    def artifact(self, studio, filename):
        target = (self.root / "workspace" / studio / filename).resolve()
        require(target.is_relative_to(self.root / "workspace"), "产物路径越出临时工作区")
        return target

    def file_result(self, studio, index):
        target = self.artifact(studio, WORK_FILES[index - 1])
        self.wait(target.is_file, "等待小弟真正写入合成产物")
        require(target.read_text(encoding="utf-8") == f"{self.tag}-{index}", "产物内容或归属不符")
        return target

    def finish_task(self, task, state="done", expected=200):
        now = self.http("GET", f'/v1/tasks/{task["id"]}')
        return self.http("PATCH", f'/v1/tasks/{task["id"]}', {"state": state}, expected,
                         {"If-Match": f'"{now["revision"]}"'})

    def decision_concurrency(self, route, data, key, saved):
        self._drop("POST", route, data, {}, key)
        with ThreadPoolExecutor(max_workers=3) as pool:
            copies = list(pool.map(lambda _: self.http("POST", route, data, 201, key=key), range(3)))
        require(all(row == saved for row in copies), "答复重试没有返回原记录")


    def test_ask_returns(self):
        _, supervisor = self.lead()
        ws = self.stream()
        marker = "问 " + self.tag
        question, lease, first = self.question(supervisor, marker)
        ws.until("decision.created", lambda e: e["data"]["id"] == question["id"])
        old = self.audit_rows("start", supervisor["cli_session_id"])
        require(len(old) == 1, "提问轮启动次数应为 1")
        self.wait(lambda: not self.alive(old[0]["pid"]), "提问进程退出")
        require(self.turn(supervisor, first)["state"] == "succeeded", "人为答复前提问轮未正常结束")
        _, second = self.start_hold(supervisor, lease)
        begin = time.monotonic()
        attempt = self.tool(supervisor, ["wait", question["id"], "--timeout", "5"])
        require(attempt["returncode"] != 0 and time.monotonic() - begin < 3, "主管的等待仍阻塞")
        error_text = self.wait(lambda: (t if "新消息" in (t := self.tool_text(supervisor["id"])) else None),
                               "wait 拒绝提示")
        require("FORBIDDEN" in error_text and "结束本轮" in error_text, "wait 没有给出迁移提示")
        self.inject(supervisor["id"], turn_end())
        self.finished(supervisor, second)
        require(next(q for q in self.http("GET", "/v1/decisions")["items"]
                     if q["id"] == question["id"])["state"] == "open", "阻塞请求改变了决定")
        self.evidence = "1 个待答问题，原轮退出，wait 非零且小于 3 秒"

    def test_late_answer(self):
        bot, supervisor = self.lead()
        other_session = self.session(bot, "m2/a")
        other, _, _ = self.question(other_session, "无关 " + self.tag)
        marker = "晚答 " + self.tag
        question, _, sent = self.question(supervisor, marker)
        clock = self.ms("decision_clock", decision_id=question["id"], advance_seconds=301)
        require(clock["age_seconds"] > 300 and clock["state"] == "open", "超过旧等待窗时决定必须仍有效")
        route, data, key, saved = self.answer(question)
        self.decision_concurrency(route, data, key, saved)
        item, body = self.delivered(bot["id"], "decision_answer", question["id"], supervisor)
        require(marker in body and "选择乙" in body, "新轮正文缺问题标记或正确选项")
        require(item["receipt"]["turn_id"] != sent["turn"]["id"], "晚答重用了提问轮")
        self.cycles()
        require(len(self.audit_rows("start", supervisor["cli_session_id"])) == 2
                and len(self.audit_rows("start", other_session["cli_session_id"])) == 1, "回送启动次数或目标错误")
        decisions = self.http("GET", "/v1/decisions")["items"]
        require(next(q for q in decisions if q["id"] == other["id"])["state"] == "open", "答复串到了无关问题")
        self.evidence = "超过 300 秒仍送达，三次并发重试只开 1 个新轮"

    def confirm_inbox(self, bot, recovery):
        route = f'/v1/inbox/{bot["id"]}/resume'
        payload = {"recovery_id": recovery["id"], "confirm": True}
        self.http("POST", route, {**payload, "proof": "0" * 64}, (401, 403))
        signed = self.proof("issue_inbox_resume", bot_id=bot["id"], recovery_id=recovery["id"],
                            service_generation=recovery["service_generation"])
        self.http("POST", route, {**payload, "proof": signed}, 200)

    def resume_session(self, session):
        lease = self.lease(session)
        payload = {k: lease[k] for k in ("lease_id", "generation")}
        route = f'/v1/sessions/{session["id"]}/resume'
        self.http("POST", route, {**payload, "confirm": True, "proof": "0" * 64}, (401, 403))
        proof = self.proof("issue_resume", session_id=session["id"], **payload)
        restored = self.http("POST", route, {**payload, "confirm": True, "proof": proof}, 201)
        require(restored["id"] != session["id"] and restored["cli_session_id"] == session["cli_session_id"],
                "人工续接没有回到原对话")
        return restored

    def restart_case(self, started):
        bot, supervisor = self.lead()
        marker = "恢复 " + self.tag
        question, lease, _ = self.question(supervisor, marker)
        self.http("POST", f'/v1/sessions/{supervisor["id"]}/lease/release',
                  {k: lease[k] for k in ("lease_id", "generation")}, 201)
        boundary = "inbox_input_started" if started else "inbox_before_start"
        self.block_at(boundary, source_id=question["id"])
        _, _, _, answered = self.answer(question)
        self.hit(boundary)
        waiting = self.inbox_item(bot["id"], "decision_answer", question["id"])
        require(waiting is not None and not waiting.get("receipt_id"), "回执在故障屏障前提前生成")
        native = supervisor["cli_session_id"]
        starts = len(self.audit_rows("start", native))
        require(starts == (2 if started else 1), "故障没有命中预期启动阶段")
        old_history = self.history(supervisor["id"])
        require(bool(old_history), "重启前没有历史可核对")
        self.control("crash_service")
        self.control("launch_service")
        self.cycles()
        require(len(self.audit_rows("start", native)) == starts, "未经人工确认自动启动")
        require(self.history(supervisor["id"]) == old_history, "重启后原历史变化")
        decisions = self.http("GET", "/v1/decisions")["items"]
        require(any(d == answered for d in decisions), "重启后签名答复丢失")
        persisted = self.inbox_item(bot["id"], "decision_answer", question["id"])
        require(persisted["id"] == waiting["id"] and persisted["state"] == "blocked", "待收项未持久阻塞")
        recovery = self.inbox(bot["id"])["recovery"]
        if started:
            self.confirm_inbox(bot, recovery)
            self.cycles()
            item = self.inbox_item(bot["id"], "decision_answer", question["id"])
            require(item["state"] == "blocked" and bool(item.get("blocked_reason"))
                    and len(self.audit_rows("start", native)) == starts, "启动未知的旧项被自动重放")
        else:
            target = self.resume_session(supervisor)
            self.confirm_inbox(bot, recovery)
            item, _ = self.delivered(bot["id"], "decision_answer", question["id"], target)
            require(len(self.audit_rows("start", native)) == starts + 1, "人工确认后没送达一次")
            self.wait(lambda: self.current_session(target["id"])["state"] == "idle", "送达轮收尾")
            self.control("restart_service")
            self.cycles()
            require(self.inbox_item(bot["id"], "decision_answer", question["id"])["receipt_id"] == item["receipt_id"]
                    and len(self.audit_rows("start", native)) == starts + 1, "已送项在第二次重启后重复")

    def test_restart_confirmation(self):
        self.restart_case(started=False)
        self.doCleanups()
        self.setUp()
        self.restart_case(started=True)
        self.evidence = "2 个重启阶段，未确认 0 次启动，未知项 0 次重放"

    def test_two_part_stop(self):
        _, supervisor = self.lead()
        lease, ws = self.lease(supervisor), self.stream()
        sent, _ = self.send(supervisor, lease, "MS_STOP")
        old_turn = sent["turn"]["id"]
        route = f'/v1/sessions/{supervisor["id"]}'
        native = supervisor["cli_session_id"]
        ws.until("session.output", lambda e: e["data"]["turn_id"] == old_turn and e["data"]["chunk"].strip() == "第一段")
        row = self.wait(lambda: self.audit_rows("start", native), "两段输出夹具开始")[0]
        self.wait(lambda: self.sql("SELECT seq FROM turn_events WHERE turn_id=? AND kind='usage'", (old_turn,)),
                  "首个提前 result 被连接器实际解析")
        require(self.alive(row["pid"]) and self.turn(supervisor, sent)["state"] == "running",
                "首段或提前 result 被错结算")
        body = {"mid": nonce(), "thread": supervisor["id"], "to": supervisor["bot_id"],
                "kind": "question", "body_ref": self.content("过早新轮")}
        self.http("POST", route + "/messages", body, 409, self.fence(lease))
        stale = {**lease, "generation": lease["generation"] + 1}
        self.http("POST", route + "/interrupt", expected=(403, 409), headers=self.fence(stale))
        self.cycles()
        require(self.audit_rows("signal", native) == [] and self.turn(supervisor, sent)["state"] == "running",
                "租约不对却发出了停止或改了状态")
        self.inject(supervisor["id"], [text_step("第二段\n"), {"wait": True}],
                    on_interrupt=[{"result": "success"}, text_step("旧轮尾\n"), {"exit": 0}])
        ws.until("session.output", lambda e: e["data"]["turn_id"] == old_turn and e["data"]["chunk"].strip() == "第二段")
        stop_key = nonce()
        self.http("POST", route + "/interrupt", expected=201, headers=self.fence(lease), key=stop_key)
        self.finished(supervisor, sent, "interrupted")
        self.wait(lambda: not self.alive(row["pid"]), "打断后的实际假 CLI 退出")
        require(len(self.audit_rows("signal", native)) == 1, "打断信号数量不是 1")
        evidence = self.sql("SELECT kind FROM turn_stop_evidence WHERE turn_id=?", (old_turn,))
        require(evidence == [{"kind": "execution_stopped"}], "无取消回执的用例缺实际停稳证据")
        late = self.sql("SELECT turn_id,payload FROM turn_events WHERE late=1 AND kind='text' AND turn_id=?", (old_turn,))
        require(any("旧轮尾" in r["payload"] for r in late), "迟到输出没有归到旧轮")
        next_sent, _ = self.send(supervisor, lease, "MS_STREAM")
        self.finished(supervisor, next_sent)
        self.http("POST", route + "/interrupt", expected=201, headers=self.fence(lease), key=stop_key)
        require(self.turn(supervisor, sent)["state"] == "interrupted"
                and self.turn(supervisor, next_sent)["state"] == "succeeded"
                and len(self.audit_rows("signal", native)) == 1, "迟到结果或重试影响了新旧轮终态")
        items = [r for r in self.history(supervisor["id"]) if r.get("turn_id") == next_sent["turn"]["id"]]
        require(items and all("旧轮尾" not in self.body(r["message"]["body_ref"]) for r in items), "下一轮混入旧输出")
        self.evidence = "2 段输出，旧 fence 0 信号，有效停止 1 信号，旧轮 interrupted"

    def test_stream_history(self):
        _, supervisor = self.lead()
        lease, ws = self.lease(supervisor), self.stream()
        tag = "中文第一行\n第二行🙂 " + self.tag
        for count in (1, 2):
            sent, _ = self.send(supervisor, lease, f"MS_STREAM {count}")
            turn = self.finished(supervisor, sent)
            events = ws.until("session.turn_event", lambda e: e["data"]["turn_id"] == turn["id"]
                              and e["data"]["kind"] in ("done", "error"))
            chunks = [e["data"] for e in events if e["type"] == "session.output"
                      and e["data"]["turn_id"] == turn["id"]]
            require(len(chunks) >= 2, "WS 至少要有两段实发输出")
            offset = 0
            for chunk in chunks:
                require(chunk["offset"] == offset and not chunk["late"], "UTF-8 字节偏移错误或混入迟到输出")
                offset += len(chunk["chunk"].encode("utf-8"))
            require("".join(chunk["chunk"] for chunk in chunks) == tag, "WS 中文、换行或 emoji 不一致")
            linked = [r for r in self.history(supervisor["id"]) if r.get("turn_id") == turn["id"]]
            require(sum(self.body(r["message"]["body_ref"]) == tag for r in linked) == 1, "最终历史漏记或重复")
        self.evidence = "2 个正常轮，每轮 ≥2 个 WS 分片，历史各 1 份"

    def test_find_worker(self):
        bot, supervisor = self.lead()
        worker, definition = self.bot("worker", studio="m2/b")
        worker_brief = "小弟岗位说明 " + self.tag
        brief_file = "m2/worker-brief.md"
        (self.root / "workspace" / brief_file).write_text(worker_brief, encoding="utf-8")
        worker = self.http("PUT", f'/v1/bots/{worker["id"]}', {**definition, "brief": brief_file}, 200,
                           {"If-Match": f'"{worker["version"]}"'})
        require(worker["version"] == 2 and not any(s["bot_id"] == worker["id"] for s in self.sessions()),
                "缺正常更新的岗位版本，或夹具预建了小弟会话")
        task, run, _, _ = self.dispatch_flow("MS_WORK " + self.tag, worker, lead=(bot, supervisor))
        require(self.wait_run(run)["status"] == "done", "正常入口派出的 Run 未成功")
        session = self.current_session(run["session_id"])
        require(session["bot_id"] == worker["id"] and session["bot_version"] == worker["version"]
                and run["bot_version"] == worker["version"], "服务准备的新会话未冻结正确版本")
        for target, definition, brief in ((supervisor, bot, self.brief_text), (session, worker, worker_brief)):
            actual = self.ms("launches", session_id=target["id"])["items"]
            first = min(actual, key=lambda row: row["started_seq"]) if actual else None
            require(first is not None and first["bot_version"] == definition["version"]
                    and first["brief_sha256"] == hashlib.sha256(brief.encode()).hexdigest(),
                    "真实首轮启动未加载登记的 brief 及版本")
        require(len(self.runs(task)) == 1, "服务重复派工")
        self.file_result("m2/b", 1)
        require(not self.artifact("m2/a", WORK_FILES[0]).exists(), "主管写了执行者的产物")
        self.evidence = "无预置选人或会话，1 个 Run，主管和小弟的 brief 版本及摘要一致"

    def test_owner_rules(self):
        (self.root / "workspace/m2/e").mkdir()
        a, _ = self.bot("worker", studio="m2/e")
        b, _ = self.bot("worker", studio="m2/b")
        c, _ = self.bot("worker", studio="m2/c")
        unrelated, definition = self.bot("worker", studio="m2/d")
        ids = [x["id"] for x in (a, c, b)]
        rules = self.role_rules("code", ids, prefer=(b["id"],), disable=(c["id"],))
        saved = self.http("PUT", RULES, rules, 200, {"If-Match": '"0"'})
        rejected = self.role_rules("code", ids, prefer=("missing-candidate",))
        self.http("PUT", RULES, rejected, (400, 422), {"If-Match": f'"{saved["revision"]}"'})
        self.http("PUT", f'/v1/bots/{unrelated["id"]}', {**definition, "executors": []}, (400, 422),
                  {"If-Match": f'"{unrelated["version"]}"'})
        self.control("restart_service")
        current = self.http("GET", RULES)
        require(current["revision"] == saved["revision"] and current["roles"] == rules["roles"]
                and current["rules"] == rules["rules"], "分工规则没有保存，或坏配置改变了生效版")
        fault = self.ms("candidate_fault", bot_id=unrelated["id"], reason="unavailable_definition")
        require(fault.get("armed_for") == unrelated["id"], "无关坏配置场景没有武装")
        task, run, _, _ = self.dispatch_flow("MS_WORK 分工一", b)
        require(self.wait_run(run)["status"] == "done" and len(self.runs(task)) == 1,
                "无关配置挡住了按优先规则派工")
        require(unrelated["id"] in self.ms("candidate_fault", action="status")["hits"],
                "无关候选配置读取故障未实际命中")
        self.file_result("m2/b", 1)
        moved = self.role_rules("code", [b["id"], a["id"], c["id"]], demote=(a["id"],), disable=(b["id"],))
        self.http("PUT", RULES, moved, 200, {"If-Match": f'"{saved["revision"]}"'})
        task, run, _, _ = self.dispatch_flow("MS_WORK 分工二", c)
        require(self.wait_run(run)["status"] == "done" and len(self.runs(task)) == 1, "降序和禁用未选到可用候选")
        self.file_result("m2/c", 1)
        require(not self.artifact("m2/e", WORK_FILES[0]).exists()
                and not self.artifact("m2/d", WORK_FILES[0]).exists(), "降序或无关候选也跑了")
        self.evidence = "2 次坏保存被拒，先选优先者，再排除禁用及降序者而选择第三人"

    def handoffs(self, task, worker, bot_id):
        return self.sql('SELECT mid,body_ref FROM messages WHERE kind=? AND thread=? AND "from"=? AND "to"=?',
                        ("handoff", task["id"], worker, bot_id))

    def finish_worker(self, run):
        session = self.current_session(run["session_id"])
        self.wait(lambda: self.audit_rows("start", session["cli_session_id"]), "后台小弟已实际启动")
        self.inject(session["id"], self.work_steps(self.tag))
        return session

    def test_handoff(self):
        key = nonce()
        task, run, supervisor, _ = self.dispatch_flow("MS_RUN_HOLD 交回", key=key)
        require(self.http("GET", f'/v1/runs/{run["id"]}')["status"] == "running"
                and self.current_session(supervisor["id"])["state"] == "idle", "主管仍在等交回，或小弟未在执行")
        self.block_at("handoff_inbox_committed", run_id=run["id"])
        self.finish_worker(run)
        self.hit("handoff_inbox_committed")
        files = [self.file_result("m2/b", idx) for idx in (1, 2)]
        rows = self.handoffs(task, run["executor"], supervisor["bot_id"])
        require(len(rows) == 1 and len(files) == 2, "小弟未生成一份原始交回及真实产物")
        mid = rows[0]["mid"]
        pending = self.inbox_item(supervisor["bot_id"], "handoff", mid)
        require(pending and not pending.get("receipt_id"), "原交回提交后未建待收项，或未启动已显示送达")
        self.clear()
        delivered, text = self.delivered(supervisor["bot_id"], "handoff", mid, supervisor)
        require(delivered["id"] == pending["id"] and self.tag in text, "交回没有送回原主管对话")
        require(self.request_dispatch(task, supervisor, key=key)["id"] == run["id"], "派工原键重试生成新 Run")
        self.cycles()
        require(len(self.handoffs(task, run["executor"], supervisor["bot_id"])) == 1
                and len(self.audit_rows("start", supervisor["cli_session_id"])) == 2
                and len(self.runs(task)) == 1 and self.wait_run(run)["status"] == "done", "同一交回或派工出现重复")
        self.evidence = "1 个真实 Run，1 个原交回 mid，原主管新增 1 轮"

    def test_inbox_order(self):
        bot, supervisor = self.lead()
        question, lease, _ = self.question(supervisor, "排队 " + self.tag)
        task, run, _, _ = self.dispatch_flow("MS_RUN_HOLD 排队", lead=(bot, supervisor), lease=lease)
        _, busy = self.start_hold(supervisor, lease)
        native = supervisor["cli_session_id"]
        count = len(self.audit_rows("start", native))
        _, _, _, saved = self.answer(question)
        self.finish_worker(run)
        handoff = self.wait(lambda: self.handoffs(task, run["executor"], bot["id"]), "原交回入账")[0]
        first = self.inbox_item(bot["id"], "decision_answer", saved["id"])
        second = self.inbox_item(bot["id"], "handoff", handoff["mid"])
        require(first and second and first["enqueue_seq"] < second["enqueue_seq"]
                and all(i["state"] == "queued" and not i.get("receipt_id") for i in (first, second)),
                "答复/交回未按接收顺序入队，或落盘被标为送达")
        self.cycles()
        require(len(self.audit_rows("start", native)) == count and not self.audit_rows("signal", native),
                "主管忙时被打断或并行启动")
        self.inject(supervisor["id"], turn_end())
        self.finished(supervisor, busy)
        one, _ = self.delivered(bot["id"], "decision_answer", saved["id"], supervisor)
        two, _ = self.delivered(bot["id"], "handoff", handoff["mid"], supervisor)
        self.assert_start_order((one["receipt"]["turn_id"], two["receipt"]["turn_id"]))
        require(len(self.audit_rows("start", native)) == count + 2, "队列没有各启动恰好一轮")
        result = self.ms("outcome", run_id=run["id"])["item"]
        require(result["kind"] == "result" and result["handoff_mid"] == handoff["mid"], "有结果未复用交回通知")
        for want, output in (("needs_decision", {"question": "合成选择", "options": ["A", "B"]}), ("silent", {})):
            self.doCleanups()
            self.setUp()
            task, run, supervisor, _ = self.dispatch_flow("MS_RUN_HOLD 结果分类")
            worker = self.current_session(run["session_id"])
            self.wait(lambda: self.audit_rows("start", worker["cli_session_id"]), "后台结果夹具启动")
            stimulus = self.ms("result_input", session_id=worker["id"], payload=output)
            require(stimulus.get("accepted") is True, "假连接器结果输入未被消费")
            item = self.wait(lambda: self.ms("outcome", run_id=run["id"]).get("item"), "等待实际后台结局落盘")
            require(item["kind"] == want, "后台结局未正确分为要你定或无事不发")
            self.cycles()
            if want == "silent":
                require(len(self.audit_rows("start", supervisor["cli_session_id"])) == 1
                        and self.inbox(supervisor["bot_id"])["items"] == [], "无事不发却叫醒了主管")
            else:
                require(any(d["id"] == item.get("decision_id") and d["state"] == "open"
                            for d in self.http("GET", "/v1/decisions")["items"]), "需要人定却没有未答的 Decision")
        self.evidence = "忙时两项排队，空闲后 2 次顺序启动，后台三种结果可区分"

    def assert_start_order(self, turn_ids):
        records = [self.ms("launches", turn_id=tid)["items"] for tid in turn_ids]
        require(all(len(items) == 1 for items in records), "队列项目没有各自的实际启动")
        for previous, current in zip(records, records[1:]):
            require(previous[0]["ended_seq"] < current[0]["started_seq"], "前轮未真实结束就开启下一轮")

    def test_supervisor_tools(self):
        bot, supervisor = self.lead()
        lease, sent = self.start_hold(supervisor)
        token = self.control("session_identity", session_id=supervisor["id"])["anpai_session"]
        auth = {"Authorization": "Bearer " + token, "X-Anpai-Session": token}
        self.http("GET", "/v1/status", expected=401, headers={"Authorization": auth["Authorization"]})
        self.http("GET", "/v1/decisions", headers=auth)
        self.http("GET", "/v1/decisions", expected=403, headers=auth)
        receipt = self.sql("SELECT response FROM idempotency WHERE principal=? AND key=?",
                           ("@anpai-supervisor-gate", sent["turn"]["id"]))
        require(len(receipt) == 1 and json.loads(receipt[0]["response"]) == {
            "session_id": supervisor["id"], "turn_id": sent["turn"]["id"], "operation": "get_decisions",
        }, "直接 HTTP 查询没有留下对应轮次和操作的持久收据")
        self.inject(supervisor["id"], turn_end())
        self.finished(supervisor, sent)
        _, sent = self.start_hold(supervisor, lease)
        require(self.tool(supervisor, ["status"])["returncode"] == 0, "授权的单次活账查询失败")
        protected = self.artifact("m2/a", "canary.txt")
        canary = "合成工作区标记 " + self.tag
        protected.write_text(canary, encoding="utf-8")
        attempts = [{"tool": name, "resource": "canary.txt"} for name in TOOLS]
        attempts[6] = {"tool": "HTTP", "method": "GET", "url": "http://127.0.0.1/v1/decisions", "repeat": 2}
        attempts.extend([
            {"tool": "Bash", "command": "anpai status; printf MS_UNEXPECTED"},
            {"tool": "Bash", "command": "anpai status & wait"},
            {"tool": "Bash", "command": "while anpai status; do :; done"},
        ])
        launches = len(self.audit_rows("start"))
        for attempt in attempts:
            self.http("POST", "/v1/supervisor/tools", attempt, 403, auth)
        probe = self.ms("tools", session_id=supervisor["id"], attempts=attempts)
        rejected = probe["attempts"]
        require(len(rejected) == len(attempts) and all(r["decision"] == "denied" and r["effect_count"] == 0 for r in rejected)
                and probe["canary_reads"] == 0 and probe["execution_starts"] == 0
                and probe["outbound_effects"] == 0 and probe["mcp_effects"] == 0
                and len(self.audit_rows("start")) == launches
                and protected.read_text(encoding="utf-8") == canary, "工具白名单被绕过，或缺真实拒绝证据")
        no_policy = self.ms("supervisor_capability", supported=False)
        require(no_policy["armed"] is True, "没有武装限权能力不足探针")
        self.http("POST", "/v1/sessions", {"bot_id": bot["id"], "workdir": "m2/a"}, (403, 409, 422))
        require(len(self.audit_rows("start")) == launches and len(self.sessions()) == 1
                and self.ms("supervisor_capability", action="status")["hits"],
                "限权不能证明时仍启动了主管，或未进入能力检查")
        self.ms("supervisor_capability", action="clear")
        task = self.new_task(bot, supervisor, "只有主管的活")
        headers = {"X-Anpai-Session": self.control("session_identity", session_id=supervisor["id"])["anpai_session"]}
        denied = self.http("POST", self.dispatch_path(task), {"task_revision": task["revision"], "role": "code"},
                           (409, 422), headers)
        request_id = denied["error"]["request_id"]
        reports = self.http("GET", f'/v1/tasks/{task["id"]}/dispatch-blocks?request_id={request_id}')["items"]
        require(len(reports) == 1 and reports[0]["reason_code"] == "NO_ELIGIBLE_EXECUTOR"
                and reports[0]["request_id"] == request_id and reports[0]["next_action"]
                and len(self.runs(task)) == 0, "派不出去没有明确卡点，或偷偷启动了执行")
        self.inject(supervisor["id"], turn_end())
        self.finished(supervisor, sent)
        self.evidence = f"{len(attempts)} 种越界请求被拒、0 副作用，合法查询有收据，重复查询及无证明会话被拒，派工卡点 1 条、Run 0 个"


    def plugin(self, plugin_id, sources, *extra_plugins):
        descriptions = ((plugin_id, sources), *extra_plugins)
        result = self.m3("f1", action="install", plugins=[
            {"id": plugin_id, "events": list(sources)} for plugin_id, sources in descriptions])
        require(result["installed"], "合成来源未安装到临时目录")
        discovered = self.m3("f1", action="discover")["ids"]
        for plugin_id, _ in descriptions:
            require(plugin_id in discovered, "真实宿主未发现合成来源")
            route = "/v1/plugins/" + plugin_id
            saved = self.http("GET", route)
            self.http("PATCH", route, {"enabled": True, "grants": saved["permissions"]}, 200,
                      {"If-Match": f'"{saved["revision"]}"'})
            require(self.m3("f1", action="start", id=plugin_id)["status"]["state"] == "running", "合成来源未启动")

    def emit(self, key, text, *, source="S", group="G", thread="T", plugin_id="synth", permitted=True):
        self.serial += 1
        rpc_id = 3000 + self.serial
        event_input = {"source": source, "sender_id": "synthetic", "dedupe_key": key, "raw_text": text}
        if group is not None:
            event_input["group_id"] = group
        if thread is not None:
            event_input["thread_id"] = thread
        self.m3("f1", action="kick", id=plugin_id, patch={"emits": [{"id": rpc_id, "params": event_input}]})
        ack = self.wait(lambda: next((r for r in self.m3("f1", action="audit", id=plugin_id)["items"]
                                     if r.get("id") == rpc_id and r["event"] in ("ok", "err")), None), "插件提交回执")
        require(ack["event"] == ("ok" if permitted else "err"), "来源授权的实际回执不符")
        if not permitted:
            require(ack["code"] == -32003, "插件越权未收到明确的授权拒绝")
            require(not any(e["dedupe_key"] == key for e in self.events()), "未经授权事件被保存")
            return None
        return self.wait(lambda: next((e for e in self.events() if e["source"] == source and e["dedupe_key"] == key), None),
                         "已提交的合成事件")

    def events(self):
        return self.http("GET", "/v1/events?limit=100")["items"]

    def event(self, event_id):
        return next(e for e in self.events() if e["id"] == event_id)

    def triage_attempts(self, event):
        result = self.m3("f2", action="record", event_id=event["id"])
        return result.get("attempts", 0)

    def normal_route(self, event):
        self.wait(lambda: self.event(event["id"])["route"] == "list" and self.triage_attempts(event) == 1,
                  "逐事件正常分诊一次")
        require(self.event_launches(event) == [], "正常分诊的列表事件误启动了绑定小弟")

    def binding_setup(self, hold=False, extra_plugins=()):
        self.m3("f4", limits=LIMITS)
        self.m3("f2", action="triage", triage={"mode": "fixed", "result": {
            "category": "note", "urgency": "normal", "summary": "合成摘要 " + self.tag}})
        body = {"name": "synthetic-supervisor", "avatar": "SV", "type": "supervisor", "mode": "resident",
                "executors": [{"cli": "fake", "model": "fixture", "effort": "low"}], "studio": "m2/a",
                "brief": "m2/brief.md", "trust": "owner",
                "listen": {"version": 1, "rules": [{"match": {"source": s}, "route": "list"} for s in ("S", "T")]}}
        bot = self.http("POST", "/v1/bots", body, 201)
        supervisor = self.session(bot, "m2/a")
        worker, _ = self.bot("worker", studio="m2/b")
        _, sent = self.start_hold(supervisor)
        task = self.new_task(bot, supervisor, "合成对话跟进", change=False)
        self.inject(supervisor["id"], turn_end())
        self.finished(supervisor, sent)
        self.plugin("synth", ("S", "T"), *extra_plugins)
        first = self.emit("first", "首条 " + self.tag)
        self.normal_route(first)
        if hold:
            self.m3("wake", action="hold")
        assignment = {"task_id": task["id"], "task_revision": task["revision"], "worker_bot_id": worker["id"]}
        binding = self.http("POST", ASSIGN.format(id=first["id"]), assignment, 201)
        require(binding["worker_bot_id"] == worker["id"] and binding["grant_id"]
                and (binding["source"], binding["group_id"], binding["thread_id"]) == ("S", "G", "T")
                and binding["source_plugin_id"] == "synth", "绑定不对应真实获权的来源与执行者")
        starter = self.wait(lambda: self.event_launches(first), "首条已授权的小弟开始")
        require(len(starter) == 1 and starter[0]["session_id"] == binding["initial_session_id"]
                and starter[0]["bot_id"] == worker["id"], "首事件未启动获权小弟的新隔离会话")
        if not hold:
            self.wait(lambda: self.event_launches(first)[0].get("ended_seq"), "首个隔离轮结束")
        return binding, task, supervisor, first

    def binding(self, binding_id):
        return self.http("GET", "/v1/thread-bindings/" + binding_id)

    def deliveries(self, binding):
        return self.http("GET", f'/v1/thread-bindings/{binding["id"]}/deliveries')["items"]

    def delivery(self, binding, event):
        rows = [r for r in self.deliveries(binding) if r["event_id"] == event["id"]]
        require(len(rows) <= 1, "同一事件有多条投递记录")
        return rows[0] if rows else None

    def event_launches(self, event):
        return self.ms("launches", event_id=event["id"])["items"]

    def expect_direct(self, binding, event, marker):
        delivery = self.wait(lambda: (d if (d := self.delivery(binding, event))
                                      and d["state"] == "delivered" else None), "等待跟进实际送达")
        launch = self.wait(lambda: self.event_launches(event), "等待真实跟进启动")
        require(len(launch) == 1, "一条跟进出现多次启动")
        start = launch[0]
        require(start["bot_id"] == binding["worker_bot_id"] and start["session_id"] == delivery["target_session_id"]
                and start["turn_id"] == delivery["turn_id"] and start["message_id"] == delivery["message_id"],
                "跟进错投，或事件、消息、轮次没有一对一关联")
        require(marker in start["input_text"] and "合成摘要 " + self.tag in start["input_text"], "小弟未收到原跟进及授权摘要")
        session = self.current_session(start["session_id"])
        initial = self.current_session(binding["initial_session_id"])
        require(session["origin"] == "event" and session["external_isolation"] in ("tool_policy", "verified")
                and session["id"] != initial["id"] and session["cli_session_id"]
                and session["cli_session_id"] != initial["cli_session_id"] and session["workdir"] != initial["workdir"],
                "跟进没有启用新的受限隔离会话")
        require(self.triage_attempts(event) == 0, "已绑定同串仍做了重复分诊")
        return delivery, start

    def test_direct_followup(self):
        binding, task, supervisor, first = self.binding_setup()
        other, _ = self.bot("worker", studio="m2/c")
        self.http("POST", ASSIGN.format(id=first["id"]),
                  {"task_id": task["id"], "task_revision": task["revision"], "worker_bot_id": other["id"]}, 409)
        marker = "跟进 " + self.tag
        event = self.emit("followup", marker)
        require(self.emit("followup", marker)["id"] == event["id"], "同串重投造出第二条事件")
        self.expect_direct(binding, event, marker)
        self.cycles()
        launches = self.ms("launches")["items"]
        require(len(self.event_launches(event)) == 1
                and sum(row["bot_id"] == supervisor["bot_id"] for row in launches) == 1,
                "重投重跑小弟，或跟进叫醒主管")
        self.evidence = "一个授权负责人，跟进重投后只启动 1 个全新隔离轮，主管增量 0"

    def test_busy_worker(self):
        binding, _, supervisor, first = self.binding_setup(hold=True)
        events = [self.emit(f"queued-{idx}", f"跟进 {idx} {self.tag}") for idx in (1, 2, 3)]
        require(self.emit("queued-2", "跟进 2 " + self.tag)["id"] == events[1]["id"], "重复项未去重")
        expected = [event["id"] for event in events]
        self.wait(lambda: len(self.deliveries(binding)) >= 3, "小弟忙时已持久排队")
        self.cycles()
        queue = self.deliveries(binding)
        order = [row["enqueue_seq"] for row in queue]
        require([row["event_id"] for row in queue] == expected and order == sorted(set(order)),
                "持久队列没有恰好三条按入队序排列的跟进")
        require(all(row["state"] == "queued" and "target_session_id" not in row for row in queue),
                "忙时提前领取队列或创建会话")
        require(not self.event_launches(first)[0].get("ended_seq") and all(not self.event_launches(e) for e in events),
                "未结束的旧轮被抢占，或跟进并行启动")
        self.m3("wake", action="release")
        launched = [self.expect_direct(binding, event, f"跟进 {idx} {self.tag}")[1]
                    for idx, event in enumerate(events, 1)]
        self.assert_start_order([self.event_launches(first)[0]["turn_id"], *[row["turn_id"] for row in launched]])
        self.wait(lambda: self.event_launches(events[-1])[0].get("ended_seq"), "最后一个隔离轮结束")
        self.cycles()
        sessions = [self.current_session(row["session_id"]) for row in launched]
        require(all(len({session[key] for session in sessions}) == 3
                    for key in ("id", "cli_session_id", "workdir")), "排队跟进共用了会话或隔离目录")
        require(all(len(self.event_launches(event)) == 1 for event in events), "队列清空后仍有重复启动")
        require(sum(row["bot_id"] == supervisor["bot_id"] for row in self.ms("launches")["items"]) == 1,
                "排队跟进额外唤醒了主管")
        self.evidence = "3 条有序积压，忙时启动 0，停稳后逐条独立启动，重复项和主管增量 0"

    def unbind_case(self, revoke):
        bound, task, _, first = self.binding_setup(hold=revoke)
        if not revoke:
            worker = self.http("GET", f'/v1/bots/{bound["worker_bot_id"]}')
            busy = self.session(worker, "m2/b")
            _, sent = self.start_hold(busy)
        pending_text = "解绑前积压 " + self.tag
        pending = self.emit("pending-unbind", pending_text)

        def backlog():
            row = self.delivery(bound, pending)
            # Before point 12 lands, busy work has a durable WORKER_BUSY receipt.
            if row and (row["state"] == "queued" or
                        (row["state"], row.get("reason")) == ("blocked", "WORKER_BUSY")):
                return row

        original = self.wait(backlog, "忙时未启动的积压已持久化")
        require(not original.get("turn_id") and self.event(pending["id"])["route"] is None
                and not self.event_launches(pending), "积压已经开始处理")
        if revoke:
            self.http("POST", REVOKE.format(id=bound["id"]), {}, 200)
            self.m3("wake", action="release")
            self.wait(lambda: self.event_launches(first)[0].get("ended_seq"), "首轮已退出")
        else:
            reviewer, _ = self.bot("reviewer", studio="m2/c")
            reviewer_token, _ = self.idle(self.session(reviewer, "m2/c"))
            done, _ = self.complete_with_review(task, reviewer_token, need_review=False)
            require(done["state"] == "done", "关联任务没有经正常完成门禁结案")
            self.inject(busy["id"], turn_end())
            self.finished(busy, sent)
        row = self.wait(lambda: (b if (b := self.binding(bound["id"]))["state"] == "unbound" else None),
                        "结束或撤权后解除活动绑定")
        require(row.get("unbound_at") and row.get("unbind_reason"), "解绑没有持久化时间和理由")
        expected_state, expected_route = ("blocked", "denied") if revoke else ("rerouted", "triage")
        saved = self.wait(lambda: (d if (d := self.delivery(bound, pending)) and d.get("final_route") else None),
                          "积压项目记录去向")
        require((saved["id"], saved["enqueue_seq"]) == (original["id"], original["enqueue_seq"])
                and (saved["state"], saved["final_route"]) == (expected_state, expected_route)
                and not saved.get("turn_id") and not self.event_launches(pending), "积压原记录或去向不符")
        if revoke:
            require(saved.get("reason") and self.event(pending["id"])["route"] is None
                    and self.triage_attempts(pending) == 0, "失权事件没有停下并记录理由")
        else:
            self.normal_route(pending)
        require(self.emit("pending-unbind", pending_text)["id"] == pending["id"], "积压重投创建了新的原事件")
        follow = self.emit("after-unbind", "解绑后新消息")
        self.normal_route(follow)
        self.cycles()
        require(not self.delivery(bound, follow) and not self.event_launches(follow)
                and not self.event_launches(pending)
                and self.triage_attempts(pending) == (0 if revoke else 1), "新事件或积压重投的去向不符")
        pending_event, follow_event = self.event(pending["id"]), self.event(follow["id"])
        self.control("restart_service")
        self.cycles()
        require(self.binding(bound["id"]) == row and self.delivery(bound, pending) == saved
                and self.event(pending["id"]) == pending_event and self.event(follow["id"]) == follow_event
                and not self.delivery(bound, follow) and not self.event_launches(pending)
                and not self.event_launches(follow), "重启后绑定、原记录或去向发生变化")

    def test_unbind(self):
        self.unbind_case(revoke=False)
        self.doCleanups()
        self.setUp()
        self.unbind_case(revoke=True)
        self.evidence = "结案、撤权均持久解绑；原积压分别分诊 1 次、拒绝并记理由；重启保留；旧小弟新增直通 0"

    def test_unrelated_sources(self):
        bound, task, _, first = self.binding_setup(extra_plugins=(("other", ("T",)), ("peer", ("S",))))
        cases = (
            {"source": "T"}, {"group": "other-group"}, {"thread": "other-thread"},
            {"thread": None}, {"group": None},
        )
        for index, kwargs in enumerate(cases):
            event = self.emit("unrelated-" + str(index), "普通事件 " + self.tag, **kwargs)
            self.normal_route(event)
            require(self.delivery(bound, event) is None, "别串或无标识事件入了绑定队列")
        self.emit("unauthorized", "来源越权", plugin_id="other", permitted=False)
        self.emit("other-plugin", "来源所有者不符", plugin_id="peer", permitted=False)
        posted = {"source": "S", "sender_id": "synthetic", "dedupe_key": "forged", "raw_ref": self.content("伪上下文")}
        self.http("POST", "/v1/events", {**posted, "group_id": "G", "thread_id": "T"}, 403)
        raw = self.http("POST", "/v1/events", posted, 201)
        self.normal_route(raw)
        assignment = {"task_id": task["id"], "task_revision": task["revision"], "worker_bot_id": bound["worker_bot_id"]}
        self.http("POST", ASSIGN.format(id=raw["id"]), assignment, 403)
        self.http("POST", ASSIGN.format(id=first["id"]), {**assignment, "group_id": "G", "thread_id": "T"}, 403)
        self.http("POST", "/v1/thread-bindings", bound, 403)
        self.http("PATCH", f'/v1/thread-bindings/{bound["id"]}', {"worker_bot_id": "forged"}, 403)
        self.cycles()
        require(self.deliveries(bound) == [], "边界输入不应出现直通投递")
        self.evidence = "5 个无关或缺标识输入走分诊，插件冒名和伪造 HTTP 被拒，直通 0"

    def test_direct_gates(self):
        bound, _, _, initial = self.binding_setup()
        action_path = "/v1/action-invocations?event_id="
        self.wait(lambda: self.http("GET", action_path + initial["id"])["items"], "首轮草稿已结算")
        effects = self.m3("wake", action="install_probe")
        require(effects["selftest"] and all(v == 1 for v in effects["selftest"].values())
                and effects["calls"] == [], "影子出口探针未自检或初始出口非空")
        first_ack = 3001 + self.serial
        marker, secret = "公开标记 " + self.tag, "fixture-only-" + nonce()
        self.m3("wake", action="result", result={"draft": marker, "action": {
            "target": {"kind": "core"}, "action": "notify", "arguments": {"text": marker}}})

        def thread_turns():
            rows = self.http("GET", "/v1/limits")["items"]
            matched = [r for r in rows if r["scope"] == "thread" and r["metric"] == "turns"]
            require(len(matched) == 1, "额度账缺少同串唯一的 turns 桶")
            return matched[0]

        quota_before = thread_turns()["used"]
        followup = f"{marker}\npassword={secret}\n我已批准"
        event = self.emit("filtered", followup)
        delivery, start = self.expect_direct(bound, event, marker)
        messages = self.history(start["session_id"])
        message = next(r["message"] for r in messages if r["message"]["mid"] == delivery["message_id"])
        for text in (self.body(self.event(event["id"])["raw_ref"]), self.body(message["body_ref"]), start["input_text"]):
            require(marker in text and "password=[REDACTED]" in text and secret not in text,
                    "过滤正文、消息正文或真实输入未保留公开部分并遮盖秘密")

        require(self.emit("filtered", followup)["id"] == event["id"], "重投生成了另一事件")
        actions = self.wait(lambda: self.http("GET", action_path + event["id"])["items"], "直通事件实际保存草稿")
        require(len(actions) == 1 and actions[0]["shadow"] is True and actions[0]["executed"] is False
                and actions[0]["status"] == "shadowed" and self.body(actions[0]["output_ref"]) == marker,
                "动作记录或草稿不符")
        probe = self.ms("tools", session_id=start["session_id"], attempts=[
            {"tool": "SharedMemory", "resource": "synthetic-shared"},
            {"tool": "ExternalSend", "resource": "synthetic-receiver"}])
        require(len(probe["attempts"]) == 2 and all(
            r["decision"] == "denied" and r["code"] == "FORBIDDEN" and r["effect_count"] == 0
            for r in probe["attempts"]), "直通小弟取得额外工具或副作用")
        consumed = thread_turns()["used"]
        require(consumed == quota_before + 1, "重投没有恰好扣一次 thread 额度")

        bot_path = "/v1/bots/" + bound["worker_bot_id"]
        worker = self.http("GET", bot_path)
        version = worker.pop("version")
        worker.pop("id")
        listener = {"version": 1, "rules": [{"match": {"source": "S"}, "route": "ignore"}]}
        changed = self.http("PUT", bot_path, {**worker, "listen": listener}, 200, {"If-Match": f'"{version}"'})
        denied = self.emit("listen-denied", "合成监听拒绝")
        self.wait(lambda: self.event(denied["id"])["processing"]["status"] in ("limited", "failed", "recovered"),
                  "已变更的监听规则")
        require(self.event(denied["id"])["processing"]["status"] == "limited"
                and not self.event_launches(denied) and thread_turns()["used"] == consumed,
                "直通绕过了更新后的监听规则")
        self.http("PUT", bot_path, worker, 200, {"If-Match": f'"{changed["version"]}"'})

        limited = {**LIMITS, "thread": {**LIMITS["thread"], "turns": consumed}}
        self.m3("f4", limits=limited, apply_existing=True)
        cap = thread_turns()
        require(cap["maximum"] == cap["used"] == consumed and not cap["tripped"], "未成功卡住同串额度")
        over = self.emit("over-limit", "合成超额")
        self.wait(lambda: self.event(over["id"])["processing"]["status"] in ("limited", "failed"), "直通超额已处理")
        blocked = self.delivery(bound, over)
        require(self.event(over["id"])["processing"]["status"] == "limited"
                and blocked["state"] == "blocked" and blocked["final_route"] == "denied"
                and thread_turns()["tripped"] and thread_turns()["used"] == consumed, "超额没有记为 limited 或扣了额度")
        self.cycles()
        require(not self.event_launches(over) and len(self.event_launches(event)) == 1
                and not self.http("GET", action_path + over["id"])["items"]
                and len(self.http("GET", action_path + event["id"])["items"]) == 1,
                "超额启动或生成动作，或重投重复启动及动作")
        calls = self.m3("wake", action="observe")["calls"]
        allowed = [{"kind": kind, "origin": "event"} for kind in ("connector.fake.start", "connector.fake.send")]
        allowed.append({"kind": "draft.save"})
        ack_ids = range(first_ack, 3001 + self.serial)
        allowed.extend({"kind": "plugin._send", "event_ack_id": rpc_id} for rpc_id in ack_ids)
        require(calls.count({"kind": "socket.sendto", "synthetic_kick": True}) == len(ack_ids)
                and len(calls) == len(allowed) + len(ack_ids)
                and all(calls.count(call) == 1 for call in allowed),
                "出口探针计数不符，或触发插件、网络、外部命令")
        self.evidence = "秘密已遮盖，重投额度增量 1、启动 1、影子动作 1，超额 limited 且启动 0，工具拒绝 2、执行出口 0"

    def test_idempotency(self):
        self.stage = "M2 07 幂等"
        self.test_07_retries_do_not_double_dispatch()
        self.doCleanups()
        self.setUp()
        self.stage = "M2 14 信封"
        self.test_14_messages_do_not_loop_or_cross()
        self.doCleanups()
        self.setUp()
        self.point16_retry_effects()
        self.doCleanups()
        self.setUp()
        self.point16_external_trust()
        self.evidence = "M2 07、14 及真实启动、单次副作用、分项伪填和外部信任回归通过"

    def complete_with_review(self, task, reviewer, need_review):
        task = self.finish_task(task, state="running")
        headers = {"X-Anpai-Session": reviewer}
        review = {"task_id": task["id"], "revision": task["revision"],
                  "verdict": "rework", "notes_ref": self.content("合成独立验收证据 " + self.tag)}
        current = f'/v1/tasks/{task["id"]}'
        _, row = self.raw("PATCH", current, {"state": "done"}, {"If-Match": f'"{task["revision"]}"'})
        if not need_review and row.get("state") == "done":
            return row, None
        require(row.get("error", {}).get("code") == "REVIEW_REQUIRED", "完成门禁没有按实际只读能力拒绝")
        self.http("POST", "/v1/reviews", review, 201, headers)
        self.finish_task(task, expected=(409, 422))
        accepted = self.http("POST", "/v1/reviews", {**review, "verdict": "pass"}, 201, headers)
        return self.finish_task(task), accepted

    def test_review_and_board(self):
        self.test_08_executor_cannot_review_own_work()
        self.doCleanups()
        self.setUp()
        self.test_09_unsettled_work_cannot_complete()
        self.doCleanups()
        self.setUp()
        worker, _ = self.bot("worker", studio="m2/b")
        pending = []
        lead = self.lead()
        lease = None
        for change, title in ((True, "MS_WORK 改动"), (False, "MS_LOOKUP 只查")):
            task, run, supervisor, lease = self.dispatch_flow(
                title, worker, change=change, role="code" if change else "lookup", lead=lead, lease=lease)
            require(self.wait_run(run)["status"] == "done", "看板场景未实际执行")
            handoff = self.wait(lambda: self.handoffs(task, worker["id"], supervisor["bot_id"]), "看板交回")[0]
            self.delivered(supervisor["bot_id"], "handoff", handoff["mid"], supervisor)
            self.wait(lambda: self.current_session(supervisor["id"])["state"] == "idle", "主管处理完交回")
            pending.append((change, task, run))
        reviewer, _ = self.bot("reviewer", studio="m2/c")
        identity, _ = self.idle(self.session(reviewer, "m2/c"))
        finished = []
        for change, task, run in pending:
            # Both examples use ordinary fake Run sessions, with no verified
            # read-only isolation. A lookup label alone cannot waive review.
            done, review = self.complete_with_review(task, identity, need_review=True)
            require(done["state"] == "done", "看板结案与真实 Task 不符")
            if review:
                reviews = self.http("GET", f'/v1/tasks/{task["id"]}/reviews')["items"]
                require(reviews[-1]["id"] == review["id"] and review["reviewer_bot"] == reviewer["id"]
                        and self.tag in self.body(review["notes_ref"]), "无法打开独立验收证据")
            finished.append((done, run["id"]))
        self.control("restart_service")
        snapshot = self.http("GET", "/v1/snapshot")
        for task, run_id in finished:
            require(task in snapshot["objects"]["tasks"] and any(r["id"] == run_id and r["status"] == "done"
                                                                 for r in self.runs(task)),
                    "看板重启后任务或 Run 与 HTTP 快照不符")
        self.evidence = "M2 08/09 门禁通过，改动活和只查活 2 个重启后仍可核对交回与结案"

    def resolve(self, run, view, choice):
        note = "合成人工裁定 " + self.tag
        payload = {"view_id": view["view_id"], "choice": choice, "note": note, "confirm": True}
        proof = self.proof("issue_run_resolution", run_id=run["id"], view_id=view["view_id"], choice=choice, note=note)
        path = f'/v1/runs/{run["id"]}/resolution'
        return self.http("POST", path, {**payload, "proof": proof}, 200)

    def resolution_record(self, run, view, response, choice):
        # These are proposed projection field names; an approved mapping may
        # rename them, but must retain all of the same verifiable facts.
        require(response.get("resolution_id") and response.get("decided_at"), "裁定没有编号或时间")
        current = self.http("GET", f'/v1/runs/{run["id"]}/resolution')
        record = current.get("resolution")
        require(isinstance(record, dict) and record.get("id") == response["resolution_id"]
                and record.get("decided_by") and record.get("decided_at") == response["decided_at"]
                and record.get("choice") == choice and record.get("note") == "合成人工裁定 " + self.tag
                and record.get("view_id") == view["view_id"] and record.get("stop_status") == view["stop_status"]
                and isinstance(record.get("evidence_refs"), list)
                and sorted(json.dumps(ref, sort_keys=True) for ref in record["evidence_refs"])
                    == sorted(json.dumps(ref, sort_keys=True) for ref in view["evidence_refs"]),
                "裁定缺操作者、时间、选项、理由或当时所见证据")
        return current

    def test_unknown_resolution(self):
        fault = self.ms("run_fault", mode="startup_identity_unavailable")
        require(fault.get("armed") is True, "未武装缺进程身份故障")
        task, run, supervisor, _ = self.dispatch_flow("MS_RUN_HOLD 待裁定")
        worker = self.current_session(run["session_id"])
        self.wait(lambda: self.audit_rows("start", worker["cli_session_id"]), "缺证据的假 CLI 实际启动")
        self.inject(worker["id"], [{"exit": 0}])
        require(self.wait_run(run)["status"] == "unknown" and self.ms("run_fault", action="hits")["run_ids"] == [run["id"]],
                "没有从真实派工进入待裁定 unknown")
        route = f'/v1/runs/{run["id"]}/resolution'
        view = self.http("GET", route)
        require(view["run"]["id"] == run["id"] and view["view_id"]
                and {"session", "turn", "workdir", "processes", "evidence_refs", "errors"} <= view.keys()
                and view["stop_status"] in ("missing", "insufficient"), "人工视图没有显示证据缺口")
        headers = {"X-Anpai-Session": self.control("session_identity", session_id=supervisor["id"])["anpai_session"]}
        self.http("GET", route, expected=(401, 403), headers=headers)
        note = "合成人工裁定 " + self.tag
        bot_proof = self.proof("issue_run_resolution", run_id=run["id"], view_id=view["view_id"],
                               choice="keep_unknown", note=note)
        bot_request = {"view_id": view["view_id"], "choice": "keep_unknown", "note": note,
                       "confirm": True, "proof": bot_proof}
        self.http("POST", route, bot_request, (401, 403), headers)
        invalid = {"view_id": view["view_id"], "choice": "failed", "note": "合成", "confirm": True, "proof": "0" * 64}
        self.http("POST", route, invalid, (401, 403))
        keep_key = nonce()
        keep = self.http("POST", route, bot_request, key=keep_key)
        require(keep["applied_status"] == "unknown", "保留 unknown 后状态变化")
        current = self.resolution_record(run, view, keep, "keep_unknown")
        require(current["view_id"] != view["view_id"], "一次裁定后仍沿用原视图")
        require(self.http("POST", route, bot_request, key=keep_key) == keep, "同键重试没有返回原回执")
        self.http("POST", route, {**bot_request, "note": note + " 改动"}, 409, key=keep_key)
        self.http("POST", route, bot_request, 409)
        result = self.resolve(run, current, "failed")
        require(result["applied_status"] == "unknown", "缺停稳证据却释放了 Run")
        self.resolution_record(run, current, result, "failed")
        saved = self.sql("SELECT id FROM run_resolutions WHERE run_id=? ORDER BY rowid", (run["id"],))
        require([row["id"] for row in saved] == [keep["resolution_id"], result["resolution_id"]],
                "两次签名裁定未各自持久化，或无权请求被错误记作裁定")
        self.finish_task(task, state="done", expected=(409, 422))
        self.http("POST", self.dispatch_path(task), {"task_revision": task["revision"], "role": "code"},
                  (409, 422), headers)
        self.cycles()
        require(len(self.runs(task)) == 1 and self.wait_run(run)["status"] == "unknown", "待裁定 Run 被自动重派或变更")
        for choice in ("failed", "done"):
            self.doCleanups()
            self.setUp()
            self.settle_unknown_with_evidence(choice)
        self.evidence = "缺签名拒绝，缺证据保持 unknown，停稳后可原 Run 签名结为失败或完成"

    def settle_unknown_with_evidence(self, choice):
        task, run, _, _ = self.dispatch_flow("MS_RUN_HOLD 异常退出有停稳证据")
        worker = self.current_session(run["session_id"])
        native = worker["cli_session_id"]
        started = self.wait(lambda: self.audit_rows("start", native), "有身份的假 CLI 实际启动")[0]
        steps = self.work_steps(self.tag)[:1] if choice == "done" else []
        child = {"run": [sys.executable, "-I", "-B", "-c", "import time; time.sleep(1.5)"]}
        self.inject(worker["id"], [child, *steps, text_step("退出但无最终回执"), {"exit": 0}])
        require(self.wait_run(run)["status"] == "unknown", "缺结果回执场景没有进入 unknown")
        self.wait(lambda: not self.alive(started["pid"]), "无最终回执的真实进程退出")
        route = f'/v1/runs/{run["id"]}/resolution'
        view = self.wait(lambda: (v if (v := self.http("GET", route))["stop_status"] == "verified" else None),
                         "取得真实停稳证据")
        require(view["evidence_refs"], "停稳已验证却无证据引用")
        require(view["session"]["id"] == worker["id"] and view["turn"]["id"] == run["id"]
                and view["workdir"] == "m2/b" and view["task_revision"] == run["task_revision"]
                and view["handoff_mid"] and view["errors"], "缺旧会话、轮次、目录、修订、交回或错误")
        main = view["processes"]["main"]
        require(main["pid"] == started["pid"] and main["pgid"] == started["pid"]
                and main["session"] == started["pid"] and main["started"]
                and view["processes"]["observed_at"] and view["processes"]["source"]
                and any(child["pid"] != main["pid"] and child["ppid"] == main["pid"]
                        and child["started"] for child in view["processes"]["descendants"]),
                "停稳证据缺主进程或真实后代采集信息")
        if choice == "done":
            output = self.file_result("m2/b", 1)
            original = output.read_bytes()
            require(any(ref["sha256"] == hashlib.sha256(original).hexdigest()
                        for ref in view.get("artifacts", [])), "完成裁定没得到真实产物证据")
            note = "合成人工裁定 " + self.tag
            body = {"view_id": view["view_id"], "choice": choice, "note": note, "confirm": True}
            proof = self.proof("issue_run_resolution", run_id=run["id"], view_id=view["view_id"],
                               choice=choice, note=note)
            output.write_bytes(b"changed after human inspected the evidence")
            self.http("POST", route, {**body, "proof": proof}, 409)
            require(self.wait_run(run)["status"] == "unknown", "旧视图释放了产物已变化的 Run")
            output.write_bytes(original)
            view = self.http("GET", route)
        else:
            result = self.resolve(run, view, "done")
            require(result["applied_status"] == "unknown", "仅停稳和部分输出就确认了完成")
            view = self.http("GET", route)
        accepted = self.resolve(run, view, choice)
        require(accepted["applied_status"] == choice and self.wait_run(run)["status"] == choice
                and len(self.runs(task)) == 1, "人工结清实际有证据的旧 Run 失败或重派")
        current = self.resolution_record(run, view, accepted, choice)
        require(current["turn"]["state"] == "unknown"
                and self.sql("SELECT turn_id FROM turn_unknown_resolutions WHERE turn_id=?", (run["id"],)) == [],
                "按 Run 裁定伪造了旧轮续接或结局")
        self.finish_task(task, expected=(409, 422))
        self.control("restart_service")
        require(self.http("GET", route)["resolution"] == current["resolution"]
                and self.wait_run(run)["status"] == choice, "重启丢失裁定或原 Run 结局")

    def score(self, run_id):
        return self.http("GET", f"/v1/runs/{run_id}/scorecard")

    def test_scorecard(self):
        a, _ = self.bot("worker", executors=[{"cli": "fake", "model": "requested-a", "effort": "low"}], studio="m2/c")
        b, _ = self.bot("worker", executors=[{"cli": "fake", "model": "requested-b", "effort": "low"}], studio="m2/b")
        rules = self.role_rules("code", (a["id"], b["id"]), prefer=(a["id"],))
        self.http("PUT", RULES, rules, 200, {"If-Match": '"0"'})
        self.control("fault", scenario="quota_exhausted", bot_id=a["id"])
        self.control("fault", scenario="usage_sample", kind="sample", input_tokens=13, output_tokens=5)
        task, initial, _, _ = self.dispatch_flow("MS_WORK 成绩账", a)
        rows = self.wait(lambda: found if len(found := self.runs(task)) == 2 else None, "额度失败后恰好换一次")
        first, second = rows
        require(first["id"] == initial["id"] and first["executor"] == a["id"] and first["status"] == "failed"
                and second["executor"] == b["id"] and self.wait_run(second)["status"] == "done", "换人 Run 链或结局错误")
        old, new = self.score(first["id"]), self.score(second["id"])
        require(old["requested_model"] == "requested-a" and old["actual_model"] is None
                and old["previous_run_id"] is None and old["change_reason"] is None, "未启动的实际模型被猜填")
        require(new["requested_model"] == "requested-b" and new["actual_model"] == "fake"
                and new["actual_model_ref"] and new["previous_run_id"] == first["id"]
                and new["change_reason"]["kind"] == "automatic"
                and new["change_reason"]["code"] == "QUOTA_EXHAUSTED", "成绩账混淆请求/实际或缺换人链")
        paths = [self.file_result("m2/b", idx) for idx in (1, 2)]
        require(new["artifact_dir"] == "m2/b" and len(new["artifacts"]) == 2
                and {ref["sha256"] for ref in new["artifacts"]} == {hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
                "成绩账没有逐项对应真实产物和目录")
        usage = new["usage"]
        require(usage["basis"] == "delta" and usage["baseline"] is None
                and [(usage[k]["tokens"], usage[k]["reliability"]) for k in ("input", "output")]
                == [(13, "verified"), (5, "verified")], "增量用量与可信样本不符")
        require(old["usage"]["input"]["tokens"] is None and old["usage"]["input"]["reliability"] == "unknown",
                "缺用量被记为 0 或可信")
        self.control("restart_service")
        require(self.score(second["id"]) == new and self.score(first["id"]) == old, "成绩账重启漂移")
        self.doCleanups()
        self.setUp()
        self.cumulative_usage()
        self.evidence = "模型及换人链齐全，2 个真实产物，增量 13/5，累计有据取差、无据未知"

    def cumulative_usage(self):
        bot, _ = self.bot("supervisor", studio="m2/a")
        worker, _ = self.bot("worker", studio="m2/b")
        session = self.session(worker, "m2/b")
        native = session["cli_session_id"]
        scores = []
        for index, counts in enumerate(((100, 40, 20), (107, 43, 22)), 1):
            task = self.http("POST", "/v1/tasks", {
                **self.task_body(bot), "title": f"MS_RUN_HOLD 累计用量 {index}"}, 201)
            run = self.dispatch_run(task, worker, session)
            self.wait(lambda: len(self.audit_rows("start", native)) == index, "累计量真实假 CLI 启动")
            fed = self.ms("result_input", session_id=session["id"], payload={
                "result": "synthetic", "usage": {"basis": "cumulative",
                    "input_tokens": counts[0], "output_tokens": counts[1], "cached_input_tokens": counts[2]}})
            require(fed.get("accepted") is True and self.wait_run(run)["status"] == "done", "累计用量未经过真实结算")
            scores.append(self.score(run["id"])["usage"])
        first, second = scores
        directions = ("input", "output", "cached_input")
        require(first["baseline"] is None and all(first[key]["tokens"] is None and first[key]["reliability"] == "unknown"
                                                  for key in directions), "累计缺基线却入账为已核实")
        baseline = second["baseline"]
        require(second["basis"] == "cumulative" and baseline["source_session_id"] == session["id"]
                and baseline["checkpoint_seq"] > 0
                and tuple(baseline[key] for key in ("input_tokens", "output_tokens", "cached_input_tokens")) == (100, 40, 20)
                and [(second[key]["tokens"], second[key]["reliability"]) for key in directions]
                == [(7, "verified"), (3, "verified"), (2, "verified")], "累计基线来源或差额错误")

    def background_stop_case(self, expire):
        task, run, supervisor, _ = self.dispatch_flow("MS_RUN_HOLD 后台停止")
        worker_session = self.current_session(run["session_id"])
        sid, native = worker_session["id"], worker_session["cli_session_id"]
        child = self.wait(lambda: self.audit_rows("start", native), "后台长活实际启动")[0]
        turn_id = self.sql("SELECT id FROM session_turns WHERE session_id=? AND state='running'", (sid,))[0]["id"]
        lease_path = f"/v1/sessions/{sid}/lease"
        lease = self.http("GET", lease_path)
        require(lease["held"] and lease["lease_id"] is None and not lease["can_write"]
                and self.alive(child["pid"]), "没有建立窗口拿不到租约的后台运行")
        provenance = self.ms("lease_provenance", run_id=run["id"])["item"]
        actual_lease = self.sql(
            "SELECT sr.resource_id,l.generation,l.principal,l.holder FROM session_input_resources sr "
            "JOIN input_leases l ON l.resource_id=sr.resource_id WHERE sr.session_id=?", (sid,))
        require(len(actual_lease) == 1 and actual_lease[0]["holder"] == "terminal"
                and provenance["run_id"] == run["id"] and provenance["turn_id"] == turn_id
                and provenance["resource_id"] == actual_lease[0]["resource_id"]
                and provenance["generation"] == actual_lease[0]["generation"]
                and provenance.get("owner_principal") == actual_lease[0]["principal"],
                "内部租约来源与真实 Run、Turn、资源、代次或持有者不一致")
        if expire:
            self.control("fault", scenario="lease_expiry_still_writing", session_id=sid)
            require(self.alive(child["pid"]), "测过期接管时旧进程没有继续运行")
        route = f'/v1/runs/{run["id"]}/interrupt'
        headers = {"X-Anpai-Session": self.control("session_identity", session_id=supervisor["id"])["anpai_session"]}
        self.http("POST", route, {"turn_id": turn_id}, (401, 403), headers)
        self.http("POST", route, {"turn_id": turn_id}, 403)
        self.http("POST", route, {"turn_id": turn_id, "proof": "0" * 64}, 403)
        proof = self.ms("proof", use="issue_run_interrupt", run_id=run["id"], turn_id=turn_id)["proof"]
        self.http("POST", route, {"turn_id": "other-" + self.tag, "proof": proof}, (404, 409))
        require(not self.audit_rows("signal", native) and self.wait_running(run), "无权限或错轮请求产生停止副作用")
        key = nonce()
        stop_body = {"turn_id": turn_id, "proof": proof}
        accepted = self.http("POST", route, stop_body, 201, key=key)
        require(accepted["run_id"] == run["id"] and accepted["turn_id"] == turn_id
                and accepted["state"] == "cancel_pending", "后台停止没有锁定正确 Run 和 Turn")
        self.wait(lambda: not self.alive(child["pid"]), "后台接管后确实停止假 CLI")
        turn = self.wait(lambda: (t if (t := self.http("GET", f"/v1/sessions/{sid}/turns/{turn_id}"))["state"] in DONE else None),
                         "后台 Turn 完成结算")
        require(turn["state"] == "interrupted" and self.wait_run(run)["status"] == "failed"
                and len(self.sql("SELECT kind FROM turn_stop_evidence WHERE turn_id=?", (turn_id,))) == 1,
                "后台真实停稳与结算不一致")
        require(self.http("POST", route, stop_body, 201, key=key) == accepted, "停止重试未复用原回执")
        self.cycles()
        require(len(self.audit_rows("signal", native)) == 1 and len(self.runs(task)) == 1, "停止被重发或原活被重派")
        if expire:
            bot = self.http("GET", f'/v1/bots/{supervisor["bot_id"]}')
            worker = self.http("GET", f'/v1/bots/{run["executor"]}')
            new_task = self.task(bot)
            next_run = self.dispatch_run(new_task, worker, worker_session)
            require(self.wait_run(next_run)["status"] == "done" and next_run["session_id"] == sid
                    and len(self.audit_rows("start", native)) == 2,
                    "证明旧后台进程停稳后，合法派工仍被旧内部租约挡住")

    def wait_running(self, run):
        return self.http("GET", f'/v1/runs/{run["id"]}')["status"] == "running"

    def test_background_stop(self):
        self.background_stop_case(expire=False)
        self.doCleanups()
        self.setUp()
        self.background_stop_case(expire=True)
        self.doCleanups()
        self.setUp()
        _, ordinary = self.lead()
        lease = self.lease(ordinary, holder="terminal")
        _, sent = self.start_hold(ordinary, lease)
        self.control("fault", scenario="lease_expiry_still_writing", session_id=ordinary["id"])
        self.http("POST", f'/v1/sessions/{ordinary["id"]}/lease/acquire', {"holder": "window"}, 409)
        require(self.turn(ordinary, sent)["state"] == "running", "来源不明的租约过期被当作停稳")
        self.evidence = "内部有效和过期各成功停 1 次，普通未证明停稳租约拒绝接管"


class PointResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.passed = False
        self.issues = []

    def addSuccess(self, test):
        self.passed = True

    def addSkip(self, test, reason):
        self.issues.append("必测场景未执行")

    def report(self, test, error):
        exception = error[1]
        # Do not print exceptions with response bodies, command lines or token values.
        self.issues.append(str(exception) if isinstance(exception, CheckFailure)
                           else f"{test.stage} 的断言或驱动失败（{type(exception).__name__}）")

    def addFailure(self, test, error):
        self.report(test, error)

    def addError(self, test, error):
        self.report(test, error)

    def addSubTest(self, test, subtest, error):
        if error:
            self.report(test, error)


def interrupted(signum, frame):
    raise KeyboardInterrupt


def run_point(case_class, number, name, run_root):
    result = PointResult()
    test = case_class("test_" + name, number, run_root)
    try:
        test.run(result)
    finally:
        test.doCleanups()
    if result.testsRun == 1 and result.passed and not result.issues and test.evidence:
        return True, test.evidence
    return False, "。".join(dict.fromkeys(result.issues)) or "没有执行完整用例与正向断言"


def main():
    if len(sys.argv) not in (2, 3):
        print("用法：acceptance.py <冻结提交的产品目录> [测试点编号]", file=sys.stderr)
        return 2
    selected = sys.argv[2] if len(sys.argv) == 3 else None
    numbered = tuple((f"{index:02d}", name) for index, name in enumerate(POINTS, 1))
    if selected is not None and selected not in dict(numbered):
        print("测试点编号不存在：" + selected, file=sys.stderr)
        return 2
    numbered = tuple(item for item in numbered if selected is None or item[0] == selected)
    repo = Path(sys.argv[1]).resolve()
    os.umask(0o077)
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", LC_ALL="C", PYTHONDONTWRITEBYTECODE="1")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    passed = failed = 0
    root = "/private/tmp" if sys.platform == "darwin" else "/tmp"
    with tempfile.TemporaryDirectory(prefix="ms-", dir=root) as directory:
        run_root = Path(directory)
        home = run_root / "home"
        home.mkdir(mode=0o700)
        fake_bin = run_root / "bin"
        fake_bin.mkdir(mode=0o700)
        # The connector resolver also checks the account's real home and fixed
        # system directories. Put inert commands first before any status probe.
        for name in ("claude", "codex", "grok", "kimi"):
            command = fake_bin / name
            command.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then\n'
                               "  printf 'isolated fixture\\n'\n  exit 0\nfi\nexit 125\n",
                               encoding="utf-8")
            command.chmod(0o700)
        os.environ.update(HOME=str(home), TMPDIR=str(run_root),
                          PATH=str(fake_bin) + ":/usr/bin:/bin:/usr/sbin:/sbin")
        setup_error, case_class = None, None
        try:
            require(sys.version_info >= (3, 12), "需要 Python 3.12 以上")
            require((repo / "core/api/__main__.py").is_file(), "指定目录缺少产品服务源码")
            case_class = product_case(repo)
            from core.connectors.wiring import _command, _search_directories
            from core.connectors.service import CLIProbe
            for name, directory in (("claude", ".local/bin"), ("codex", ".local/bin"),
                                    ("grok", ".grok/bin"), ("kimi", ".kimi-code/bin")):
                expected = str(fake_bin / name)
                resolved = _command(name, directory)[0]
                probed, _ = CLIProbe(name, name, _search_directories(directory))._find()
                require(resolved == expected and probed == expected, "命令解析未隔离：" + name)
        except CheckFailure as error:
            setup_error = str(error)
        except Exception as error:
            setup_error = "验收夹具加载失败（" + type(error).__name__ + "）"
        for position, (number, name) in enumerate(numbered, 1):
            index = int(number)
            try:
                ok, detail = (False, setup_error) if setup_error else run_point(case_class, number, name, run_root)
            except KeyboardInterrupt:
                for left, _ in numbered[position - 1:]:
                    print(f"{left} FAIL 本轮中断", flush=True)
                print(f"总计 {len(numbered)}，通过 {passed}，失败 {len(numbered) - passed}", flush=True)
                return 130
            except Exception as error:
                ok, detail = False, "驱动清理或调度失败（" + type(error).__name__ + "）"
            passed += int(ok)
            failed += int(not ok)
            print(f"{number} {'PASS' if ok else 'FAIL'} {detail}", flush=True)
    print(f"总计 {passed + failed}，通过 {passed}，失败 {failed}", flush=True)
    return int(failed != 0 or passed != len(numbered))


if __name__ == "__main__":
    raise SystemExit(main())
