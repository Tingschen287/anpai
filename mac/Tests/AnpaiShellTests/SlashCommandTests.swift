import AppKit
import Foundation
import LiangUI
import SwiftUI
import Testing
@testable import AnpaiShell

private actor SlashTestProof: HumanProofProviding {
    func answer(decisionID: String, answer: String) async throws -> String { String(repeating: "p", count: 32) }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { String(repeating: "r", count: 32) }
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String { String(repeating: "i", count: 64) }
    func interrupt(runID: String, turnID: String) async throws -> String { String(repeating: "f", count: 64) }
}

private struct SlashTestOfflineTransport: APITransport {
    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        throw URLError(.notConnectedToInternet)
    }
}

private func makeSlashTestBot(
    id: String,
    name: String,
    type: String = "supervisor",
    trust: String = "owner",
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
        "trust": trust,
        "version": 1,
    ]
    return try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: raw))
}

private func makeSlashTestSession(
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

@MainActor
private func makeSlashTestModel() throws -> (ConversationModel, URL) {
    let token = FileManager.default.temporaryDirectory
        .appendingPathComponent("anpai-slash-test-\(UUID().uuidString)")
    try Data("fixture-token".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(
        baseURL: URL(string: "http://127.0.0.1:18762")!,
        tokenFile: token,
        transport: SlashTestOfflineTransport()
    )
    let model = ConversationModel(
        client: client,
        proof: SlashTestProof(),
        archivedSupervisors: ArchivedSupervisorsStore(defaults: nil)
    )
    model.connection = .connected
    return (model, token)
}

@MainActor
private func hostSlashView<V: View>(_ view: V, size: CGSize = CGSize(width: 1_040, height: 720)) -> NSHostingView<V> {
    NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
    let host = NSHostingView(rootView: view)
    host.frame = NSRect(origin: .zero, size: size)
    return host
}

@MainActor
private func slashAccessibilityMap(_ host: NSView) -> [String: AnyObject] {
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.02))
    host.layoutSubtreeIfNeeded()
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
    walk(host, 0)
    return result
}

private func makeTempDir() throws -> URL {
    let url = FileManager.default.temporaryDirectory
        .appendingPathComponent("anpai-slash-catalog-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
    return url
}

struct SlashCommandTests {
    // 1. SlashCommandQuery.parse 边界行为
    @Test func queryParseHandlesAllBoundaries() {
        #expect(SlashCommandQuery.parse(draft: "") == nil)
        #expect(SlashCommandQuery.parse(draft: "/") == "")
        #expect(SlashCommandQuery.parse(draft: "/ne") == "ne")
        #expect(SlashCommandQuery.parse(draft: "/xlsx") == "xlsx")
        #expect(SlashCommandQuery.parse(draft: "/new 123") == nil)
        #expect(SlashCommandQuery.parse(draft: "/new ") == nil)
        #expect(SlashCommandQuery.parse(draft: "/new\nsecond") == nil)
        #expect(SlashCommandQuery.parse(draft: "/new\targ") == nil)
        #expect(SlashCommandQuery.parse(draft: "hello /new") == nil)
        #expect(SlashCommandQuery.parse(draft: " /new") == nil)
        #expect(SlashCommandQuery.parse(draft: "普通文本") == nil)
    }

    // 2. 内置命令匹配（/new、/model、/stop、/archive、/clear）
    @Test func builtinCommandsMatchExactly() {
        #expect(SlashCommandQuery.parseBuiltin(draft: "/new") == .new)
        #expect(SlashCommandQuery.parseBuiltin(draft: "/model") == .model)
        #expect(SlashCommandQuery.parseBuiltin(draft: "/stop") == .stop)
        #expect(SlashCommandQuery.parseBuiltin(draft: "/archive") == .archive)
        #expect(SlashCommandQuery.parseBuiltin(draft: "/clear") == .clear)
        #expect(SlashCommandQuery.parseBuiltin(draft: "/NEW ") == .new)
        #expect(SlashCommandQuery.parseBuiltin(draft: " /Clear\n") == .clear)

        #expect(SlashCommandQuery.parseBuiltin(draft: "/new extra") == nil)
        #expect(SlashCommandQuery.parseBuiltin(draft: "/unknown") == nil)
        #expect(SlashCommandQuery.parseBuiltin(draft: "new") == nil)
        #expect(SlashCommandQuery.parseBuiltin(draft: "/") == nil)

        let names = SlashCommandCatalog.builtinItems.map(\.name)
        #expect(names == ["new", "model", "stop", "archive", "clear"])
        #expect(SlashCommandCatalog.builtinItems.allSatisfy { $0.category == .builtin && $0.sourcePath == nil })
    }

    // 3. SlashCommandCatalog 扫描临时目录的 SKILL.md、commands/*.md、软链、超大跳过、去重与排序
    @Test func catalogScansTempSkillsAndCommandsWithSecurityLimitsAndRanking() throws {
        let root = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: root) }

        let skillsDir = root.appendingPathComponent("skills", isDirectory: true)
        let commandsDir = root.appendingPathComponent("commands", isDirectory: true)
        let externalSkillTarget = root.appendingPathComponent("linked-skill-target", isDirectory: true)
        try FileManager.default.createDirectory(at: skillsDir, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: commandsDir, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: externalSkillTarget, withIntermediateDirectories: true)

        // Skill 1: frontmatter with Chinese description > 80 chars (must truncate to <= 80 single line)
        let xlsxDir = skillsDir.appendingPathComponent("xlsx", isDirectory: true)
        try FileManager.default.createDirectory(at: xlsxDir, withIntermediateDirectories: true)
        let longChineseDesc = String(repeating: "表格处理能力说明", count: 15) // 120 chars
        try """
        ---
        name: xlsx
        description: >-
          \(longChineseDesc)
          第二行补充说明
        ---
        # XLSX Skill
        正文内容不应该被缓存。
        """.write(to: xlsxDir.appendingPathComponent("SKILL.md"), atomically: true, encoding: .utf8)

        // Skill 2: missing `name:` falls back to directory name
        let fallbackDir = skillsDir.appendingPathComponent("pdf-reader", isDirectory: true)
        try FileManager.default.createDirectory(at: fallbackDir, withIntermediateDirectories: true)
        try """
        ---
        description: 抽取 PDF 文本与表格
        ---
        body
        """.write(to: fallbackDir.appendingPathComponent("SKILL.md"), atomically: true, encoding: .utf8)

        // Skill 3: conflicts with builtin `new` (builtin must win deduplication)
        let dupBuiltinDir = skillsDir.appendingPathComponent("new", isDirectory: true)
        try FileManager.default.createDirectory(at: dupBuiltinDir, withIntermediateDirectories: true)
        try """
        ---
        name: new
        description: 同名 skill 不应覆盖内置 new
        ---
        """.write(to: dupBuiltinDir.appendingPathComponent("SKILL.md"), atomically: true, encoding: .utf8)

        // Skill 4: oversized (> 64 KiB) must be skipped
        let hugeDir = skillsDir.appendingPathComponent("huge-skill", isDirectory: true)
        try FileManager.default.createDirectory(at: hugeDir, withIntermediateDirectories: true)
        let hugeBody = String(repeating: "A", count: SlashCommandCatalog.maxFileBytes + 2048)
        try """
        ---
        name: huge-skill
        description: 超大文件应被跳过
        ---
        \(hugeBody)
        """.write(to: hugeDir.appendingPathComponent("SKILL.md"), atomically: true, encoding: .utf8)

        // Skill 5: symlinked skill directory at depth 1 must be followed
        try """
        ---
        name: linked-helper
        description: 软链目录里的 Skill
        ---
        """.write(to: externalSkillTarget.appendingPathComponent("SKILL.md"), atomically: true, encoding: .utf8)
        try FileManager.default.createSymbolicLink(
            at: skillsDir.appendingPathComponent("linked-helper"),
            withDestinationURL: externalSkillTarget
        )

        // Skill 6: nested deeper directory (depth 2) must NOT be discovered
        let nestedDir = xlsxDir.appendingPathComponent("subskill", isDirectory: true)
        try FileManager.default.createDirectory(at: nestedDir, withIntermediateDirectories: true)
        try """
        ---
        name: deep-hidden
        description: 深层目录不应扫描
        ---
        """.write(to: nestedDir.appendingPathComponent("SKILL.md"), atomically: true, encoding: .utf8)

        // Command 1: markdown with frontmatter description
        try """
        ---
        description: 发布前检查清单
        ---
        # Release Check
        """.write(to: commandsDir.appendingPathComponent("release-check.md"), atomically: true, encoding: .utf8)

        // Command 2: markdown without frontmatter uses first non-empty line
        try """

        # 每日站会汇总
        详细步骤...
        """.write(to: commandsDir.appendingPathComponent("standup.md"), atomically: true, encoding: .utf8)

        // Command 3: conflicts with skill `xlsx` (skill must win over command)
        try "不应覆盖同名 skill".write(
            to: commandsDir.appendingPathComponent("xlsx.md"),
            atomically: true,
            encoding: .utf8
        )

        // Command 4: non-markdown file ignored
        try "not markdown".write(
            to: commandsDir.appendingPathComponent("notes.txt"),
            atomically: true,
            encoding: .utf8
        )

        // Command 5: oversized command skipped
        try String(repeating: "B", count: SlashCommandCatalog.maxFileBytes + 1024).write(
            to: commandsDir.appendingPathComponent("oversized-cmd.md"),
            atomically: true,
            encoding: .utf8
        )

        let items = SlashCommandCatalog.load(skillsDirectory: skillsDir, commandsDirectory: commandsDir)

        // Builtin `new` wins over skill `new`
        let newMatches = items.filter { $0.name == "new" }
        #expect(newMatches.count == 1)
        #expect(newMatches.first?.category == .builtin)

        // Skill `xlsx` wins over command `xlsx`, summary truncated to <= 80 single line
        let xlsx = try #require(items.first { $0.name == "xlsx" })
        #expect(xlsx.category == .skill)
        #expect(xlsx.summary.count <= SlashCommandCatalog.maxSummaryLength)
        #expect(!xlsx.summary.contains("\n"))
        #expect(xlsx.summary.hasPrefix("表格处理能力说明"))
        #expect(xlsx.sourcePath?.hasSuffix("/xlsx/SKILL.md") == true)

        // Missing frontmatter name falls back to directory name
        let pdf = try #require(items.first { $0.name == "pdf-reader" })
        #expect(pdf.category == .skill)
        #expect(pdf.summary == "抽取 PDF 文本与表格")

        // Symlinked skill discovered
        let linked = try #require(items.first { $0.name == "linked-helper" })
        #expect(linked.category == .skill)
        #expect(linked.summary == "软链目录里的 Skill")

        // Oversized and deep nested skipped
        #expect(!items.contains { $0.name == "huge-skill" })
        #expect(!items.contains { $0.name == "deep-hidden" })
        #expect(!items.contains { $0.name == "oversized-cmd" })
        #expect(!items.contains { $0.name == "notes" })

        // Commands parsed
        let releaseCheck = try #require(items.first { $0.name == "release-check" })
        #expect(releaseCheck.category == .command)
        #expect(releaseCheck.summary == "发布前检查清单")
        #expect(releaseCheck.sourcePath?.hasSuffix("/release-check.md") == true)

        let standup = try #require(items.first { $0.name == "standup" })
        #expect(standup.category == .command)
        #expect(standup.summary == "每日站会汇总")

        // Max item limit enforced
        let capped = SlashCommandCatalog.load(skillsDirectory: skillsDir, commandsDirectory: commandsDir, maxItems: 6)
        #expect(capped.count == 6)

        // Filter ranking: name prefix > name contains > summary contains
        let rankingItems = [
            SlashCommandItem(id: "3", name: "audit", title: "audit", summary: "检查 chart 数据", category: .command),
            SlashCommandItem(id: "2", name: "my-chart", title: "my-chart", summary: "包含关键词", category: .skill),
            SlashCommandItem(id: "1", name: "chart-gen", title: "chart-gen", summary: "前缀命中", category: .skill),
        ]
        let ranked = SlashCommandCatalog.filter(items: rankingItems, query: "chart")
        #expect(ranked.map(\.name) == ["chart-gen", "my-chart", "audit"])
    }

    // 4. SlashCommandExpander.resolveOutgoing：owner 展开，external/非 owner 原样，未命中原样
    @Test func outgoingExpanderRespectsTrustAndExternalBoundary() {
        let items: [SlashCommandItem] = SlashCommandCatalog.builtinItems + [
            SlashCommandItem(
                id: "skill:xlsx",
                name: "xlsx",
                title: "xlsx",
                summary: "表格工具",
                category: .skill,
                sourcePath: "/tmp/mock-skills/xlsx/SKILL.md"
            ),
            SlashCommandItem(
                id: "command:release",
                name: "release",
                title: "release",
                summary: "发布清单",
                category: .command,
                sourcePath: "/tmp/mock-commands/release.md"
            ),
        ]

        // Owner human session expands skill with args
        let expandedSkill = SlashCommandExpander.resolveOutgoing(
            text: "/xlsx 请把本月明细汇总成透视表",
            items: items,
            trust: "owner",
            isExternal: false
        )
        #expect(expandedSkill.contains("xlsx"))
        #expect(expandedSkill.contains("/tmp/mock-skills/xlsx/SKILL.md"))
        #expect(expandedSkill.contains("请把本月明细汇总成透视表"))

        // Owner human session expands bare skill without args
        let expandedBareSkill = SlashCommandExpander.resolveOutgoing(
            text: "/xlsx",
            items: items,
            trust: "owner",
            isExternal: false
        )
        #expect(expandedBareSkill.contains("/tmp/mock-skills/xlsx/SKILL.md"))
        #expect(expandedBareSkill.contains("/xlsx"))

        // Owner human session keeps /command args and attaches path hint
        let expandedCommand = SlashCommandExpander.resolveOutgoing(
            text: "/release v2.0",
            items: items,
            trust: "owner",
            isExternal: false
        )
        #expect(expandedCommand.hasPrefix("/release v2.0"))
        #expect(expandedCommand.contains("/tmp/mock-commands/release.md"))

        // External session MUST NEVER expand local path
        let externalResult = SlashCommandExpander.resolveOutgoing(
            text: "/xlsx 请把本月明细汇总成透视表",
            items: items,
            trust: "owner",
            isExternal: true
        )
        #expect(externalResult == "/xlsx 请把本月明细汇总成透视表")
        #expect(!externalResult.contains("/tmp/mock-skills"))

        // Non-owner trust MUST NEVER expand local path
        for nonOwnerTrust in ["colleague", "external", "guest", ""] {
            let result = SlashCommandExpander.resolveOutgoing(
                text: "/xlsx 分析数据",
                items: items,
                trust: nonOwnerTrust,
                isExternal: false
            )
            #expect(result == "/xlsx 分析数据")
            #expect(!result.contains("/tmp/mock-skills"))
        }

        // Unknown command returns original text
        let unknown = SlashCommandExpander.resolveOutgoing(
            text: "/does-not-exist 123",
            items: items,
            trust: "owner",
            isExternal: false
        )
        #expect(unknown == "/does-not-exist 123")

        // Builtin command is not rewritten into a skill prompt
        let builtin = SlashCommandExpander.resolveOutgoing(
            text: "/new",
            items: items,
            trust: "owner",
            isExternal: false
        )
        #expect(builtin == "/new")

        // Ordinary text stays untouched
        let plain = SlashCommandExpander.resolveOutgoing(
            text: "普通请求，不是斜杠指令",
            items: items,
            trust: "owner",
            isExternal: false
        )
        #expect(plain == "普通请求，不是斜杠指令")
    }

    // 5. ComposerRuntimeBadge 对 antigravity CLI 正确映射展示名与 Liang 品牌 Logo
    @MainActor @Test func antigravityRuntimeBadgeMapsTitleAndLiangBrandLogo() throws {
        let agyBot = try makeSlashTestBot(
            id: "lead-agy",
            name: "Antigravity 主管",
            type: "supervisor",
            executors: [["cli": "antigravity", "model": "gemini-3-pro", "effort": "high"]]
        )
        let agySession = try makeSlashTestSession(id: "s-agy", botID: agyBot.id, cli: "antigravity")

        let badge = try #require(ComposerRuntimeBadge.resolve(bot: agyBot, session: agySession))
        #expect(badge.cli == "antigravity")
        #expect(badge.cliTitle == "Antigravity")
        #expect(badge.liangSourceID == "antigravity")
        #expect(badge.brandIcon == .liang(sourceID: "antigravity"))
        #expect(badge.fullText == "Antigravity · gemini-3-pro · 高")
        #expect(badge.tooltip.contains("Antigravity"))
        #expect(badge.tooltip.contains("antigravity"))

        // Alias `agy` also resolves cleanly
        #expect(ComposerRuntimeBadge.cliTitle(for: "agy") == "Antigravity")
        #expect(WorkerActivity.cliName("antigravity") == "Antigravity")
        #expect(WorkerActivity.cliName("agy") == "Antigravity")

        // Verify LiangUI actually has the bundled Antigravity logo for both light and dark modes
        #expect(LiangUI.Logos.image(for: "antigravity", dark: false) != nil)
        #expect(LiangUI.Logos.image(for: "antigravity", dark: true) != nil)
    }

    // 6. ConversationModel & ConversationView 集成：菜单过滤、键盘导航、点击补全、内置动作与底栏展示
    @MainActor @Test func conversationModelAndViewSlashMenuWorkflow() async throws {
        let (model, token) = try makeSlashTestModel()
        defer { try? FileManager.default.removeItem(at: token) }

        let lead = try makeSlashTestBot(
            id: "lead-agy",
            name: "研发主管",
            type: "supervisor",
            trust: "owner",
            executors: [["cli": "antigravity", "model": "gemini-3-pro", "effort": "high"]]
        )
        let worker = try makeSlashTestBot(
            id: "worker-1",
            name: "执行员",
            type: "worker",
            trust: "owner",
            executors: [["cli": "codex", "model": "gpt-6.3-astra", "effort": "low"]]
        )
        let leadSession = try makeSlashTestSession(id: "s-lead", botID: lead.id, cli: "antigravity", origin: "human")
        let externalSession = try makeSlashTestSession(id: "s-ext", botID: lead.id, cli: "antigravity", origin: "event")
        let workerSession = try makeSlashTestSession(id: "s-worker", botID: worker.id, cli: "codex", origin: "human")

        model.bots = [lead, worker]
        model.sessions = [leadSession, externalSession, workerSession]
        model.setSlashCommands(SlashCommandCatalog.builtinItems + [
            SlashCommandItem(
                id: "skill:xlsx",
                name: "xlsx",
                title: "xlsx",
                summary: "读写电子表格",
                category: .skill,
                sourcePath: "/tmp/test-skills/xlsx/SKILL.md"
            ),
        ])
        model.selectedBotID = lead.id
        model.selectSession(leadSession.id, load: false)

        // Typing `/` opens menu with builtin + skill
        model.draft = "/"
        #expect(model.isSlashMenuOpen)
        #expect(model.slashCandidates.count == 6)
        #expect(model.selectedSlashCommand?.name == "new")

        // Arrow navigation wraps around cleanly
        model.moveSlashSelection(1)
        #expect(model.selectedSlashCommand?.name == "model")
        model.moveSlashSelection(-2)
        #expect(model.selectedSlashCommand?.name == "xlsx")

        // Key action resolver maps arrows, Tab, Esc and ignores modified shortcuts
        #expect(SlashCommandKeyAction.resolve(keyCode: 126, modifiers: []) == .moveUp)
        #expect(SlashCommandKeyAction.resolve(keyCode: 125, modifiers: []) == .moveDown)
        #expect(SlashCommandKeyAction.resolve(keyCode: 48, modifiers: []) == .complete)
        #expect(SlashCommandKeyAction.resolve(keyCode: 48, modifiers: [.shift]) == nil)
        #expect(SlashCommandKeyAction.resolve(keyCode: 53, modifiers: []) == .dismiss)
        #expect(SlashCommandKeyAction.resolve(keyCode: 125, modifiers: [.command]) == nil)

        // Dismiss closes menu without clearing draft
        model.dismissSlashMenu()
        #expect(!model.isSlashMenuOpen)
        #expect(model.draft == "/")

        // Filtering re-opens menu
        model.draft = "/xl"
        #expect(model.isSlashMenuOpen)
        #expect(model.slashCandidates.map(\.name) == ["xlsx"])

        // Render ConversationView and verify popover & Antigravity badge coexist without resizing composer
        var editedBots: [String] = []
        var composerSize: CGSize?
        var view = ConversationView(model: model, projectName: "安排")
        view.onEditBot = { editedBots.append($0.id) }
        #if DEBUG
        view.measureComposer = { composerSize = $0 }
        #endif
        let host = hostSlashView(view)
        #expect(host.window == nil)

        let elements = slashAccessibilityMap(host)
        #expect(elements["slash-command-popover"] != nil)
        let xlsxRow = try #require(elements["slash-command-item-xlsx"])
        let agyBadge = try #require(elements["composer-runtime-badge"])
        #expect(agyBadge.accessibilityLabel?() == "Antigravity · gemini-3-pro · 高")
        #if DEBUG
        let measured = try #require(composerSize)
        #expect((96...104).contains(measured.height))
        #endif

        // Clicking a skill row inserts "/xlsx " and closes the popover
        #expect(xlsxRow.accessibilityPerformPress?() == true)
        let afterClick = slashAccessibilityMap(host)
        #expect(model.draft == "/xlsx ")
        #expect(!model.isSlashMenuOpen)
        #expect(afterClick["slash-command-popover"] == nil)

        // Outgoing resolution expands for owner human session, stays raw for external event session
        let expanded = model.resolvedOutgoingText("/xlsx 统计季度数据", in: leadSession)
        #expect(expanded.contains("/tmp/test-skills/xlsx/SKILL.md"))
        let untouchedExternal = model.resolvedOutgoingText("/xlsx 统计季度数据", in: externalSession)
        #expect(untouchedExternal == "/xlsx 统计季度数据")

        // Builtin /model opens BotEditor callback and clears draft
        model.draft = "/model"
        var openedSettings = false
        let modelHandled = await model.executeBuiltinSlashCommand(.model, onOpenModelSettings: { openedSettings = true })
        #expect(modelHandled)
        #expect(openedSettings)
        #expect(model.draft.isEmpty)

        // Builtin /clear empties draft
        model.draft = "/clear"
        _ = await model.executeBuiltinSlashCommand(.clear)
        #expect(model.draft.isEmpty)

        // Builtin /archive does NOT archive a worker
        model.openWorker(botID: worker.id, sessionID: workerSession.id)
        #expect(!model.canArchiveSelectedSupervisor)
        let archivedWorker = await model.executeBuiltinSlashCommand(.archive)
        #expect(!archivedWorker)
        #expect(!model.isSupervisorArchived(worker.id))

        // Builtin /archive DOES archive an active supervisor
        model.selectBot(lead.id)
        #expect(model.canArchiveSelectedSupervisor)
        let archivedLead = await model.executeBuiltinSlashCommand(.archive)
        #expect(archivedLead)
        #expect(model.isSupervisorArchived(lead.id))
    }
}
