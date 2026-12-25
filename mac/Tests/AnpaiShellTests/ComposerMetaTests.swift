import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

private actor ComposerMetaProof: HumanProofProviding {
    func answer(decisionID: String, answer: String) async throws -> String { String(repeating: "p", count: 32) }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { String(repeating: "r", count: 32) }
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String { String(repeating: "i", count: 64) }
    func interrupt(runID: String, turnID: String) async throws -> String { String(repeating: "f", count: 64) }
}

private struct ComposerMetaOfflineTransport: APITransport {
    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        throw URLError(.notConnectedToInternet)
    }
}

private func makeBot(
    id: String,
    name: String,
    type: String = "supervisor",
    executors: [[String: String]]
) throws -> AnpaiAPI.Bot {
    let raw: [String: Any] = [
        "id": id,
        "name": name,
        "avatar": "circle",
        "type": type,
        "mode": type == "supervisor" || type == "lead" ? "resident" : "oneshot",
        "executors": executors,
        "studio": "fixture",
        "brief": "负责协作",
        "listen": ["version": 1, "rules": []],
        "trust": "owner",
        "version": 1,
    ]
    return try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: raw))
}

private func makeSession(
    id: String,
    botID: String,
    cli: String,
    state: String = "idle",
    origin: String = "human"
) throws -> AnpaiAPI.Session {
    let raw: [String: Any] = [
        "id": id,
        "bot_id": botID,
        "bot_version": 1,
        "cli": cli,
        "cli_session_id": "native-\(id)",
        "state": state,
        "origin": origin,
        "workdir": "fixture",
        "started_at": "2026-12-25T10:00:00Z",
    ]
    return try JSONDecoder().decode(AnpaiAPI.Session.self, from: JSONSerialization.data(withJSONObject: raw))
}

private func makeRun(
    id: String,
    taskID: String,
    executor: String,
    sessionID: String,
    model: String,
    effort: String
) throws -> AnpaiAPI.Run {
    let raw: [String: Any] = [
        "id": id,
        "task_id": taskID,
        "executor": executor,
        "model": model,
        "effort": effort,
        "status": "running",
        "tokens_in": NSNull(),
        "tokens_out": NSNull(),
        "out_dir": "runs/\(id)",
        "verdict": "pending",
        "session_id": sessionID,
        "bot_version": 1,
        "task_revision": 1,
    ]
    return try JSONDecoder().decode(AnpaiAPI.Run.self, from: JSONSerialization.data(withJSONObject: raw))
}

@MainActor
private func makeModel() throws -> (ConversationModel, URL) {
    let token = FileManager.default.temporaryDirectory
        .appendingPathComponent("anpai-composer-meta-\(UUID().uuidString)")
    try Data("fixture-token".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(
        baseURL: URL(string: "http://127.0.0.1:18761")!,
        tokenFile: token,
        transport: ComposerMetaOfflineTransport()
    )
    let model = ConversationModel(
        client: client,
        proof: ComposerMetaProof(),
        archivedSupervisors: ArchivedSupervisorsStore(defaults: nil)
    )
    model.connection = .connected
    return (model, token)
}

@MainActor
private func refreshElements(_ host: NSView) -> [String: AnyObject] {
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.02))
    host.layoutSubtreeIfNeeded()
    return accessibilityMap(host)
}

@MainActor
private func hostView<V: View>(_ view: V, size: CGSize = CGSize(width: 1_100, height: 720)) -> NSHostingView<V> {
    NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
    let host = NSHostingView(rootView: view)
    host.frame = NSRect(origin: .zero, size: size)
    return host
}

@MainActor
private func accessibilityMap(_ root: Any) -> [String: AnyObject] {
    var result: [String: AnyObject] = [:]
    func walk(_ node: Any, _ depth: Int) {
        guard depth < 80 else { return }
        let object = node as AnyObject
        if let id = object.accessibilityIdentifier?(), !id.isEmpty, result[id] == nil {
            result[id] = object
        }
        for child in (object.accessibilityChildren?() ?? nil) ?? [] {
            walk(child, depth + 1)
        }
    }
    walk(root, 0)
    return result
}

struct ComposerMetaTests {
    // 1. 主管（opencode + jwipc/k3.2-flash + high）生成 OpenCode · jwipc/k3.2-flash · 高
    @Test func supervisorOpenCodeHighEffortFormatsBadge() throws {
        let lead = try makeBot(
            id: "lead-main",
            name: "研发主管",
            type: "supervisor",
            executors: [["cli": "opencode", "model": "jwipc/k3.2-flash", "effort": "high"]]
        )
        let session = try makeSession(id: "s-lead", botID: lead.id, cli: "opencode")

        let badge = try #require(ComposerRuntimeBadge.resolve(bot: lead, session: session))
        #expect(badge.cli == "opencode")
        #expect(badge.cliTitle == "OpenCode")
        #expect(badge.model == "jwipc/k3.2-flash")
        #expect(badge.effortLabel == "高")
        #expect(badge.fullText == "OpenCode · jwipc/k3.2-flash · 高")
        #expect(badge.compactText == "OpenCode · k3.2-flash · 高")
        #expect(badge.brand == .kimi)
        #expect(badge.tooltip.contains("opencode"))
        #expect(badge.tooltip.contains("jwipc/k3.2-flash"))
        #expect(badge.tooltip.contains("高"))
    }

    // 2. 员工（codex + gpt-6.3-astra + low）生成 Codex · gpt-6.3-astra · 低
    @Test func workerCodexLowEffortFormatsBadge() throws {
        let worker = try makeBot(
            id: "worker-codex",
            name: "实现执行员",
            type: "worker",
            executors: [["cli": "codex", "model": "gpt-6.3-astra", "effort": "low"]]
        )
        let session = try makeSession(id: "s-worker", botID: worker.id, cli: "codex", origin: "dispatch")

        let badge = try #require(ComposerRuntimeBadge.resolve(bot: worker, session: session))
        #expect(badge.cli == "codex")
        #expect(badge.cliTitle == "Codex")
        #expect(badge.model == "gpt-6.3-astra")
        #expect(badge.effortLabel == "低")
        #expect(badge.fullText == "Codex · gpt-6.3-astra · 低")
        #expect(badge.compactText == "Codex · gpt-6.3-astra · 低")
        #expect(badge.brand == .openai)
        #expect(badge.tooltip.contains("codex"))
        #expect(badge.tooltip.contains("gpt-6.3-astra"))
        #expect(badge.tooltip.contains("低"))
    }

    // 3. effort == "default"（acp / grok 等）不拼接多余档位，且其余 CLI 与思考档位映射准确
    @Test func defaultEffortIsOmittedForAcpAndGrokAndAllEffortLevelsMapProperly() throws {
        let kimiBot = try makeBot(
            id: "worker-kimi",
            name: "Kimi 执行员",
            type: "worker",
            executors: [["cli": "acp", "model": "kimi-code/kimi-for-coding", "effort": "default"]]
        )
        let kimiBadge = try #require(ComposerRuntimeBadge.resolve(bot: kimiBot))
        #expect(kimiBadge.cli == "acp")
        #expect(kimiBadge.cliTitle == "Kimi Code")
        #expect(kimiBadge.effortLabel == nil)
        #expect(kimiBadge.fullText == "Kimi Code · kimi-code/kimi-for-coding")
        #expect(kimiBadge.brand == .kimi)
        #expect(kimiBadge.tooltip.contains("acp"))
        #expect(kimiBadge.tooltip.contains("默认"))

        let grokBot = try makeBot(
            id: "worker-grok",
            name: "Grok 执行员",
            type: "worker",
            executors: [["cli": "grok", "model": "grok-4.7", "effort": "default"]]
        )
        let grokBadge = try #require(ComposerRuntimeBadge.resolve(bot: grokBot))
        #expect(grokBadge.cli == "grok")
        #expect(grokBadge.cliTitle == "Grok")
        #expect(grokBadge.effortLabel == nil)
        #expect(grokBadge.fullText == "Grok · grok-4.7")
        #expect(grokBadge.brand == .grok)

        let claudeBot = try makeBot(
            id: "lead-claude",
            name: "Claude 主管",
            type: "supervisor",
            executors: [["cli": "claude-code", "model": "claude-opus-5-5", "effort": "max"]]
        )
        let claudeBadge = try #require(ComposerRuntimeBadge.resolve(bot: claudeBot))
        #expect(claudeBadge.cliTitle == "Claude Code")
        #expect(claudeBadge.effortLabel == "最高")
        #expect(claudeBadge.fullText == "Claude Code · claude-opus-5-5 · 最高")
        #expect(claudeBadge.brand == .claude)

        #expect(ComposerRuntimeBadge.effortLabel(for: "") == nil)
        #expect(ComposerRuntimeBadge.effortLabel(for: "default") == nil)
        #expect(ComposerRuntimeBadge.effortLabel(for: "low") == "低")
        #expect(ComposerRuntimeBadge.effortLabel(for: "medium") == "中")
        #expect(ComposerRuntimeBadge.effortLabel(for: "high") == "高")
        #expect(ComposerRuntimeBadge.effortLabel(for: "xhigh") == "更高")
        #expect(ComposerRuntimeBadge.effortLabel(for: "max") == "最高")
        #expect(ComposerRuntimeBadge.cliTitle(for: "custom-runner") == "custom-runner")
    }

    // 4. 多 executor Bot 在会话已绑定第二个 CLI 时优先匹配当前 session.cli；未建会话时取首位；支持实际回报模型
    @Test func multiExecutorBotPrefersSessionBoundCLIAndRuntimeReportedModel() throws {
        let bot = try makeBot(
            id: "lead-multi",
            name: "多引擎主管",
            type: "supervisor",
            executors: [
                ["cli": "opencode", "model": "jwipc/k3.2-flash", "effort": "high"],
                ["cli": "codex", "model": "gpt-6.3-astra", "effort": "medium"],
                ["cli": "claude-code", "model": "sonnet", "effort": "xhigh"],
            ]
        )

        // Before session exists: uses executors.first
        let preSession = try #require(ComposerRuntimeBadge.resolve(bot: bot, session: nil))
        #expect(preSession.fullText == "OpenCode · jwipc/k3.2-flash · 高")

        // Bound to the second CLI: matches second executor
        let codexSession = try makeSession(id: "s-codex", botID: bot.id, cli: "codex")
        let bound = try #require(ComposerRuntimeBadge.resolve(bot: bot, session: codexSession))
        #expect(bound.cli == "codex")
        #expect(bound.cliTitle == "Codex")
        #expect(bound.model == "gpt-6.3-astra")
        #expect(bound.effortLabel == "中")
        #expect(bound.fullText == "Codex · gpt-6.3-astra · 中")

        // Runtime reported model overrides configured model while preserving bound CLI & effort
        let reported = try #require(
            ComposerRuntimeBadge.resolve(bot: bot, session: codexSession, reportedModel: "gpt-6.3-astra-preview")
        )
        #expect(reported.fullText == "Codex · gpt-6.3-astra-preview · 中")

        // Session belonging to another bot is ignored (falls back to this bot's first executor)
        let foreignSession = try makeSession(id: "s-other", botID: "someone-else", cli: "codex")
        let ignoredForeign = try #require(ComposerRuntimeBadge.resolve(bot: bot, session: foreignSession))
        #expect(ignoredForeign.fullText == "OpenCode · jwipc/k3.2-flash · 高")
    }

    // 5. 无选中 Bot 或空 executors 返回 nil，不伪造占位
    @Test func missingBotOrEmptyExecutorsReturnNil() throws {
        #expect(ComposerRuntimeBadge.resolve(bot: nil) == nil)

        let emptyBot = try makeBot(id: "bot-empty", name: "空配置", type: "worker", executors: [])
        let session = try makeSession(id: "s-empty", botID: emptyBot.id, cli: "codex")
        #expect(ComposerRuntimeBadge.resolve(bot: emptyBot, session: nil) == nil)
        #expect(ComposerRuntimeBadge.resolve(bot: emptyBot, session: session) == nil)
    }

    // 6. 对话框底部渲染：主管/员工均展示、高度保持 96...104、点击触发编辑、只读无点击、异常提示优先且窄窗不溢出
    @MainActor @Test func composerRendersBadgeForSupervisorAndWorkerAndRespectsPriorityAndEditing() throws {
        let (model, token) = try makeModel()
        defer { try? FileManager.default.removeItem(at: token) }

        let supervisor = try makeBot(
            id: "lead-1",
            name: "主管",
            type: "supervisor",
            executors: [["cli": "opencode", "model": "jwipc/k3.2-flash", "effort": "high"]]
        )
        let worker = try makeBot(
            id: "worker-1",
            name: "前端执行员",
            type: "worker",
            executors: [["cli": "codex", "model": "gpt-6.3-astra", "effort": "low"]]
        )
        let leadSession = try makeSession(id: "s-lead", botID: supervisor.id, cli: "opencode")
        let workerSession = try makeSession(id: "s-worker", botID: worker.id, cli: "codex", origin: "dispatch")
        let workerRun = try makeRun(
            id: "run-1",
            taskID: "task-1",
            executor: worker.id,
            sessionID: workerSession.id,
            model: "gpt-6.3-astra",
            effort: "low"
        )

        model.bots = [supervisor, worker]
        model.sessions = [leadSession, workerSession]
        model.work.runs = [workerRun]
        model.selectedBotID = supervisor.id
        model.selectSession(leadSession.id, load: false)

        #expect(model.composerRuntimeBadge?.fullText == "OpenCode · jwipc/k3.2-flash · 高")

        var editedBots: [String] = []
        var composerSize: CGSize?
        var view = ConversationView(model: model, projectName: "安排")
        view.onEditBot = { editedBots.append($0.id) }
        #if DEBUG
        view.measureComposer = { composerSize = $0 }
        #endif
        let host = hostView(view)
        #expect(host.window == nil)

        let leadElements = refreshElements(host)
        let leadBadge = try #require(leadElements["composer-runtime-badge"])
        #expect(leadBadge.accessibilityLabel?() == "OpenCode · jwipc/k3.2-flash · 高")
        #expect(leadBadge.accessibilityPerformPress?() == true)
        #expect(editedBots == [supervisor.id])
        #if DEBUG
        let measured = try #require(composerSize)
        #expect((96...104).contains(measured.height))
        #endif

        // Switch to worker conversation: badge reflects worker's CLI/model/effort
        model.openWorker(botID: worker.id, sessionID: workerSession.id)
        #expect(model.composerRuntimeBadge?.fullText == "Codex · gpt-6.3-astra · 低")
        let workerBadge = try #require(refreshElements(host)["composer-runtime-badge"])
        #expect(workerBadge.accessibilityLabel?() == "Codex · gpt-6.3-astra · 低")
        #expect(workerBadge.accessibilityPerformPress?() == true)
        #expect(editedBots == [supervisor.id, worker.id])

        // Read-only badge (no edit action) does not expose clickable button action
        var readOnlyView = ConversationView(model: model, projectName: "安排")
        readOnlyView.allowsBotEditing = false
        let readOnlyHost = hostView(readOnlyView)
        let readOnlyBadge = try #require(refreshElements(readOnlyHost)["composer-runtime-badge"])
        #expect(readOnlyBadge.accessibilityLabel?() == "Codex · gpt-6.3-astra · 低")
        #expect(readOnlyBadge.accessibilityRole?() != .button)

        // When an important notice (sendReason) is active, it takes priority without being squeezed
        model.draft = "还没发出去的消息"
        model.connection = .connecting
        #expect(ChatSessionPresentation(model).sendReason != nil)
        let noticeElements = refreshElements(host)
        #expect(noticeElements["conversation-send-reason"] != nil)
        #expect(noticeElements["composer-runtime-badge"] == nil)
        model.draft = ""
        model.connection = .connected

        // Empty executors bot never renders a fake badge
        let emptyBot = try makeBot(id: "empty-bot", name: "空员工", type: "worker", executors: [])
        let emptySession = try makeSession(id: "s-empty", botID: emptyBot.id, cli: "codex")
        model.bots.append(emptyBot)
        model.sessions.append(emptySession)
        model.selectedBotID = emptyBot.id
        model.selectSession(emptySession.id, load: false)
        #expect(model.composerRuntimeBadge == nil)
        #expect(refreshElements(host)["composer-runtime-badge"] == nil)
    }

    @MainActor @Test func narrowComposerWithLongModelNameFitsWithoutHorizontalOverflow() throws {
        let (model, token) = try makeModel()
        defer { try? FileManager.default.removeItem(at: token) }

        let bot = try makeBot(
            id: "lead-long",
            name: "长模型主管",
            type: "supervisor",
            executors: [[
                "cli": "opencode",
                "model": "enterprise-gateway/very-long-model-identifier-for-narrow-window-truncation-v9",
                "effort": "xhigh",
            ]]
        )
        let session = try makeSession(id: "s-long", botID: bot.id, cli: "opencode")
        model.bots = [bot]
        model.sessions = [session]
        model.selectedBotID = bot.id
        model.selectSession(session.id, load: false)

        var composerSize: CGSize?
        var view = ConversationView(model: model, projectName: "安排")
        #if DEBUG
        view.measureComposer = { composerSize = $0 }
        #endif
        let width: CGFloat = 460
        let host = hostView(view, size: CGSize(width: width, height: 680))
        let elements = refreshElements(host)
        #expect(elements["composer-runtime-badge"] != nil)
        #if DEBUG
        let measured = try #require(composerSize)
        #expect(measured.width <= ChatLayout.readingWidth(width) + 1)
        #expect((96...104).contains(measured.height))
        #endif
    }
}
