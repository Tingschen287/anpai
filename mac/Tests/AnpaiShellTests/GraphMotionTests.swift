import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

/// Motion in the project panel and the employee editor (plan-part2 §2.2 动6). A windowless host runs no
/// animation, so these check sizes, state and how the sources are written; how it looks is a window check.
@MainActor struct GraphMotionTests {
    // MARK: D7 — the action status line

    @Test func theActionStatusIsOneLineHighInEveryState() throws {
        let long = PanelActionFailure(APIClientError.remote(status: 409, code: String(repeating: "GRAPH_CODE_", count: 6)))
        #expect(long.message.count > 40, "长到一行放不下")
        let phases: [PanelActionPhase] = [
            .running,
            .succeeded(try result(status: "succeeded", executed: true)),
            .succeeded(try result(status: "unknown", executed: false)),
            .failed(PanelActionFailure(APIClientError.remote(status: 409, code: "GRAPH_RERUN_NOT_STARTED"))),
            .failed(long),
        ]
        let heights = phases.map { size(GraphActionStatus(phase: $0) {}.frame(width: 270)).height }
        #expect(heights[0] > 0)
        #expect(Set(heights).count == 1, "\(heights)")
        #expect(size(GraphActionStatus(phase: .idle) {}).height == 0)
    }

    @Test func panelActionsMapStatusAndRetryAndUseMotionWithoutAWindow() throws {
        let failure = PanelActionFailure(APIClientError.remote(status: 409, code: "CONFLICT"))
        let success = try result(status: "succeeded", executed: true)
        #expect(PanelActionPhase.idle.statusMessage == nil)
        #expect(PanelActionPhase.running.statusMessage == "提交中…")
        #expect(PanelActionPhase.succeeded(success).statusMessage == success.message)
        #expect(PanelActionPhase.failed(failure).statusMessage == failure.message)
        #expect(PanelActionPhase.failed(failure).hasFailure)
        #expect(!PanelActionPhase.running.hasFailure)
        let context = try source("ContextColumn.swift")
        let declaration = try #require(context.range(of: "struct PluginActionStatusLine: View"))
        let statusLine = String(context[declaration.lowerBound...])
        for code in [try source("GraphPanelView.swift"), statusLine] {
            #expect(code.contains(".transition(Motion.insert(.micro))"))
            #expect(code.contains(".contentTransition(Motion.content(.text))"))
        }
        #expect(try source("PluginPanelView.swift").contains("PluginActionStatusLine(phase: actions.phase(for: request)) { actions.retry(request) }"))
        #expect(statusLine.contains("Button(\"再试一次\", action: retry).buttonStyle(TextButtonStyle())"))
        #expect(Motion.describe(.insert(.micro), reduced: true) == .passage(.fade))
        #expect(Motion.describe(.banner, reduced: true) != .passage(.drop))
    }

    // MARK: H4 — 保存 while it saves

    /// The timing is `LoadingSlotRule`'s, tested in `MotionTests`; this is what the button shows either way.
    @Test func theSaveSpinnerStandsWhereTheWordsWereWithoutChangingTheWidth() {
        for title in ["保存", "再试一次"] {
            #expect(size(BotSaveFace(title: title, spinning: true)) == size(BotSaveFace(title: title, spinning: false)))
            #expect(size(BotSaveLabel(title: title, saving: false)) == size(BotSaveFace(title: title, spinning: false)))
            #expect(hasSpinner(laidOut(BotSaveFace(title: title, spinning: true))))
            #expect(!hasSpinner(laidOut(BotSaveFace(title: title, spinning: false))))
            #expect(!hasSpinner(laidOut(BotSaveLabel(title: title, saving: true))), "前 300ms 不转")
        }
    }

    /// A first press renames the button to 再试一次 until the answer is known, and a refusal names it
    /// back while the spinner may still be up: one width through all of it.
    @Test func theSaveButtonKeepsOneWidthWhenItsTitleChanges() {
        // In the order a slow, refused save goes through them.
        let steps = [("保存", false), ("再试一次", false), ("再试一次", true), ("保存", true), ("保存", false)]
        let widths = steps.map { title, spinning in
            size(Button {} label: { BotSaveFace(title: title, spinning: spinning) }).width
        }
        #expect(Set(widths).count == 1, "\(widths)")
        // It is the longer title's width, so neither is cut.
        #expect(widths[0] == size(Button {} label: { Text("再试一次") }).width)
        // The view the button really holds is that wide under either title.
        for title in ["保存", "再试一次"] {
            #expect(size(Button {} label: { BotSaveLabel(title: title, saving: false) }).width == widths[0], "\(title)")
        }
    }

    /// `saving` is true only while a save is on its way, and every way out of it clears it.
    @Test func savingIsSetOnlyWhileASaveIsOnItsWay() async throws {
        for status in [200, 422, 0] {
            let transport = HeldTransport(status: status)
            let (editor, token) = try editor(transport)
            defer { try? FileManager.default.removeItem(at: token) }
            #expect(!editor.saving)
            let save = Task { await editor.save() }
            try await transport.arrived.wait()
            #expect(editor.saving && editor.busy, "status \(status)")
            transport.release.open()
            let saved = await save.value
            #expect((saved != nil) == (status == 200))
            #expect(!editor.saving && !editor.busy, "status \(status)")
        }
    }

    /// 载入最新 is busy too, but 保存 must not spin for it.
    @Test func loadingTheLatestIsNotSaving() async throws {
        let transport = HeldTransport(status: 200)
        let (editor, token) = try editor(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let load = Task { await editor.loadLatest() }
        try await transport.arrived.wait()
        #expect(editor.busy && !editor.saving)
        transport.release.open()
        await load.value
        #expect(!editor.busy && !editor.saving)
    }

    // MARK: B6 — moving, removing and adding an executor

    @Test func everyChangeToTheExecutorOrderIsAnimatedAndARemovedRowLeavesAtOnce() throws {
        let code = try source("BotEditor.swift")
        let card = try #require(code.range(of: "private func executorCard"))
        let helper = try #require(code.range(of: "private func executorAction"))
        let hint = try #require(code.range(of: "private func hint"))
        let actions = code[card.lowerBound..<helper.lowerBound]
        let actionButton = code[helper.lowerBound..<hint.lowerBound]
        #expect(actions.components(separatedBy: "executorAction(").count == 4, "上移、下移、删除")
        #expect(actions.range(of: #"executorAction\("上移",.*\{\s*editor\.moveExecutor\(id, by: -1\)"#, options: .regularExpression) != nil)
        #expect(actions.range(of: #"executorAction\("下移",.*\{\s*editor\.moveExecutor\(id, by: 1\)"#, options: .regularExpression) != nil)
        #expect(actions.range(of: #"executorAction\("移除",.*\{\s*editor\.removeExecutor\(id\)"#, options: .regularExpression) != nil)
        #expect(actionButton.contains("withAnimation(Motion.animation(.standard)) { action() }"))
        let append = #"withAnimation\(Motion\.animation\(\.standard\)\)\s*\{\s*editor\.executors\.append\("#
        #expect(code.range(of: append, options: .regularExpression) != nil, "添加")
        #expect(code.contains(".transition(Motion.appear)"))
    }

    // MARK: D6, F4, G1

    /// A refresh fades changed words only: no animation hangs on a whole list or on the selection.
    @Test func theGraphPanelAnimatesWordsNotListsOrTicks() throws {
        let code = try source("GraphPanelView.swift")
        for list in ["graph.projects", "graph.nodes", "graph.evidence", "graph.projectID", "graph.nodeID", "graph.evidenceID"] {
            #expect(!code.contains("value: \(list))"), "\(list)")
        }
        #expect(code.contains(".graphRefreshFade(node.displayStatus)"))
        #expect(code.contains(".contentTransition(Motion.content(.number(Double(selected))))"))
        // Another node's round takes the place; it does not roll from this one's.
        #expect(code.contains(".id(nodeID)"))
    }

    @Test func bothViewsPressWithTheSharedButtonStyles() throws {
        for file in ["GraphPanelView.swift", "BotEditor.swift"] {
            #expect(try !source(file).contains(".buttonStyle(.plain)"), "\(file)")
        }
    }

    // MARK: Helpers

    private func size<V: View>(_ view: V) -> NSSize { NSHostingView(rootView: view).fittingSize }

    private func laidOut<V: View>(_ view: V) -> NSView {
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 200, height: 40)
        host.layoutSubtreeIfNeeded()
        return host
    }

    private func hasSpinner(_ view: NSView) -> Bool {
        view is NSProgressIndicator || view.subviews.contains(where: hasSpinner)
    }

    private func source(_ file: String) throws -> String {
        let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell/\(file)")
        return try String(contentsOf: url, encoding: .utf8)
    }

    private func result(status: String, executed: Bool) throws -> PanelActionResult {
        let action: [String: Any] = [
            "id": "a1", "target": ["kind": "plugin", "plugin_id": "graph"], "action": "rerun_node", "arguments": [String: Any](),
            "effect": "local", "outcome": "allow", "status": status, "shadow": false, "executed": executed,
            "output_ref": NSNull(), "decision_id": NSNull(), "created_at": "2026-12-10T00:00:00Z",
        ]
        return PanelActionResult(try JSONDecoder().decode(AnpaiAPI.Action.self,
                                                          from: JSONSerialization.data(withJSONObject: action)))
    }

    private func editor(_ transport: HeldTransport) throws -> (BotEditorModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("test-token".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let bot = try JSONDecoder().decode(AnpaiAPI.Bot.self, from: HeldTransport.bot)
        return (BotEditorModel(client: client, bot: bot), token)
    }
}

/// Holds the one request until the test lets it go, then answers with `status` (0: the connection drops).
private final class HeldTransport: APITransport {
    static let bot = Data("""
        {"id":"b9","name":"主管","avatar":"circle","type":"worker","mode":"oneshot","version":1,
         "executors":[{"cli":"claude-code","model":"sonnet","effort":"high"}],"studio":"ai","brief":"说明",
         "listen":{"version":1,"rules":[]},"trust":"owner"}
        """.utf8)
    let arrived = TestLatch()
    let release = TestLatch()
    private let status: Int

    init(status: Int) { self.status = status }

    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        arrived.open()
        try await release.wait()
        if status == 0 { throw URLError(.networkConnectionLost) }
        let body = status == 200 ? Self.bot : Data(#"{"error":{"code":"INVALID","message":"m","request_id":"r"}}"#.utf8)
        return (body, HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }
}
