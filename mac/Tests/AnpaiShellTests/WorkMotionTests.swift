import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

/// Motion on the work page (plan-part2 §2.2 动5). Everything here is windowless: what an animation looks
/// like, the symbol swap and the card's travel can only be judged in a window.
@MainActor struct WorkMotionTests {
    @Test func everyPressableInTheWorkViewsUsesASharedStyle() throws {
        let code = try workViews()
        #expect(!code.contains(".buttonStyle(.plain)"))
        #expect(code.components(separatedBy: ".buttonStyle(RowButtonStyle(selected: task.id == model.selectedID))").count == 2, "活列表行")
        #expect(code.components(separatedBy: ".buttonStyle(ChatButtonStyle(radius: 12))").count == 2, "看板卡")
        #expect(try workViewsSource().components(separatedBy: #"SmallIconButton("list.bullet", help: "查看详情")"#).count == 2, "看板详情")
        #expect(code.components(separatedBy: ".buttonStyle(TextButtonStyle())").count == 7, "6 个使用统一样式的文字按钮")
    }

    /// The board and the detail swap without a transition (`WorkCardNoteTests` reads the detail 0.04s after
    /// the toggle), so nothing wraps that change in an animation: each one hangs on the value it follows.
    @Test func theWorkViewsAnimateByValueNotByWrappingTheSwap() throws {
        let code = try workViews()
        #expect(!code.contains("withAnimation"))
        #expect(code.contains(".motionMatched(id: task.id, in: cards)"), "B5")
        let source = try workViewsSource()
        #expect(source.components(separatedBy: #"accessibilityIdentifier("work-view-toggle")"#).count == 3, "E1")
        #expect(source.contains(#"Label("看板", systemImage: "chevron.left")"#), "E1 返回看板")
        #expect(source.contains(#"SmallIconButton("list.bullet", help: "查看详情")"#), "E1 查看详情")
        #expect(code.contains(".transition(Motion.banner)"))
        #expect(code.contains(".contentTransition(Motion.content(.number(Double(model.unreadableTasks))))"), "F3")
    }

    /// What a read brings lands at once (§3.1–3.2). An animation on the detail would slide what is
    /// already there, the evidence links included, and the micro curve stays on under 「减少动态效果」. A
    /// windowless host runs no animation, so the source is checked: these are all the values one hangs on.
    @Test func noAnimationHangsOnTheDetailsRead() throws {
        let code = try workViews()
        let calls = try NSRegularExpression(pattern: #"(?<!Motion)\.animation\s*\("#)
        let known = try NSRegularExpression(pattern: #"(?<!Motion)\.animation\(Motion\.animation\(\.\w+\), value: ([\w.]+)\)"#)
        let all = NSRange(code.startIndex..., in: code)
        let values = known.matches(in: code, range: all).compactMap { Range($0.range(at: 1), in: code).map { String(code[$0]) } }
        #expect(values.count == calls.numberOfMatches(in: code, range: all), "有一处动画没按这个写法，认不出它挂在哪")
        // Only the warning, its count, the board's columns and the sheet body's opacity animate.
        #expect(values.sorted() == ["model.unreadableTasks", "placement", "shown", "showsListWarning"])
    }

    /// A card keeps one test id while it changes column: whatever held it leaves at once (§3.2). A
    /// windowless host removes at once anyway, so the source is checked for a transition that fades out.
    @Test func nothingThatHoldsACardFadesOut() throws {
        #expect(!(try workViews()).contains("Motion.insert("))
    }

    @Test func aCardThatChangesColumnIsReadableOnceAsColumnsComeAndGo() throws {
        let (model, token) = try model()
        defer { try? FileManager.default.removeItem(at: token) }
        model.listPhase = .loaded
        model.tasks = [try task(state: "new")]
        let host = host(WorkView(model: model))
        #expect(count(host, id: "work-card-t1") == 1)
        let countLabel = try #require(nodes(host).first { $0.accessibilityIdentifier?() == "work-column-count-new" })
        #expect((countLabel.accessibilityLabel?() ?? textValue(countLabel)) == "1 件")
        #expect(!texts(host).contains("已取消"))
        model.tasks = [try task(state: "dropped")]
        settle(host)
        #expect(count(host, id: "work-card-t1") == 1)
        #expect(texts(host).contains("已取消"))
        model.tasks = [try task(state: "running")]
        settle(host)
        #expect(count(host, id: "work-card-t1") == 1)
        #expect(!texts(host).contains("已取消"))
    }

    /// H1: the words come from a flag the model already held back, so they are there on the first pass;
    /// once shown they stay 400ms, even when the cards arrive sooner. Then the board comes.
    @Test func theBoardsLoadingWordsStayAWhileWhenTheCardsArrive() async throws {
        let (model, token) = try model()
        defer { try? FileManager.default.removeItem(at: token) }
        model.listPhase = .loading
        model.listShowsProgress = true
        let shownAt = ContinuousClock.now
        let host = host(WorkView(model: model))
        #expect(texts(host).contains("正在读取…"))
        model.tasks = [try task(state: "new")]
        model.listShowsProgress = false
        model.listPhase = .loaded
        settle(host)
        let held = texts(host).contains("正在读取…")
        let early = count(host, id: "work-card-t1")
        // Only judged inside the hold: a slow machine may already be past it.
        if ContinuousClock.now - shownAt < .milliseconds(400) {
            #expect(held, "读取字样一闪就没了")
            #expect(early == 0)
        }
        let deadline = ContinuousClock.now + .seconds(30)
        while count(host, id: "work-card-t1") == 0, ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(50))
            host.layoutSubtreeIfNeeded()
        }
        #expect(count(host, id: "work-card-t1") == 1)
        #expect(!texts(host).contains("正在读取…"))
    }

    /// A retry after a failed read must not cover cards already on the board.
    @Test func aSlowRereadLeavesTheCardsOnTheBoard() throws {
        let (model, token) = try model()
        defer { try? FileManager.default.removeItem(at: token) }
        model.tasks = [try task(state: "new")]
        model.listPhase = .loading
        model.listShowsProgress = true
        let host = host(WorkView(model: model))
        #expect(count(host, id: "work-card-t1") == 1)
        #expect(!texts(host).contains("正在读取…"))
    }

    /// B5: a poll that reads the same columns moves nothing; only a card changing column does.
    @Test func theBoardsPlacementChangesOnlyWhenACardChangesColumn() throws {
        let (model, token) = try model()
        defer { try? FileManager.default.removeItem(at: token) }
        model.tasks = [try task(state: "new", graph: true)]
        model.projections["t1"] = try projection("blocked")
        let view = WorkView(model: model)
        let first = view.placement
        model.tasks = [try task(state: "new", graph: true)]
        model.projections["t1"] = try projection("rework")
        #expect(view.placement == first, "both are 等待中")
        model.projections["t1"] = try projection("submitted")
        #expect(view.placement == ["t1|pending"], "提交后进入待验收列")
        model.projections["t1"] = try projection("accepted")
        #expect(view.placement == ["t1|done"])
    }

    @Test func aCardOpensDetailAndCanReturnToTheBoard() throws {
        let (model, token) = try model()
        defer { try? FileManager.default.removeItem(at: token) }
        model.tasks = [try task(state: "new")]
        let host = host(WorkView(model: model))
        let card = try #require(nodes(host).first { $0.accessibilityIdentifier?() == "work-card-t1" })
        #expect(card.accessibilityPerformPress?() == true)
        settle(host)
        #expect(model.selectedID == "t1")
        #expect(count(host, id: "work-card-t1") == 0)
        let back = try #require(nodes(host).first { $0.accessibilityIdentifier?() == "work-view-toggle" })
        #expect(back.accessibilityPerformPress?() == true)
        settle(host)
        #expect(count(host, id: "work-card-t1") == 1)
        // Choosing the same task in the sidebar is a fresh navigation request.
        model.beginSelecting("t1")
        settle(host)
        #expect(count(host, id: "work-card-t1") == 0)
    }

    /// D5: no empty state before the read is done; what it brings is there right after.
    @Test func aDetailThatFinishesReadingIsReadableAtOnce() throws {
        let (model, token) = try model()
        defer { try? FileManager.default.removeItem(at: token) }
        model.tasks = [try task(state: "new")]
        model.selectedID = "t1"
        model.detailPhase = .loading
        let host = host(WorkView(model: model))
        let toggle = try #require(nodes(host).first { $0.accessibilityIdentifier?() == "work-view-toggle" })
        #expect(toggle.accessibilityPerformPress?() == true)
        settle(host)
        #expect(!texts(host).contains("还没有执行记录"))
        model.detailPhase = .loaded
        settle(host)
        #expect(texts(host).contains("还没有执行记录"))
        #expect(texts(host).contains("还没有验收记录"))
    }

    // MARK: Helpers

    private func workViews() throws -> String {
        ViewSourceGuard.code(try workViewsSource())
    }

    private func workViewsSource() throws -> String {
        let file = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell/WorkViews.swift")
        return try String(contentsOf: file, encoding: .utf8)
    }

    /// Its reads never return, so the view's own polling cannot change what the test set.
    private func model() throws -> (WorkModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token,
                                   transport: SilentTransport())
        return (WorkModel(client: client), token)
    }

    private func projection(_ state: String) throws -> WorkModel.Projection {
        try JSONDecoder().decode(WorkModel.Projection.self, from: JSONSerialization.data(withJSONObject: [
            "source_state": state, "applied": true, "blocked_reason": NSNull(),
        ]))
    }

    private func task(state: String, graph: Bool = false) throws -> AnpaiAPI.Task {
        try JSONDecoder().decode(AnpaiAPI.Task.self, from: JSONSerialization.data(withJSONObject: [
            "id": "t1", "title": "一件活", "owner_bot": "b1", "change": true, "line_id": NSNull(),
            "graph_ref": graph ? ["project": "p", "node": "n"] : NSNull(), "state": state,
            "evidence": [], "external_ref": NSNull(),
            "created_by": "owner", "revision": 1,
        ]))
    }

    private func host(_ view: some View) -> NSView {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 1400, height: 700)
        host.layoutSubtreeIfNeeded()
        return host
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
        host.layoutSubtreeIfNeeded()
    }

    private func nodes(_ root: Any) -> [AnyObject] {
        var result: [AnyObject] = []
        func walk(_ element: Any, _ depth: Int) {
            guard depth < 60 else { return }
            let node = element as AnyObject
            result.append(node)
            for child in (node.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
        }
        walk(root, 0)
        return result
    }

    private func count(_ host: NSView, id: String) -> Int {
        nodes(host).filter { $0.accessibilityIdentifier?() == id }.count
    }

    private func texts(_ host: NSView) -> [String] {
        nodes(host).compactMap(textValue)
    }

    private func textValue(_ node: AnyObject) -> String? {
        let selector = NSSelectorFromString("accessibilityValue")
        guard let item = node as? NSObject, item.responds(to: selector) else { return nil }
        return item.perform(selector)?.takeUnretainedValue() as? String
    }
}

private actor SilentTransport: APITransport {
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        try await Task.sleep(for: .seconds(3_600))
        throw URLError(.timedOut)
    }
}
