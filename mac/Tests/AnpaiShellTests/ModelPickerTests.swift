import Foundation
import Testing
@testable import AnpaiShell

private func capabilities() -> [String: Any] {
    [
        "resume": NSNull(), "stream_json": NSNull(), "interrupt": NSNull(), "json_schema": NSNull(),
        "sandbox": "unknown", "native_resume_exclusive": NSNull(), "plan_mode_read_only": NSNull(),
        "service_lease_required": true,
    ]
}

private func connectorJSON(_ id: String, models: [[String: Any]]? = nil, efforts: [String]? = nil,
                           error: String? = nil) -> [String: Any] {
    var item: [String: Any] = ["id": id, "version": NSNull(), "capabilities": capabilities(),
                               "unavailable_reason": NSNull()]
    if let models { item["models"] = models }
    if let efforts { item["supported_efforts"] = efforts }
    if let error { item["model_discovery_error"] = error }
    return item
}

private func modelJSON(_ id: String, _ source: String, efforts: [String]? = nil) -> [String: Any] {
    var item: [String: Any] = ["id": id, "source": source]
    if let efforts { item["supported_efforts"] = efforts }
    return item
}

private func botJSON(cli: String, model: String, effort: String, reasoning: [String: String]? = nil) -> [String: Any] {
    var executor: [String: Any] = ["cli": cli, "model": model, "effort": effort]
    if let reasoning { executor["reasoning"] = reasoning }
    return ["id": "b9", "name": "主管", "avatar": "circle", "type": "worker", "mode": "oneshot", "version": 1,
            "executors": [executor], "studio": "ai", "brief": "说明",
            "listen": ["version": 1, "rules": []], "trust": "owner"]
}

private func decodedBot(_ value: [String: Any]) throws -> AnpaiAPI.Bot {
    try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: value))
}

/// Answers the catalog query, and the plain list when the catalog query is refused. `holds` parks the
/// catalog answer until the test lets it go, so a late reply can be watched.
private actor CatalogTransport: APITransport {
    private(set) var queries: [String] = []
    private var catalog: [[String: Any]]
    private var status: Int
    private let legacy: [[String: Any]]
    private let holds: Bool
    private let arrived = TestLatch()
    private let gate = TestLatch()

    init(catalog: [[String: Any]], status: Int = 200, legacy: [[String: Any]] = [], holds: Bool = false) {
        self.catalog = catalog; self.status = status; self.legacy = legacy; self.holds = holds
    }

    func setCatalog(_ items: [[String: Any]], status: Int = 200) {
        catalog = items; self.status = status
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let parts = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!
        let query = (parts.queryItems ?? []).map { "\($0.name)=\($0.value ?? "")" }.joined(separator: "&")
        queries.append(query)
        let wantsCatalog = query.contains("catalog=1")
        if wantsCatalog, holds {
            arrived.open()
            try await gate.wait()
        }
        let code = wantsCatalog ? status : 200
        let items = wantsCatalog ? catalog : legacy
        let body: Any = code == 200
            ? ["items": items]
            : ["error": ["code": "INVALID_REQUEST", "message": "m", "request_id": "r"]]
        return (try JSONSerialization.data(withJSONObject: body),
                HTTPURLResponse(url: request.url!, statusCode: code, httpVersion: nil, headerFields: nil)!)
    }

    func release() { gate.open() }
    func waitUntilArrived() async throws { try await arrived.wait() }
}

private func catalogClient(_ transport: CatalogTransport) throws -> (APIClient, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("test-token".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    return (try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport), token)
}

/// The catalog, the level track and the two layers over them: grouping, filtering, hand-typed ids,
/// late answers, a failed refresh, and what happens to a level the new combination does not prove.
struct ModelPickerTests {
    // MARK: pure rules

    @Test func modelsGroupByTheirFirstSlashKeepOneSpellingAndStaySearchable() {
        let catalog = ConnectorCatalog(models: [
            .init(id: "jwipc/deepseek-v4.1-flash", source: "configured"),
            .init(id: "jwipc/deepseek-v4.1-flash", source: "bundled"),
            .init(id: "opencode/gpt-5", source: "bundled"),
            .init(id: "opencode-go/kimi", source: "configured"),
            .init(id: "sonnet", source: "configured"),
        ], efforts: ["default", "low", "medium", "high"], loaded: true)

        let all = ModelCatalog.sections(current: "", query: "", cli: "opencode",
                                        history: ["旧模型"], catalog: catalog)
        #expect(all.map(\.title) == ["常用 / 推荐", "JWIPC", "OpenCode", "OpenCode Go", "其他模型"])
        #expect(all[1].models.map(\.id) == ["jwipc/deepseek-v4.1-flash"])
        #expect(all[1].models.first?.origin == .configured)
        #expect(all[2].models.first?.origin == .bundled)
        #expect(all[4].models.map(\.id) == ["sonnet"])
        #expect(all[0].models.map(\.id) == ["旧模型"])

        // A model other employees already use is listed once, in the common section.
        let shared = ModelCatalog.sections(current: "", query: "", cli: "opencode",
                                           history: ["sonnet", "旧模型"], catalog: catalog)
        #expect(shared.flatMap { $0.models }.filter { $0.id == "sonnet" }.count == 1)
        #expect(shared[0].models.map(\.id) == ["sonnet", "旧模型"])
        #expect(!shared.map(\.title).contains("其他模型"))

        // Search looks at the id and at the provider group.
        let typed = ModelCatalog.sections(current: "", query: "opencode", cli: "opencode",
                                          history: ["旧模型"], catalog: catalog)
        #expect(typed.map(\.title) == ["OpenCode", "OpenCode Go"])
        let byModel = ModelCatalog.sections(current: "", query: "FLASH", cli: "opencode",
                                            history: [], catalog: catalog)
        #expect(byModel.map(\.title) == ["JWIPC"])
    }

    @Test func theChosenModelStaysVisibleWhenTheCatalogNoLongerListsIt() {
        let sections = ModelCatalog.sections(current: "retired/model", query: "", cli: "opencode",
                                             history: [], catalog: ConnectorCatalog(loaded: true))
        #expect(sections.map(\.title) == ["当前模型"])
        #expect(sections[0].models.map(\.id) == ["retired/model"])
        #expect(sections[0].models.first?.origin == .current)
        // An empty catalog still leaves the safe defaults and history to choose from.
        let empty = ModelCatalog.sections(current: "", query: "", cli: "claude-code",
                                          history: ["旧模型"], catalog: ConnectorCatalog(loaded: true))
        #expect(empty.map(\.title) == ["常用 / 推荐"])
        #expect(empty[0].models.map(\.id) == ["旧模型", "sonnet"])
    }

    @Test func aHandTypedModelIdMustHaveNoSpaceNoControlCharacterAndNoLeadingDash() {
        #expect(AnpaiAPI.ConnectorModel.isValidID("jwipc/deepseek-v4.1-flash"))
        #expect(AnpaiAPI.ConnectorModel.isValidID("sonnet"))
        #expect(!AnpaiAPI.ConnectorModel.isValidID(""))
        #expect(!AnpaiAPI.ConnectorModel.isValidID("-rf"))
        #expect(!AnpaiAPI.ConnectorModel.isValidID("two words"))
        #expect(!AnpaiAPI.ConnectorModel.isValidID("tab\there"))
        #expect(!AnpaiAPI.ConnectorModel.isValidID("line\nbreak"))
        #expect(!AnpaiAPI.ConnectorModel.isValidID("zero\u{0}byte"))
        #expect(!AnpaiAPI.ConnectorModel.isValidID(String(repeating: "a", count: 161)))
        #expect(AnpaiAPI.ConnectorModel.isValidID(String(repeating: "a", count: 160)))
    }

    @Test func theTrackShowsTheIntersectionOfConnectorAndModelLevels() {
        let opencode = EffortSupport.resolve(connector: ["default", "low", "medium", "high"],
                                             model: ["default", "low", "medium", "high"])
        #expect(opencode.levels == ["default", "low", "medium", "high"] && opencode.proven)
        let codex = EffortSupport.resolve(connector: ["low", "medium", "high", "xhigh", "max"],
                                          model: ["low", "medium", "high", "xhigh", "max"])
        #expect(codex.levels == ["low", "medium", "high", "xhigh", "max"] && codex.proven)
        let kimi = EffortSupport.resolve(connector: ["default"], model: nil)
        #expect(kimi.levels == ["default"] && kimi.proven)
        let narrowed = EffortSupport.resolve(connector: ["low", "medium", "high"], model: ["low", "high"])
        #expect(narrowed.levels == ["low", "high"])
        // A model with no proven level keeps the connector's list, marked unconfirmed.
        let unproven = EffortSupport.resolve(connector: ["low", "high"], model: [])
        #expect(unproven.levels == ["low", "high"] && !unproven.proven)
        // An older service says nothing: the five levels the app has always offered stay.
        let unknown = EffortSupport.resolve(connector: nil, model: nil)
        #expect(unknown.levels == ["low", "medium", "high", "xhigh", "max"] && !unknown.proven)
        #expect(EffortSupport.label("default") == "默认" && EffortSupport.label("xhigh") == "更高")
    }

    // MARK: the editor

    @MainActor @Test func aCatalogAnswerForARowThatMovedOnIsDropped() async throws {
        let transport = CatalogTransport(catalog: [connectorJSON("opencode",
            models: [modelJSON("opencode/a", "configured")], efforts: ["default", "low", "medium", "high"])],
            holds: true)
        let (client, token) = try catalogClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.executors[0].cli = "opencode"
        let row = editor.executors[0].id
        let load = Task { await editor.loadCatalog(row: row) }
        try await transport.waitUntilArrived()
        editor.executors[0].cli = "codex"
        await transport.release()
        await load.value
        #expect(editor.catalog(for: editor.executors[0]) == nil)
    }

    @MainActor @Test func aFailedRefreshKeepsTheLastListAndSaysSo() async throws {
        let transport = CatalogTransport(catalog: [connectorJSON("opencode",
            models: [modelJSON("opencode/a", "configured")], efforts: ["default", "low", "medium", "high"])])
        let (client, token) = try catalogClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.executors[0].cli = "opencode"
        let row = editor.executors[0].id
        await editor.loadCatalog(row: row)
        #expect(editor.catalog(for: editor.executors[0])?.models.map(\.id) == ["opencode/a"])

        await transport.setCatalog([connectorJSON("opencode", models: [], error: "timeout")])
        await editor.loadCatalog(row: row, refresh: true)
        let stale = try #require(editor.catalog(for: editor.executors[0]))
        #expect(stale.stale && stale.models.map(\.id) == ["opencode/a"] && stale.error == "timeout")
        #expect(editor.modelSections(row: row, query: "").flatMap { $0.models }.map(\.id).contains("opencode/a"))
        #expect(await transport.queries.last == "catalog=1&refresh=1")
    }

    @MainActor @Test func anOlderServiceThatRefusesTheQueryStillLoadsThePlainList() async throws {
        let transport = CatalogTransport(catalog: [], status: 400,
                                          legacy: [connectorJSON("claude-code"), connectorJSON("codex")])
        let (client, token) = try catalogClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let items = try await client.connectorsCatalog()
        #expect(items.map(\.id) == ["claude-code", "codex"])
        #expect(items.allSatisfy { $0.models == nil && $0.supported_efforts == nil })
        #expect(await transport.queries == ["catalog=1", ""])
    }

    @MainActor @Test func switchingModelKeepsALegalLevelAndAsksWhenTheNewOneDoesNotProveIt() async throws {
        let transport = CatalogTransport(catalog: [connectorJSON("codex",
            models: [modelJSON("gpt-5-codex", "bundled", efforts: ["low", "medium", "high", "xhigh", "max"]),
                     modelJSON("tiny", "bundled", efforts: ["low"])],
            efforts: ["low", "medium", "high", "xhigh", "max"])])
        let (client, token) = try catalogClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client,
                                    bot: try decodedBot(botJSON(cli: "codex", model: "gpt-5-codex", effort: "high")))
        let row = editor.executors[0].id
        await editor.loadCatalog(row: row)
        #expect(editor.effortSupport(for: editor.executors[0]).levels == ["low", "medium", "high", "xhigh", "max"])
        #expect(editor.effortNotice(for: editor.executors[0]) == nil)

        editor.chooseModel("tiny", row: row)
        #expect(editor.executors[0].model == "tiny")
        #expect(editor.executors[0].effort == "high", "an unproven level stays in the draft")
        #expect(editor.effortNeedsChoice.contains(row))
        #expect(editor.effortNotice(for: editor.executors[0])?.contains("请从") == true)

        editor.chooseEffort("low", row: row)
        #expect(!editor.effortNeedsChoice.contains(row))
        #expect(editor.effortNotice(for: editor.executors[0]) == nil)
        #expect(editor.problems[.effort(row)] == nil)
    }

    @MainActor @Test func anOldLevelTheNewEvidenceDoesNotProveIsStillSavedAsItIs() async throws {
        let transport = CatalogTransport(catalog: [connectorJSON("acp", models: [], efforts: ["default"])])
        let (client, token) = try catalogClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client,
                                    bot: try decodedBot(botJSON(cli: "acp", model: "kimi-code/kimi-for-coding", effort: "low")))
        let row = editor.executors[0].id
        await editor.loadCatalog(row: row)
        #expect(editor.effortSupport(for: editor.executors[0]).levels == ["default"])
        #expect(editor.executors[0].effort == "low")
        #expect(!editor.effortNeedsChoice.contains(row), "nothing was changed, so nothing has to be chosen")
        #expect(editor.effortNotice(for: editor.executors[0])?.contains("仍按原样保存") == true)
        #expect(editor.problems[.effort(row)] == nil)
    }

    @MainActor @Test func reasoningSurvivesUntilTheExecutorOrTheModelChanges() async throws {
        let transport = CatalogTransport(catalog: [connectorJSON("codex",
            models: [modelJSON("gpt-5-codex", "bundled", efforts: ["low", "medium", "high", "xhigh", "max"])],
            efforts: ["low", "medium", "high", "xhigh", "max"])])
        let (client, token) = try catalogClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: try decodedBot(botJSON(
            cli: "codex", model: "gpt-5-codex", effort: "high",
            reasoning: ["default": "medium", "min": "low", "max": "max"])))
        let row = editor.executors[0].id
        #expect(editor.executors[0].reasoning?.default == "medium")
        await editor.loadCatalog(row: row)
        editor.chooseEffort("low", row: row)
        #expect(editor.executors[0].reasoning?.default == "medium", "only the level changed")
        editor.chooseModel("other", row: row)
        #expect(editor.executors[0].reasoning == nil)
    }

    @MainActor @Test func aNewRowStartsFromTheLevelTheCatalogProves() async throws {
        let transport = CatalogTransport(catalog: [connectorJSON("acp", models: [], efforts: ["default"])])
        let (client, token) = try catalogClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.executors[0].cli = "acp"
        let row = editor.executors[0].id
        await editor.loadCatalog(row: row)
        editor.chooseExecutor("acp", row: row)
        #expect(editor.executors[0].effort == "default")
    }
}
