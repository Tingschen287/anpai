import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

private func uxCapabilities() -> [String: Any] {
    [
        "resume": NSNull(), "stream_json": NSNull(), "interrupt": NSNull(), "json_schema": NSNull(),
        "sandbox": "unknown", "native_resume_exclusive": NSNull(), "plan_mode_read_only": NSNull(),
        "service_lease_required": true,
    ]
}

private func uxConnector(_ id: String, unavailableReason: String? = nil,
                         models: [[String: Any]]? = nil, efforts: [String]? = nil) -> [String: Any] {
    var item: [String: Any] = [
        "id": id,
        "version": NSNull(),
        "capabilities": uxCapabilities(),
        "unavailable_reason": unavailableReason as Any? ?? NSNull(),
    ]
    if let models { item["models"] = models }
    if let efforts { item["supported_efforts"] = efforts }
    return item
}

private func uxModel(_ id: String, source: String = "configured", efforts: [String]? = nil) -> [String: Any] {
    var item: [String: Any] = ["id": id, "source": source]
    if let efforts { item["supported_efforts"] = efforts }
    return item
}

private func uxBot(cli: String, model: String, effort: String, type: String = "supervisor",
                   trust: String = "owner", allowedMCPs: [String]? = nil,
                   allowSlashCommands: Bool? = nil, workspace: String? = nil) throws -> AnpaiAPI.Bot {
    var raw: [String: Any] = [
        "id": "bot-ux-1",
        "name": "研发主管",
        "avatar": "circle",
        "type": type,
        "mode": (type == "supervisor" || type == "lead") ? "resident" : "oneshot",
        "executors": [["cli": cli, "model": model, "effort": effort]],
        "studio": "ai",
        "brief": "00.projects/demo/brief.md",
        "listen": ["version": 1, "rules": []],
        "trust": trust,
        "version": 1,
    ]
    if let allowedMCPs { raw["allowed_mcps"] = allowedMCPs }
    if let allowSlashCommands { raw["allow_slash_commands"] = allowSlashCommands }
    if let workspace { raw["workspace"] = workspace }
    return try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: raw))
}

private actor BotEditorUXTransport: APITransport {
    private let connectors: [[String: Any]]
    private let bots: [[String: Any]]
    private let mcps: [[String: Any]]
    private let mcpsStatus: Int
    private(set) var lastWriteData: Data?
    private(set) var requestedPaths: [String] = []

    init(connectors: [[String: Any]] = [], bots: [[String: Any]] = [],
         mcps: [[String: Any]] = [], mcpsStatus: Int = 200) {
        self.connectors = connectors
        self.bots = bots
        self.mcps = mcps
        self.mcpsStatus = mcpsStatus
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        requestedPaths.append(url.path)
        func reply(_ body: Any, status: Int = 200) throws -> (Data, HTTPURLResponse) {
            (try JSONSerialization.data(withJSONObject: body),
             HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)!)
        }
        if url.path == "/v1/connectors" {
            return try reply(["items": connectors])
        }
        if url.path == "/v1/mcps" {
            if mcpsStatus != 200 {
                return try reply(["error": ["code": "INTERNAL", "message": "boom", "request_id": "r1"]], status: mcpsStatus)
            }
            return try reply(["items": mcps])
        }
        if request.httpMethod == "GET" && url.path == "/v1/bots" {
            return try reply(["items": bots])
        }
        if let httpBody = request.httpBody,
           var json = try JSONSerialization.jsonObject(with: httpBody) as? [String: Any] {
            lastWriteData = httpBody
            json["id"] = "bot-ux-1"
            json["version"] = 2
            return try reply(json)
        }
        return try reply(["items": []])
    }
}

private func makeUXClient(_ transport: BotEditorUXTransport = BotEditorUXTransport()) throws -> (APIClient, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-editor-ux-\(UUID().uuidString)")
    try Data("test-token".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    return (try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport), token)
}

@MainActor
private func hostUXView<V: View>(_ view: V, size: CGSize = CGSize(width: 580, height: 640)) -> NSHostingView<V> {
    NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
    let host = NSHostingView(rootView: view)
    host.frame = NSRect(origin: .zero, size: size)
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
    host.layoutSubtreeIfNeeded()
    return host
}

@MainActor
private func uxAccessibilityMap(_ root: Any) -> [String: AnyObject] {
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

@MainActor
struct BotEditorUXTests {
    // 1. 不同 CLI 对应的思考程度分段选项严格匹配后端支持档位（opencode 不含 xhigh/max，acp/grok 不可调档）
    @Test func effortSegmentsMatchBackendSupportForEveryCLIAndRenderInline() async throws {
        let transport = BotEditorUXTransport(connectors: [
            uxConnector("codex",
                        models: [uxModel("gpt-5-codex", source: "bundled", efforts: ["low", "medium", "high", "xhigh", "max"])],
                        efforts: ["low", "medium", "high", "xhigh", "max"]),
            uxConnector("opencode",
                        models: [uxModel("jwipc/k3.2-flash", source: "configured")],
                        efforts: ["default", "low", "medium", "high"]),
            uxConnector("claude-code",
                        models: [],
                        efforts: ["default", "low", "medium", "high", "xhigh", "max"]),
            uxConnector("acp",
                        models: [],
                        efforts: ["default"]),
            uxConnector("grok",
                        models: [],
                        efforts: ["default"]),
        ])
        let (client, token) = try makeUXClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        let editor = BotEditorModel(client: client, bot: try uxBot(cli: "codex", model: "gpt-5-codex", effort: "high"))
        let rowID = try #require(editor.executors.first?.id)

        // Before catalog arrives, known CLI fallbacks already avoid flashing unsupported pills.
        #expect(editor.effortSupport(for: .init(cli: "opencode", model: "jwipc/k3.2-flash", effort: "high")).levels
                == ["default", "low", "medium", "high"])
        #expect(!editor.effortSupport(for: .init(cli: "acp", model: "kimi-code/kimi-for-coding", effort: "default")).isAdjustable)
        #expect(!editor.effortSupport(for: .init(cli: "grok", model: "grok-4.7", effort: "default")).isAdjustable)

        // After catalog arrives, every CLI matches backend truth exactly.
        let expected: [(cli: String, model: String, levels: [String], adjustable: Bool)] = [
            ("codex", "gpt-5-codex", ["low", "medium", "high", "xhigh", "max"], true),
            ("opencode", "jwipc/k3.2-flash", ["default", "low", "medium", "high"], true),
            ("claude-code", "sonnet", ["default", "low", "medium", "high", "xhigh", "max"], true),
            ("acp", "kimi-code/kimi-for-coding", ["default"], false),
            ("grok", "grok-4.7", ["default"], false),
        ]

        for entry in expected {
            editor.executors[0].cli = entry.cli
            editor.executors[0].model = entry.model
            await editor.loadCatalog(row: rowID)
            let support = editor.effortSupport(for: editor.executors[0])
            #expect(support.levels == entry.levels, "\(entry.cli)")
            #expect(support.isAdjustable == entry.adjustable, "\(entry.cli)")
            #expect(support.proven, "\(entry.cli)")
        }

        // Windowless EffortSegmentedBar verification: opencode never renders xhigh/max, and clicking updates draft.
        var picked = "high"
        let opencodeSupport = EffortSupport(levels: ["default", "low", "medium", "high"], proven: true)
        let opencodeHost = hostUXView(
            EffortSegmentedBar(support: opencodeSupport, selected: picked, index: 0) { picked = $0 },
            size: CGSize(width: 500, height: 48)
        )
        let opencodeMap = uxAccessibilityMap(opencodeHost)
        #expect(opencodeMap["bot-executor-0-effort-default"] != nil)
        #expect(opencodeMap["bot-executor-0-effort-low"] != nil)
        #expect(opencodeMap["bot-executor-0-effort-medium"] != nil)
        #expect(opencodeMap["bot-executor-0-effort-high"] != nil)
        #expect(opencodeMap["bot-executor-0-effort-xhigh"] == nil)
        #expect(opencodeMap["bot-executor-0-effort-max"] == nil)
        #expect(opencodeMap["bot-executor-0-effort-readonly"] == nil)
        let mediumPill = try #require(opencodeMap["bot-executor-0-effort-medium"])
        #expect(mediumPill.accessibilityPerformPress?() == true)
        #expect(picked == "medium")

        // acp renders the single read-only capsule without clickable multi-level pills.
        let acpSupport = EffortSupport(levels: ["default"], proven: true)
        let acpHost = hostUXView(
            EffortSegmentedBar(support: acpSupport, selected: "default", index: 0) { _ in },
            size: CGSize(width: 500, height: 48)
        )
        let acpMap = uxAccessibilityMap(acpHost)
        #expect(acpMap["bot-executor-0-effort-readonly"] != nil)
        #expect(acpMap["bot-executor-0-effort-low"] == nil)
        #expect(acpMap["bot-executor-0-effort-high"] == nil)
    }

    // 2. 执行者单选择器展示名称与已有 row.cli 回显（含未知/自定义 CLI 不丢），切 CLI 后自动校准非法 effort
    @Test func executorSelectorEchoesKnownAndCustomCLIAndCalibratesEffortOnSwitch() async throws {
        let transport = BotEditorUXTransport(connectors: [
            uxConnector("opencode", models: [uxModel("jwipc/k3.2-flash")], efforts: ["default", "low", "medium", "high"]),
            uxConnector("codex", models: [uxModel("gpt-5-codex", source: "bundled")], efforts: ["low", "medium", "high", "xhigh", "max"]),
            uxConnector("claude-code", efforts: ["default", "low", "medium", "high", "xhigh", "max"]),
            uxConnector("acp", efforts: ["default"]),
            uxConnector("grok", unavailableReason: "grok CLI executable not found or not executable", efforts: ["default"]),
        ])
        let (client, token) = try makeUXClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        let editor = BotEditorModel(client: client, bot: try uxBot(cli: "codex", model: "gpt-5-codex", effort: "xhigh"))
        await editor.load()

        // Friendly names, brands, raw CLI tags, and availability details.
        let opencode = editor.executorPresentation(for: "opencode")
        #expect(opencode.displayName == "OpenCode" && opencode.cliTag == "opencode" && opencode.brand == .opencode && opencode.available)

        let codex = editor.executorPresentation(for: "codex")
        #expect(codex.displayName == "Codex" && codex.cliTag == "codex" && codex.brand == .model(.openai) && codex.available)

        let claude = editor.executorPresentation(for: "claude-code")
        #expect(claude.displayName == "Claude Code" && claude.cliTag == "claude-code" && claude.brand == .model(.claude) && claude.available)

        let acp = editor.executorPresentation(for: "acp")
        #expect(acp.displayName == "Kimi Code" && acp.cliTag == "acp" && acp.brand == .model(.kimi) && acp.available)

        let grok = editor.executorPresentation(for: "grok")
        #expect(grok.displayName == "Grok" && grok.cliTag == "grok" && grok.brand == .model(.grok)
                && !grok.available && grok.unavailableDetail == "找不到可执行的 CLI")

        // Unknown / custom CLI never renders blank and clearly signals unregistered state.
        let custom = editor.executorPresentation(for: "my-custom-runner")
        #expect(custom.displayName == "my-custom-runner" && custom.cliTag == nil
                && custom.brand == .generic && !custom.isRegistered && custom.unavailableDetail == "未注册")

        // All connectors remain listed in executorChoices (including unavailable ones with reason).
        #expect(editor.executorChoices.map(\.id) == ["opencode", "codex", "claude-code", "acp", "grok"])
        #expect(editor.executorChoices.last?.available == false)

        let rowID = try #require(editor.executors.first?.id)

        // Switching from codex (xhigh) to acp auto-calibrates effort to "default".
        editor.chooseExecutor("acp", row: rowID)
        await editor.loadCatalog(row: rowID)
        #expect(editor.executors[0].cli == "acp")
        #expect(editor.executors[0].effort == "default")
        #expect(!editor.effortNeedsChoice.contains(rowID))

        // Switching from acp (default) to codex auto-calibrates illegal "default" to "high".
        editor.chooseExecutor("codex", row: rowID)
        await editor.loadCatalog(row: rowID)
        #expect(editor.executors[0].effort == "high")

        // Switching from codex (xhigh) to opencode auto-calibrates illegal "xhigh" to legal "high".
        editor.chooseEffort("xhigh", row: rowID)
        #expect(editor.executors[0].effort == "xhigh")
        editor.chooseExecutor("opencode", row: rowID)
        await editor.loadCatalog(row: rowID)
        #expect(editor.executors[0].cli == "opencode")
        #expect(editor.executors[0].effort == "high")
        #expect(editor.effortSupport(for: editor.executors[0]).levels.contains(editor.executors[0].effort))
    }

    // 3. 模型组合选择器支持搜索过滤与目录外自定义模型 ID 选用
    @Test func modelComboboxFiltersCatalogAndOffersCustomModelCandidateFirst() async throws {
        let transport = BotEditorUXTransport(connectors: [
            uxConnector("opencode", models: [
                uxModel("jwipc/k3.2-flash", source: "configured"),
                uxModel("jwipc/deepseek-v4.1-flash", source: "configured"),
                uxModel("opencode/gpt-5", source: "bundled"),
            ], efforts: ["default", "low", "medium", "high"]),
        ])
        let (client, token) = try makeUXClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        let editor = BotEditorModel(client: client, bot: try uxBot(cli: "opencode", model: "jwipc/k3.2-flash", effort: "high"))
        let rowID = try #require(editor.executors.first?.id)
        await editor.loadCatalog(row: rowID)

        // Filtering narrows to matching models.
        let filtered = editor.modelSections(row: rowID, query: "deepseek")
        #expect(filtered.flatMap(\.models).map(\.id) == ["jwipc/deepseek-v4.1-flash"])

        // Exact match in catalog does not duplicate a custom candidate.
        let exactSections = editor.modelSections(row: rowID, query: "jwipc/k3.2-flash")
        #expect(ModelCatalog.customCandidate(query: "jwipc/k3.2-flash", sections: exactSections) == nil)

        // Unlisted valid custom model ID is offered directly as a one-click candidate.
        let customQuery = "jwipc/k3.9-experimental"
        let customSections = editor.modelSections(row: rowID, query: customQuery)
        #expect(customSections.isEmpty)
        #expect(ModelCatalog.customCandidate(query: customQuery, sections: customSections) == customQuery)

        // Invalid custom IDs (whitespace, leading dash, empty) are rejected.
        #expect(ModelCatalog.customCandidate(query: "", sections: []) == nil)
        #expect(ModelCatalog.customCandidate(query: "has space", sections: []) == nil)
        #expect(ModelCatalog.customCandidate(query: "-bad-flag", sections: []) == nil)

        // Selecting a custom model updates the row draft cleanly.
        editor.chooseModel(customQuery, row: rowID)
        #expect(editor.executors[0].model == customQuery)
        #expect(editor.isDirty)
    }

    // 4. 无窗口完整编辑表单布局核验：合并单选择器、内嵌思考胶囊、Brief 文件选择与相对路径解析
    @Test func redesignedBotEditorRendersUnifiedControlsWithoutSplitInputs() throws {
        let (client, token) = try makeUXClient()
        defer { try? FileManager.default.removeItem(at: token) }

        let existing = try uxBot(cli: "opencode", model: "jwipc/k3.2-flash", effort: "high")
        let host = hostUXView(
            BotEditor(client: client, bot: existing, isArchived: false, onToggleArchive: {}) { _ in },
            size: CGSize(width: 580, height: 640)
        )
        let elements = uxAccessibilityMap(host)

        // Unified controls and existing accessibility contracts are all present.
        #expect(elements["bot-name"] != nil)
        #expect(elements["bot-role"] != nil)
        #expect(elements["bot-studio"] != nil)
        #expect(elements["bot-studio-choose"] != nil)
        #expect(elements["bot-brief"] != nil)
        #expect(elements["bot-brief-choose"] != nil)
        #expect(elements["bot-executor-0-cli-menu"] != nil)
        #expect(elements["bot-executor-0-model"] != nil)
        #expect(elements["bot-executor-0-model-menu"] != nil)
        #expect(elements["bot-executor-0-effort"] != nil)
        #expect(elements["bot-executor-0-effort-high"] != nil)
        #expect(elements["bot-executor-0-effort-xhigh"] == nil)
        #expect(elements["bot-executor-add"] != nil)
        #expect(elements["bot-archive-toggle"] != nil)
        #expect(elements["bot-cancel"] != nil)
        #expect(elements["bot-save"] != nil)

        // Brief file picker helper converts in-workspace paths to relative and keeps external paths intact.
        let workspace = URL(fileURLWithPath: "/private/tmp/anpai-ux-ws", isDirectory: true)
        let inside = workspace.appendingPathComponent("00.projects/demo/brief.md")
        let outside = URL(fileURLWithPath: "/private/tmp/external-brief.md")
        #expect(WorkspacePath.displayPickedFile(inside, workspace: workspace) == "00.projects/demo/brief.md")
        #expect(WorkspacePath.displayPickedFile(outside, workspace: workspace) == outside.path)
    }

    // 5. Antigravity CLI 名称、Liang 品牌图标、推荐模型与可用执行器列表对齐
    @Test func antigravityCLIIsSupportedInPickerCatalogAndEfforts() async throws {
        let transport = BotEditorUXTransport(connectors: [
            uxConnector("claude-code", efforts: ["default", "low", "medium", "high", "xhigh", "max"]),
            uxConnector("antigravity",
                        models: [uxModel("gemini-4-neon-high", source: "bundled")],
                        efforts: ["default", "low", "medium", "high", "xhigh", "max"]),
            uxConnector("opencode", efforts: ["default", "low", "medium", "high"]),
        ])
        let (client, token) = try makeUXClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        let editor = BotEditorModel(client: client, bot: try uxBot(cli: "antigravity", model: "gemini-4-neon-high", effort: "high"))
        await editor.load()

        let agy = editor.executorPresentation(for: "antigravity")
        #expect(agy.displayName == "Antigravity")
        #expect(agy.cliTag == "antigravity")
        #expect(agy.brand == .liang(sourceID: "antigravity"))
        #expect(agy.available && agy.isRegistered)
        #expect(editor.executorChoices.map(\.id).contains("antigravity"))

        #expect(ModelCatalog.suggestions(for: "antigravity")
                == ["gemini-4-neon-high", "gemini-helium-high", "gemini-4-hydrogen-high"])
        #expect(EffortSupport.defaultConnectorLevels(for: "antigravity")
                == ["default", "low", "medium", "high", "xhigh", "max"])
    }

    // 6. APIModels 编解码向后兼容 + 非 owner 绝不发送非空 allowed_mcps / allow_slash_commands: true + GET /v1/mcps
    @Test func apiModelsAndClientSupportLocalMCPsAndBackwardCompatibleBotPolicy() async throws {
        // Legacy Bot JSON without allowed_mcps / allow_slash_commands decodes cleanly to nil.
        let legacy = try uxBot(cli: "claude-code", model: "sonnet", effort: "high")
        #expect(legacy.allowed_mcps == nil)
        #expect(legacy.allow_slash_commands == nil)

        // New Bot JSON decodes both fields.
        let configured = try uxBot(cli: "claude-code", model: "sonnet", effort: "high",
                                   allowedMCPs: ["mail", "onepage"], allowSlashCommands: true)
        #expect(configured.allowed_mcps == ["mail", "onepage"])
        #expect(configured.allow_slash_commands == true)

        // Owner BotInput encodes non-empty allowed_mcps and allow_slash_commands: true.
        let ownerInput = AnpaiAPI.BotInput(
            name: "主管", avatar: "circle", type: "supervisor", mode: "resident",
            executors: [.init(cli: "claude-code", model: "sonnet", effort: "high")],
            studio: "ai", brief: "brief.md", listen: .init(version: 1, rules: []),
            trust: "owner", allowed_mcps: ["mail"], allow_slash_commands: true
        )
        let ownerObj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(ownerInput)) as! [String: Any]
        #expect(ownerObj["allowed_mcps"] as? [String] == ["mail"])
        #expect(ownerObj["allow_slash_commands"] as? Bool == true)

        // Owner BotInput with empty/false omits both optional keys cleanly.
        let emptyOwner = AnpaiAPI.BotInput(
            name: "主管", avatar: "circle", type: "supervisor", mode: "resident",
            executors: [.init(cli: "claude-code", model: "sonnet", effort: "high")],
            studio: "ai", brief: "brief.md", listen: .init(version: 1, rules: []),
            trust: "owner", allowed_mcps: [], allow_slash_commands: false
        )
        let emptyObj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(emptyOwner)) as! [String: Any]
        #expect(emptyObj["allowed_mcps"] == nil)
        #expect(emptyObj["allow_slash_commands"] == nil)

        // Non-owner BotInput MUST never encode non-empty allowed_mcps or allow_slash_commands: true.
        let externalInput = AnpaiAPI.BotInput(
            name: "外部主管", avatar: "circle", type: "supervisor", mode: "resident",
            executors: [.init(cli: "claude-code", model: "sonnet", effort: "high")],
            studio: "ai", brief: "brief.md", listen: .init(version: 1, rules: []),
            trust: "external", allowed_mcps: ["mail"], allow_slash_commands: true
        )
        let extObj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(externalInput)) as! [String: Any]
        #expect(extObj["allowed_mcps"] == nil)
        #expect(extObj["allow_slash_commands"] == nil)

        // APIClient.localMCPs() hits GET /v1/mcps and decodes LocalMCPItem.
        let transport = BotEditorUXTransport(mcps: [
            ["name": "mail", "sources": ["claude", "antigravity"], "transport": "stdio"],
            ["name": "onepage", "sources": ["opencode"], "transport": "http"],
        ])
        let (client, token) = try makeUXClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        let items = try await client.localMCPs()
        #expect(items == [
            AnpaiAPI.LocalMCPItem(name: "mail", sources: ["claude", "antigravity"], transport: "stdio"),
            AnpaiAPI.LocalMCPItem(name: "onepage", sources: ["opencode"], transport: "http"),
        ])
        #expect(await transport.requestedPaths.contains("/v1/mcps"))
    }

    @Test func savingAnEditedBotPreservesItsRegisteredWorkspace() async throws {
        let transport = BotEditorUXTransport()
        let (client, token) = try makeUXClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        for workspace in [Optional("ai/项目 目录"), nil] {
            let bot = try uxBot(cli: "claude-code", model: "sonnet", effort: "high", workspace: workspace)
            #expect(bot.workspace == workspace)
            let editor = BotEditorModel(client: client, bot: bot)
            editor.name = "新岗位名"
            editor.toggleAllowedMCP("mail")

            let saved = try #require(await editor.save())
            #expect(saved.workspace == workspace)
            let body = try #require(await transport.lastWriteData)
            let json = try #require(JSONSerialization.jsonObject(with: body) as? [String: Any])
            #expect(json["name"] as? String == "新岗位名")
            #expect(json["allowed_mcps"] as? [String] == ["mail"])
            if let workspace {
                #expect(json["workspace"] as? String == workspace)
            } else {
                #expect(json["workspace"] == nil)
            }
        }
    }

    // 7. 权限与工具区仅对 owner 主管可见、支持脏检查/历史未检出项/保存排序去重/切员工隐藏且不发白名单
    @Test func supervisorToolsPolicyUIEnforcesOwnerOnlyAndDirtyTrackingAndSafeSave() async throws {
        let transport = BotEditorUXTransport(mcps: [
            ["name": "onepage", "sources": ["opencode"], "transport": "http"],
            ["name": "mail", "sources": ["claude", "antigravity"], "transport": "stdio"],
        ])
        let (client, token) = try makeUXClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        // Existing owner supervisor with one undetected historical MCP.
        let ownerSup = try uxBot(cli: "claude-code", model: "sonnet", effort: "high",
                                 type: "supervisor", trust: "owner",
                                 allowedMCPs: ["legacy-mcp"], allowSlashCommands: false)
        let editor = BotEditorModel(client: client, bot: ownerSup)
        #expect(editor.supportsSupervisorToolsPolicy)
        #expect(!editor.isDirty)

        await editor.loadLocalMCPs()
        #expect(editor.localMCPsLoaded && editor.localMCPsError == nil)
        #expect(editor.mcpChoices.map(\.name) == ["legacy-mcp", "mail", "onepage"])
        let legacyChoice = try #require(editor.mcpChoices.first { $0.name == "legacy-mcp" })
        #expect(!legacyChoice.detectedLocally)
        #expect(LocalMCPChoice.sourceLabel("claude") == "Claude")
        #expect(LocalMCPChoice.sourceLabel("opencode") == "OpenCode")
        #expect(LocalMCPChoice.sourceLabel("antigravity") == "Antigravity")

        // Toggling MCP & slash switch updates dirty state and saves sorted deduplicated list.
        editor.toggleAllowedMCP("onepage")
        editor.toggleAllowedMCP("mail")
        editor.toggleAllowedMCP("legacy-mcp") // uncheck historical item
        editor.allowSlashCommands = true
        #expect(editor.isDirty)

        let saved = await editor.save()
        #expect(saved != nil)
        let writeData = try #require(await transport.lastWriteData)
        let writeBody = try #require(JSONSerialization.jsonObject(with: writeData) as? [String: Any])
        #expect(writeBody["allowed_mcps"] as? [String] == ["mail", "onepage"])
        #expect(writeBody["allow_slash_commands"] as? Bool == true)

        // Switching role to worker hides policy UI and strips policy fields from save payload.
        editor.role = "worker"
        #expect(!editor.supportsSupervisorToolsPolicy)
        let savedWorker = await editor.save()
        #expect(savedWorker != nil)
        let workerData = try #require(await transport.lastWriteData)
        let workerBody = try #require(JSONSerialization.jsonObject(with: workerData) as? [String: Any])
        #expect(workerBody["allowed_mcps"] == nil)
        #expect(workerBody["allow_slash_commands"] == nil)

        // External-trust supervisor hides policy UI even with role == supervisor.
        let extSup = try uxBot(cli: "claude-code", model: "sonnet", effort: "high",
                               type: "supervisor", trust: "external")
        let extEditor = BotEditorModel(client: client, bot: extSup)
        #expect(!extEditor.supportsSupervisorToolsPolicy)

        // Failed GET /v1/mcps shows graceful non-blocking hint and still permits saving.
        let failingTransport = BotEditorUXTransport(mcpsStatus: 500)
        let (failClient, failToken) = try makeUXClient(failingTransport)
        defer { try? FileManager.default.removeItem(at: failToken) }
        let failEditor = BotEditorModel(client: failClient, bot: try uxBot(cli: "claude-code", model: "sonnet", effort: "high"))
        await failEditor.loadLocalMCPs()
        #expect(failEditor.localMCPsError != nil)
        failEditor.allowSlashCommands = true
        #expect(await failEditor.save() != nil)

        // Windowless view checks: visible for owner supervisor, absent for worker & external supervisor.
        let ownerHost = hostUXView(
            BotEditor(editor: BotEditorModel(client: client, bot: ownerSup), embedded: true) { _ in },
            size: CGSize(width: 580, height: 820)
        )
        let ownerMap = uxAccessibilityMap(ownerHost)
        #expect(ownerMap["bot-supervisor-tools-section"] != nil)
        #expect(ownerMap["bot-allow-slash-commands"] != nil)

        let workerBot = try uxBot(cli: "claude-code", model: "sonnet", effort: "high", type: "worker", trust: "owner")
        let workerHost = hostUXView(
            BotEditor(editor: BotEditorModel(client: client, bot: workerBot), embedded: true) { _ in },
            size: CGSize(width: 580, height: 820)
        )
        #expect(uxAccessibilityMap(workerHost)["bot-supervisor-tools-section"] == nil)

        let extHost = hostUXView(
            BotEditor(editor: extEditor, embedded: true) { _ in },
            size: CGSize(width: 580, height: 820)
        )
        #expect(uxAccessibilityMap(extHost)["bot-supervisor-tools-section"] == nil)
    }

    @Test(arguments: ["playwright", " \tPlayWright\n"])
    func legacyPlaywrightWarnsAndPointsToQiaoshou(_ name: String) throws {
        let choice = LocalMCPChoice(name: name, sources: ["claude"], transport: "stdio", detectedLocally: true)
        let warning = try #require(choice.riskWarning)
        #expect(warning.contains("抢桌面焦点"))
        #expect(warning.contains("代码执行风险"))
        #expect(warning.contains("优先改选 qiaoshou"))
    }

    @Test(arguments: ["qiaoshou", "mail"])
    func otherMCPsHaveNoRiskWarning(_ name: String) {
        let choice = LocalMCPChoice(name: name, sources: ["claude"], transport: "stdio", detectedLocally: true)
        #expect(choice.riskWarning == nil)
    }

    @Test(arguments: [
        ("claude-code", "CLAUDE", "Claude"),
        (" \tClaude\n", "CLAUDE", "Claude"),
        ("opencode", "OpenCode", "OpenCode"),
        ("codex", "CODEX", "Codex"),
        ("antigravity", "Antigravity", "Antigravity"),
        ("agy", "Antigravity", "Antigravity"),
    ])
    func sourceNoticeMatchesTheSelectedCLI(_ cli: String, _ source: String, _ label: String) {
        let configured = LocalMCPChoice(name: "qiaoshou", sources: [source], transport: "stdio", detectedLocally: true)
        let missing = LocalMCPChoice(name: "qiaoshou", sources: ["other"], transport: "stdio", detectedLocally: true)
        #expect(configured.missingSourceNotice(forCLI: cli) == nil)
        #expect(missing.missingSourceNotice(forCLI: cli) == "当前 \(label) 配置中未检测到此 MCP")
    }

    @Test func sourceNoticeSkipsUnknownCLIsAndUndetectedMCPs() {
        let undetected = LocalMCPChoice(name: "qiaoshou", sources: [], transport: "", detectedLocally: false)
        let configured = LocalMCPChoice(name: "qiaoshou", sources: ["codex"], transport: "stdio", detectedLocally: true)
        #expect(undetected.missingSourceNotice(forCLI: "claude-code") == nil)
        #expect(configured.missingSourceNotice(forCLI: "unknown-cli") == nil)
        #expect(configured.missingSourceNotice(forCLI: "") == nil)
    }
}
