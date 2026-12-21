import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

@MainActor struct ChatRichTextTests {
    private typealias Rich = ChatRichText
    private let session = AnpaiAPI.Session(id: "s", bot_id: "bot", bot_version: 1, cli: "stub", cli_session_id: nil,
                                           state: "idle", origin: "human", workdir: "fixture", started_at: "today")
    private let receipt = AnpaiAPI.SessionTurn(id: "t", session_id: "s", state: "succeeded", started_at: "today")
    private var turn: ConversationModel.Turn {
        .init(id: "t", sessionID: "s", state: "succeeded", inputMID: "q", kind: .conversation)
    }
    private func record(reply: Bool) -> AnpaiAPI.SessionMessage {
        let ref = AnpaiAPI.Ref(path: "fixture", sha256: String(repeating: reply ? "b" : "a", count: 64))
        return .init(seq: reply ? 2 : 1, session_id: "s", created_at: "today",
                     message: .init(mid: reply ? "a" : "q", thread: "s", to: reply ? "local" : "bot",
                                    kind: reply ? "handoff" : "question", body_ref: ref, from: reply ? "bot" : "local",
                                    trust: "owner", hop: 0), turn_id: "t")
    }
    private func confirmed(_ records: [AnpaiAPI.SessionMessage], in sessions: [AnpaiAPI.Session]? = nil,
                           turns: [ConversationModel.Turn]? = nil, statuses: [AnpaiAPI.SessionTurn]? = nil,
                           excluded: Set<String> = []) -> Set<String> {
        ConversationModel.confirmedReplies(records, sessions: sessions ?? [session], statuses: statuses ?? [receipt],
                                           turns: turns ?? [turn], excluded: excluded)
    }

    @Test func onlyDirectOwnerRepliesWithUniqueProvenance() {
        let q = record(reply: false), a = record(reply: true)
        #expect(confirmed([q, a]) == ["a"])
        for origin in ["event", "dispatch", "unknown"] {
            var other = session
            other.origin = origin
            #expect(confirmed([q, a], in: [other]).isEmpty)
        }
        for trust in ["external", "colleague", "unknown", ""] {
            var external = a
            external.message.trust = trust
            #expect(confirmed([q, external]).isEmpty)
        }
        let changes: [(inout AnpaiAPI.SessionMessage) -> Void] = [
            { $0.message.kind = "dispatch" }, { $0.message.thread = "other" },
            { $0.message.from = "other" }, { $0.message.to = "other" }, { $0.message.hop = 1 },
            { $0.message.trust = "external" }, { $0.session_id = "other" }, { $0.turn_id = nil },
            { $0.turn_id = "other" }, { $0.message.mid = "" }
        ]
        for change in changes {
            var input = q, output = a
            change(&input)
            change(&output)
            #expect(confirmed([input, a]).isEmpty)
            #expect(confirmed([q, output]).isEmpty)
        }
        #expect(confirmed([a]).isEmpty)
        #expect(confirmed([q, a, a]).isEmpty)
        #expect(confirmed([q, a], excluded: ["q"]).isEmpty)
        #expect(confirmed([q, a], excluded: ["a"]).isEmpty)
        #expect(confirmed([q, a], statuses: []).isEmpty)
        var wrong = receipt
        wrong.session_id = "other"
        #expect(confirmed([q, a], statuses: [wrong]).isEmpty)
        var conflict = turn
        conflict.inputMID = "other"
        #expect(confirmed([q, a], turns: [conflict]).isEmpty)
        #expect(confirmed([q, a], turns: [turn, conflict]).isEmpty)
        #expect(confirmed([q, a], turns: []).isEmpty)
        var pending = receipt
        pending.state = "running"
        #expect(confirmed([q, a], statuses: [pending]).isEmpty)
    }

    @Test func streamRemainsLiteralUntilReceiptThenReplaysInPlace() throws {
        var live = turn
        live.state = "running"
        let partial = "**可信** [说明](https://example.org"
        live.chunks[0] = partial
        let first = try #require(ConversationMotion.streamedReply(of: live, inHistory: false).first)
        #expect(first.message.richText == nil && first.message.source == nil)
        live.chunks[1] = ")"
        live.state = "succeeded"
        let final = try #require(ConversationMotion.streamedReply(of: live, inHistory: false).first)
        #expect(first.id == final.id && final.message.richText == nil)
        #expect(ConversationRow.turn(live).viewID == ConversationRow.turn(turn).viewID)
        let a = record(reply: true)
        var row = ConversationModel.History(id: "a", text: live.text, outgoing: false, turnID: "t", source: a)
        #expect(row.source?.message.trust == "owner" && row.source?.message.from == "bot")
        #expect(row.source?.message.kind == "handoff" && row.source?.turn_id == "t")
        #expect(row.richText == nil)
        let question = record(reply: false)
        var untrusted = a
        untrusted.message.trust = "external"
        row.source = untrusted
        row.applyReceipt(confirmed([question, untrusted]))
        #expect(row.richText == nil && !row.confirmedReply)
        row.source = a
        row.applyReceipt(confirmed([question, a]))
        let stored = try #require(ConversationMotion.storedReplies([row], of: live).first)
        #expect(stored.id == first.id)
        #expect(stored.message.richText != nil)
        #expect(stored.message.text == partial + ")")
        var replay = turn
        replay.inputMID = nil
        #expect(confirmed([record(reply: false), a], turns: [replay]) == ["a"])
        var retry = ConversationModel.History(id: "a", text: "", outgoing: false, turnID: "t",
                                               failedBody: a.message.body_ref, source: a)
        retry.applyReceipt(confirmed([question, a], turns: [replay]))
        #expect(retry.richText == nil && retry.confirmedReply)
        retry.restoreBody(live.text)
        #expect(retry.richText == stored.message.richText)
        #expect(ConversationMotion.streamedReply(of: live, inHistory: true).isEmpty)
    }

    @Test func blocksAndLiteralUnsupportedSyntax() throws {
        let source = "## 标题\n**结论**：对照\n- 空格\n2. 备注 `remarks`\n> 原话\n~~原样~~\n\n保留"
        let parsed = try #require(Rich.parse(source))
        #expect(parsed.blocks == [
            .heading(2, [.text("标题")]), .paragraph([.bold("结论"), .text("：对照")]),
            .item("•", [.text("空格")]), .item("2.", [.text("备注 "), .code("remarks")]),
            .quote(1, [.text("原话")]), .paragraph([.text("~~原样~~")]),
            .paragraph([.text("")]), .paragraph([.text("保留")])
        ])
        #expect(Rich.attributed([.bold("结论")], dark: false).inlinePresentationIntent == .stronglyEmphasized)
    }

    @Test func pipeTablesAndWholeBlockFallback() throws {
        let good = "| 样表 | 结果 |\n|:---|---:|\n|**宽表**| `通过` |"
        let rows: [[[Rich.Span]]] = [[[.text("样表")], [.text("结果")]], [[.bold("宽表")], [.code("通过")]]]
        #expect(Rich.parse(good)?.blocks == [.table(rows)])
        #expect(Rich.parse("a | b\n--- | ---\nx | y")?.blocks.count == 1)
        let wide = Array(repeating: "列", count: Rich.maxColumns + 1).joined(separator: "|")
        let separator = Array(repeating: "---", count: Rich.maxColumns + 1).joined(separator: "|")
        let tall = good + String(repeating: "\n| 1 | 2 |", count: Rich.maxRows)
        for invalid in ["|---|---|\n|1|2|", "| |b|\n|---|---|", "|a|b|\n|x|y|",
                        good + "\n|[文档](https://example.org)|", wide + "\n" + separator, tall] {
            let document = try #require(Rich.parse(invalid + "\n**后文**"))
            #expect(document.blocks == [.paragraph([.text(invalid)]), .paragraph([.bold("后文")])])
        }
    }

    @Test func codeKeepsWhitespaceAndHasNoLinks() throws {
        let code = "  \t**原样** [链接](https://example.org)  "
        let longLine = String(repeating: "x", count: 400)
        let body = code + "\r\n\r\n" + longLine + "\r\n"
        let source = "`" + code + "`\n```swift\r\n" + body + "```"
        #expect(Rich.parse(source)?.blocks == [.paragraph([.code(code)]), .code(body)])
        let run = Rich.attributed([.code(code)], dark: true)
        #expect(String(run.characters) == code && run.runs.compactMap(\.link).isEmpty)
        #expect(run.font != nil)
    }

    @Test func explicitHTTPSOnlyAndHostIsVisible() throws {
        let target = "https://example.org:8443/docs?q=1"
        let url = try #require(URL(string: target))
        let spans: [Rich.Span] = [.link(label: "elsewhere.test", url: url, host: "example.org")]
        #expect(Rich.parse("[elsewhere.test](\(target))")?.blocks == [.paragraph(spans)])
        let visible = Rich.attributed(spans, dark: false)
        #expect(String(visible.characters) == "elsewhere.test (example.org)")
        #expect(visible.runs.compactMap(\.link) == [url])
        #expect(Rich.parse(target)?.blocks == [.paragraph([.link(label: target, url: url, host: "example.org")])])
        let balanced = "https://example.org/docs(v1)"
        #expect(Rich.parse("[说明](\(balanced))")?.blocks ==
                [.paragraph([.link(label: "说明", url: URL(string: balanced)!, host: "example.org")])])
        #expect(Rich.parse("[说明](https://example.org/docs(v1)") == nil)
        #expect(Rich.parse("[说明](https://example.org/((((x))))/a)") == nil)
        for bad in ["https://example.org/%0A", "https://example.org/%E2%80%AE", "http://example.org", "file:///a", "javascript:alert(1)", "//example.org", "/tmp/a",
                    "https://", "https://@example.org", "https://name@example.org", "https:///x", "https://a..b",
                    "https://.test", "https://-a.test", "https://a_b.test", "https://a.test:99999", "https://a%2eb",
                    "https://127.1", "https://bad\\@example.org", "https://a.test\u{202E}"] {
            #expect(Rich.destination(bad) == nil)
            #expect(Rich.parse("[链接](\(bad))") == nil)
        }
    }

    @Test func joinedEmojiKeepsTheSurroundingReplyRich() throws {
        let emoji = "👩‍💻"
        let target = try #require(URL(string: "https://example.org/docs"))
        let source = "**开头\(emoji)结尾** [文档](\(target.absoluteString))\n- 下一项 \(emoji)"
        let document = try #require(Rich.parse(source))
        #expect(document.blocks == [
            .paragraph([.bold("开头"), .text(emoji), .bold("结尾"), .text(" "),
                        .link(label: "文档", url: target, host: "example.org")]),
            .item("•", [.text("下一项 \(emoji)")]),
        ])
        let flag = "\u{1F3F4}\u{E0067}\u{E0062}\u{E0073}\u{E0063}\u{E0074}\u{E007F}"
        #expect(Rich.parse("**旗\(flag)帜**")?.blocks == [.paragraph([.bold("旗"), .text(flag), .bold("帜")])])
        let label = "[\(emoji)](\(target.absoluteString))"
        #expect(Rich.parse("**说明** \(label)")?.blocks == [.paragraph([.bold("说明"), .text(" "), .text(label)])])
        #expect(Rich.parse(source + "\u{202e}") == nil)
        #expect(Rich.destination("https://example.org/%E2%80%8D") == nil)
    }

    @Test func hostileOrIncompleteContentCannotCreateControls() {
        let link = "[链接](https://example.org)"
        for value in ["!" + link, "<script>" + link + "</script>", "<img src='https://example.org/a'>",
                      "\r" + link, "\u{1b}[31m" + link, "\u{202e}" + link, "\u{0}" + link, "**没写完", "`没写完",
                      "[未闭合](https://example.org", "```\n" + link, String(repeating: ">", count: Rich.maxDepth + 1) + link,
                      String(repeating: "[", count: 64) + link, String(repeating: "x", count: Rich.maxBytes + 1),
                      String(repeating: "**a** ", count: Rich.maxNodes / 2 + 1)] {
            #expect(Rich.parse(value) == nil)
        }
        #expect(DisplayText.literal("文\u{0}本\u{202e}\t\n") == "文本\t\n")
        #expect(DisplayText.literal("[已打码]") == "［已打码］")
    }

    @Test func boundedScrollAndCopyStayInsideReplyAndPlainPathsDoNotDetectLinks() throws {
        let path = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell/ConversationViews.swift")
        let views = try String(contentsOf: path, encoding: .utf8)
        let rich = try #require(views.range(of: "private struct RichReply"))
        let end = try #require(views.range(of: "struct ChatRoster"))
        let body = views[rich.lowerBound..<end.lowerBound]
        #expect(body.components(separatedBy: "ScrollView(.horizontal)").count == 3)
        #expect(body.contains("copy(source)") && body.contains("copy(value)"))
        #expect(body.contains(".frame(width: width") && body.contains(".fixedSize()"))
        #expect(body.contains("ChatRichText.destination(url.absoluteString)"))
        #expect(views.contains("Text(verbatim: Self.cursorText(DisplayText.literal(row.text)))"))
        #expect(views.contains("PlainExternalText(value: row.text)"))
        #expect(views.contains("Text(verbatim: DisplayText.literal(value)).textSelection(.enabled)"))
        #expect(!views.contains("DisplayText.attributed(row.text)"))
    }
}
