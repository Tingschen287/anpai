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

    @Test(arguments: ["failed", "interrupted"])
    func terminalOwnerRepliesRenderMarkdown(state: String) throws {
        let question = record(reply: false), reply = record(reply: true)
        var terminalReceipt = receipt
        terminalReceipt.state = state
        var terminalTurn = turn
        terminalTurn.state = state

        let verified = confirmed([question, reply], turns: [terminalTurn], statuses: [terminalReceipt])
        #expect(verified == [reply.message.mid])
        var row = ConversationModel.History(id: reply.message.mid, text: "## 汇总\n**结果**：`Markdown`",
                                            outgoing: false, turnID: terminalTurn.id, source: reply)
        row.applyReceipt(verified)
        #expect(row.confirmedReply)
        let rich = try #require(row.richText)
        #expect(rich.blocks == [
            .heading(2, [.text("汇总")]),
            .paragraph([.bold("结果"), .text("："), .code("Markdown")]),
        ])
        #expect(rich.lastPreviewLine == "结果：Markdown")
    }

    @Test func nonterminalExternalAndMismatchedRepliesStayPlain() {
        let question = record(reply: false), reply = record(reply: true)
        var status = receipt
        var matchingTurn = turn
        for state in ["running", "cancel_pending", "unknown"] {
            status.state = state
            matchingTurn.state = state
            #expect(confirmed([question, reply], turns: [matchingTurn], statuses: [status]).isEmpty)
        }

        status.state = "failed"
        var runningTurn = turn
        runningTurn.state = "running"
        #expect(confirmed([question, reply], turns: [runningTurn], statuses: [status]).isEmpty)

        matchingTurn.state = "failed"
        var externalSession = session
        externalSession.origin = "event"
        #expect(confirmed([question, reply], in: [externalSession],
                          turns: [matchingTurn], statuses: [status]).isEmpty)
        for trust in ["external", "colleague"] {
            var untrustedReply = reply
            untrustedReply.message.trust = trust
            #expect(confirmed([question, untrustedReply], turns: [matchingTurn], statuses: [status]).isEmpty)
        }
    }

    @Test func blocksAndLiteralUnsupportedSyntax() throws {
        let source = "## 标题\n**结论**：对照\n- 空格\n2. 备注 `remarks`\n> 原话\n~~原样~~\n\n保留"
        let parsed = try #require(Rich.parse(source))
        #expect(parsed.blocks == [
            .heading(2, [.text("标题")]), .paragraph([.bold("结论"), .text("：对照")]),
            .item("•", [.text("空格")]), .item("2.", [.text("备注 "), .code("remarks")]),
            .quote(1, [.text("原话")]), .paragraph([.strike("原样")]),
            .paragraph([.text("")]), .paragraph([.text("保留")])
        ])
        #expect(Rich.attributed([.bold("结论")], dark: false).inlinePresentationIntent == .stronglyEmphasized)
        #expect(Rich.attributed([.italic("斜")], dark: false).inlinePresentationIntent == .emphasized)
    }

    @Test func pipeTablesAndWholeBlockFallback() throws {
        let good = "| 样表 | 结果 |\n|:---|---:|\n|**宽表**| `通过` |"
        let rows: [[[Rich.Span]]] = [[[.text("样表")], [.text("结果")]], [[.bold("宽表")], [.code("通过")]]]
        #expect(Rich.parse(good)?.blocks == [.table([.leading, .trailing], rows)])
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

    @Test func headerOnlyTableRenders() throws {
        let source = "| **项目** | 结果 |\n| :--- | ---: |"
        let document = try #require(Rich.parse(source))
        #expect(document.blocks == [.table([.leading, .trailing], [[[.bold("项目")], [.text("结果")]]])])
    }

    @Test func codeKeepsWhitespaceAndHasNoLinks() throws {
        let code = "  \t**原样** [链接](https://example.org)  "
        let longLine = String(repeating: "x", count: 400)
        let body = code + "\r\n\r\n" + longLine + "\r\n"
        let source = "`" + code + "`\n```swift\r\n" + body + "```"
        #expect(Rich.parse(source)?.blocks == [.paragraph([.code(code)]), .fencedCode(language: "swift", text: body)])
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
        // Ash 2026-12-22 18:10 / 18:24 批准继续容错渲染（「1 对继续迭代」）。
        // 非法或不完整链接保留字面文本，同行有效格式可继续渲染，危险控制字符仍让整条返回 nil。
        let balanced = "https://example.org/docs(v1)"
        #expect(Rich.parse("[说明](\(balanced))")?.blocks ==
                [.paragraph([.link(label: "说明", url: URL(string: balanced)!, host: "example.org")])])
        #expect(Rich.parse("[说明](https://example.org/docs(v1)")?.blocks ==
                [.paragraph([.text("[说明](https://example.org/docs(v1)")])])
        #expect(Rich.parse("[说明](https://example.org/((((x))))/a)")?.blocks ==
                [.paragraph([.text("[说明](https://example.org/((((x))))/a)")])])
        for bad in ["https://example.org/%0A", "https://example.org/%E2%80%AE", "http://example.org", "file:///a", "javascript:alert(1)", "//example.org", "/tmp/a",
                    "https://", "https://@example.org", "https://name@example.org", "https:///x", "https://a..b",
                    "https://.test", "https://-a.test", "https://a_b.test", "https://a.test:99999", "https://a%2eb",
                    "https://127.1", "https://bad\\@example.org", "https://a.test\u{202E}"] {
            #expect(Rich.destination(bad) == nil)
            let source = "[链接](\(bad))"
            if bad.unicodeScalars.contains(where: { Rich.unsafeScalar($0) }) {
                #expect(Rich.parse(source) == nil)
            } else {
                let parsed = try #require(Rich.parse(source))
                #expect(parsed.blocks == [.paragraph([.text(source)])])
                #expect(!parsed.blocks.contains(where: self.containsLink))
            }
        }
        #expect(Rich.parse("**前文** [链接](http://example.org) **后文**")?.blocks ==
                [.paragraph([.bold("前文"), .text(" "), .text("[链接](http://example.org)"), .text(" "), .bold("后文")])])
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

    @Test func hostileOrIncompleteContentCannotCreateControls() throws {
        // Ash 2026-12-22 18:10 / 18:24 批准继续容错渲染（「1 对继续迭代」）。
        // 单处非法链接或不完整标记容错为字面文本。非法链接、原始 HTML 和外图仍不得生成链接或执行节点。
        let link = "[链接](https://example.org)"
        for value in ["!" + link, "<script>" + link + "</script>", "<img src='https://example.org/a'>",
                      "**没写完", "`没写完", "[未闭合](https://example.org", "```\n" + link,
                      String(repeating: ">", count: Rich.maxDepth + 1) + link,
                      String(repeating: "[", count: 64) + link,
                      String(repeating: "**a** ", count: Rich.maxNodes / 2 + 1)] {
            let document = try #require(Rich.parse(value))
            #expect(!document.blocks.contains(where: self.containsLink))
        }
        let overgrown = try #require(Rich.parse(String(repeating: "**a** ", count: Rich.maxNodes / 2 + 1) + "\n**后文**"))
        #expect(overgrown.blocks.count == 2)
        #expect(overgrown.blocks.last == .paragraph([.bold("后文")]))
        #expect(Rich.parse("![链接](https://example.org)")?.blocks ==
                [.paragraph([.text("![链接](https://example.org)")])])
        for value in ["\r" + link, "\u{1b}[31m" + link, "\u{202e}" + link, "\u{0}" + link,
                      String(repeating: "x", count: Rich.maxBytes + 1)] {
            #expect(Rich.parse(value) == nil)
        }
        #expect(DisplayText.literal("文\u{0}本\u{202e}\t\n") == "文本\t\n")
        #expect(DisplayText.literal("[已打码]") == "［已打码］")
    }

    @Test func multilineRawHTMLStaysLiteral() throws {
        for (opening, closing) in [("<script>", "</script>"), ("<STYLE type='text/css'>", "</style >"),
                                   ("<iframe", "</iframe>"), ("<svg>", "</svg>"), ("<object>", "</object>"),
                                   ("<embed>", "</embed>"), ("<!--", "-->"), ("<div>", "</div>")] {
            let html = "\(opening)\n[点我](https://example.com)\n\(closing)"
            let document = try #require(Rich.parse(html))
            #expect(document.blocks == [.paragraph([.text(html)])])
            #expect(!document.blocks.contains(where: self.containsLink))
            #expect(Rich.attributed(document.blocks.flatMap { spans(of: $0) }, dark: false).runs.compactMap(\.link).isEmpty)
            #expect(Rich.parse(html + "\n**后文**")?.blocks ==
                    [.paragraph([.text(html)]), .paragraph([.bold("后文")])])
        }
        let unclosed = "<script>\n[点我](https://example.com) **仍是纯文本**"
        #expect(Rich.parse(unclosed)?.blocks == [.paragraph([.text(unclosed)])])
        let unclosedAcrossBlankLine = unclosed + "\n\n**后文**"
        #expect(Rich.parse(unclosedAcrossBlankLine)?.blocks == [.paragraph([.text(unclosedAcrossBlankLine)])])
        #expect(Rich.parse("- 项目\n" + unclosed)?.blocks ==
                [.item("•", [.text("项目")]), .paragraph([.text(unclosed)])])
    }

    @Test func rawHTMLDoesNotStopAtBlankLines() throws {
        for (opening, closing) in [("<script>", "</script>"), ("<style>", "</style>"), ("<!--", "-->")] {
            let html = "\(opening)\nfoo\n\n[点我](https://example.com)\n\(closing)"
            let document = try #require(Rich.parse(html + "\n**后文**"))
            #expect(document.blocks == [.paragraph([.text(html)]), .paragraph([.bold("后文")])])
            #expect(!document.blocks.contains(where: self.containsLink))
        }
    }

    @Test func unterminatedDelimitersFinishWithinMillisecondsOnMainActor() throws {
        let tildes = String(repeating: "~", count: 16 * 1024)
        let firstLine = "before " + tildes + " **after**"
        let remainingBytes = 32 * 1024 - firstLine.utf8.count - 1
        let angles = String(repeating: "<x", count: remainingBytes / 2)
            + String(repeating: "<", count: remainingBytes % 2)
        let source = firstLine + "\n" + angles
        #expect(source.utf8.count == 32 * 1024)

        let start = ContinuousClock.now
        let parsed = Rich.parse(source)
        let elapsed = start.duration(to: .now)
        #expect(elapsed < .milliseconds(250), "32 KiB parse took \(elapsed)")
        #expect(parsed?.blocks == [.paragraph([.text("before "), .text(tildes), .text(" "), .bold("after")]),
                                   .paragraph([.text(angles)])])
    }

    @Test func scanBudgetFallsBackToLiteralBlock() {
        let openers = (1...40).map { String(repeating: "`", count: $0) }.joined(separator: " ")
        let repeatedLookahead = "**前文** " + openers + " " + String(repeating: "a", count: 8192)
        #expect(Rich.parse(repeatedLookahead)?.blocks == [.paragraph([.text(repeatedLookahead)])])
    }

    private func spans(of block: Rich.Block) -> [Rich.Span] {
        switch block {
        case .paragraph(let value), .heading(_, let value), .item(_, let value),
             .indentedItem(_, _, let value), .quote(_, let value):
            return value
        case .table(_, let rows):
            return rows.flatMap { $0.flatMap { $0 } }
        case .fencedCode, .divider:
            return []
        }
    }

    private func containsLink(_ block: Rich.Block) -> Bool {
        spans(of: block).contains { span in
            if case .link = span { return true }
            return false
        }
    }

    private func text(_ spans: [Rich.Span]) -> String {
        spans.map { span in
            switch span {
            case .text(let value), .bold(let value), .italic(let value), .boldItalic(let value),
                 .strike(let value), .boldStrike(let value), .code(let value), .boldCode(let value):
                return value
            case .link(let label, _, _):
                return label
            }
        }.joined()
    }

    @Test func realReplyWithBoldContainingInlineCodeStaysRich() throws {
        let source = "2. **升级分支 `dispatch-arch-upgrade` 合 main**: 全量失败集与 main 的 7 条历史失败逐条相同。"
        let document = try #require(Rich.parse(source))
        #expect(document.blocks == [
            .item("2.", [
                .bold("升级分支 "), .boldCode("dispatch-arch-upgrade"), .bold(" 合 main"),
                .text(": 全量失败集与 main 的 7 条历史失败逐条相同。")
            ])
        ])
        let rendered = document.blocks.flatMap { spans(of: $0) }
        #expect(text(rendered) == "升级分支 dispatch-arch-upgrade 合 main: 全量失败集与 main 的 7 条历史失败逐条相同。")
        #expect(!text(rendered).contains("**") && !text(rendered).contains("`"))
    }

    @Test(arguments: [
        (
            "查到状态了：**今天这单其实已经在跑了\n**，接口报「连不上本机服务」，**没有产生重复单**（`active_runs` 里这单只有一个 run）。",
            Rich.Block.paragraph([.text("查到状态了："), .bold("今天这单其实已经在跑了"),
                                  .text("，接口报「连不上本机服务」，"), .bold("没有产生重复单"),
                                  .text("（"), .code("active_runs"), .text(" 里这单只有一个 run）。")])
        ),
        (
            "- **任务**: `152b794bfca5492bb110c6c2ca76d0f4`, `task_state: running`",
            Rich.Block.item("•", [.bold("任务"), .text(": "), .code("152b794bfca5492bb110c6c2ca76d0f4"),
                                  .text(", "), .code("task_state: running")])
        ),
        (
            "- **执行者**: Dante (run `18f40f869970d7305a45ab0b44734d32`), 状态 **`running`**",
            Rich.Block.item("•", [.bold("执行者"), .text(": Dante (run "), .code("18f40f869970d7305a45ab0b44734d32"),
                                  .text("), 状态 "), .boldCode("running")])
        ),
        (
            "昨天那个核查 run（`18f3cd07...`）实际是 **`succeeded`**（成功跑完了），只是任务状态还挂在 `running`。",
            Rich.Block.paragraph([.text("昨天那个核查 run（"), .code("18f3cd07..."), .text("）实际是 "),
                                  .boldCode("succeeded"), .text("（成功跑完了），只是任务状态还挂在 "),
                                  .code("running"), .text("。")])
        ),
        (
            "（**中文加粗**）与「**`加粗代码`**」和 **任务**：说明",
            Rich.Block.paragraph([.text("（"), .bold("中文加粗"), .text("）与「"), .boldCode("加粗代码"),
                                  .text("」和 "), .bold("任务"), .text("：说明")])
        )
    ])
    func screenshotRepliesRenderEveryMarker(source: String, expected: ChatRichText.Block) throws {
        let document = try #require(Rich.parse(source))
        #expect(document.blocks == [expected])
        let visible = Rich.plainText(document.blocks.flatMap { spans(of: $0) })
        #expect(!visible.contains("**") && !visible.contains("`"))
        #expect(document.lastPreviewLine == visible)
    }

    @Test func wrappedEmphasisAndEscapesUseCommonMark() {
        #expect(Rich.parse("前**`行内代码`**后")?.blocks ==
                [.paragraph([.text("前"), .boldCode("行内代码"), .text("后")])])
        #expect(Rich.parse("run**`done`**（已完成）")?.blocks ==
                [.paragraph([.text("run"), .boldCode("done"), .text("（已完成）")])])
        #expect(Rich.parse("**第一行\n第二行**，后文")?.blocks ==
                [.paragraph([.bold("第一行 第二行"), .text("，后文")])])
        #expect(Rich.parse(#"\*\*字面\*\* 与 **~~删除~~**"#)?.blocks ==
                [.paragraph([.text("**字面** 与 "), .boldStrike("删除")])])
        #expect(Rich.parse("`前**` 后")?.blocks == [.paragraph([.code("前**"), .text(" 后")])])
    }

    @Test func nodeLimitCountsBlocksAndSpans() {
        let atLimit = Array(repeating: "- 项目", count: Rich.maxNodes / 2).joined(separator: "\n")
        #expect(Rich.parse(atLimit)?.blocks.count == Rich.maxNodes / 2)
        let overLimit = atLimit + "\n- 项目"
        #expect(Rich.parse(overLimit)?.blocks == [.paragraph([.text(overLimit)])])
    }

    @Test func foundationNormalizationCannotAuthorizeLinksOrControls() throws {
        for source in ["[x](https://a\\.test)", "[x](https://a&#46;test)", "[x](https://é.test)",
                       "[x](https://example.org/a b)", "https://bad_host.test",
                       "<script>alert(1)</script>", "![img](https://evil.test/x.png)",
                       "[x](javascript:alert(1))", "[x](file:///etc/passwd)",
                       "&#x202e;", "&#13;", "&#x01;", "&#xF0000; [x](https://example.org)"] {
            let document = try #require(Rich.parse(source))
            #expect(document.blocks == [.paragraph([.text(source)])])
            let rendered = Rich.attributed(document.blocks.flatMap { spans(of: $0) }, dark: false)
            #expect(rendered.runs.compactMap(\.link).isEmpty)
            #expect(rendered.runs.compactMap(\.imageURL).isEmpty)
            #expect(rendered.runs.allSatisfy { $0.inlinePresentationIntent?.contains(.inlineHTML) != true })
        }
    }

    @Test func wrappedStrongKeepsTheOriginalURLBoundary() throws {
        let target = try #require(URL(string: "https://example.org/a"))
        let document = try #require(Rich.parse("**见 \(target.absoluteString)\n**，后文"))
        #expect(document.blocks == [
            .paragraph([.bold("见 "), .link(label: target.absoluteString, url: target, host: "example.org"), .text("，后文")])
        ])
        #expect(Rich.attributed(document.blocks.flatMap { spans(of: $0) }, dark: false).runs.compactMap(\.link) == [target])
        #expect(document.lastPreviewLine == "见 https://example.org/a，后文")
    }

    @Test func wrappedInlineCodeKeepsItsSoftBreakAsASpace() {
        let source = "普通前行\n前 `abc\n**，xyz` 后\n普通后行"
        let expected: [Rich.Block] = [
            .paragraph([.text("普通前行")]),
            .paragraph([.text("前 "), .code("abc **，xyz"), .text(" 后")]),
            .paragraph([.text("普通后行")]),
        ]
        #expect(Rich.parse(source)?.blocks == expected)
        #expect(Rich.parse(source.replacingOccurrences(of: "\n", with: "\r\n"))?.blocks == expected)
    }

    @Test func tolerantInlineSyntaxAndChinesePunctuation() throws {
        #expect(Rich.parse("<placeholder>")?.blocks == [.paragraph([.text("<placeholder>")])])
        let comparison = try #require(Rich.parse("a < b"))
        #expect(text(comparison.blocks.flatMap { spans(of: $0) }) == "a < b")
        let unclosed = try #require(Rich.parse("未闭合 [foo"))
        #expect(text(unclosed.blocks.flatMap { spans(of: $0) }) == "未闭合 [foo")
        let followedByBold = try #require(Rich.parse("未闭合 [foo **加粗**"))
        let inlines = followedByBold.blocks.flatMap { spans(of: $0) }
        #expect(text(inlines) == "未闭合 [foo 加粗")
        #expect(inlines.last == .bold("加粗"))
        #expect(Rich.parse("**加粗**：")?.blocks == [.paragraph([.bold("加粗"), .text("：")])])
        #expect(Rich.parse("`代码`：")?.blocks == [.paragraph([.code("代码"), .text("：")])])
        #expect(Rich.parse("**（括号）**、`*x*<y>`。")?.blocks ==
                [.paragraph([.bold("（括号）"), .text("、"), .code("*x*<y>"), .text("。")])])
        #expect(Rich.parse("~~删除~~")?.blocks == [.paragraph([.strike("删除")])])
    }

    @Test func unmatchedBracketPreservesFollowingBoldAndLink() throws {
        let url = try #require(URL(string: "https://example.com"))
        let source = "[未闭合 **加粗** [点我](\(url.absoluteString))"
        #expect(Rich.parse(source)?.blocks == [
            .paragraph([.text("["), .text("未闭合 "), .bold("加粗"), .text(" "),
                        .link(label: "点我", url: url, host: "example.com")])
        ])
    }

    @Test func fencedCodeTableAndNestedEmphasisRenderRich() throws {
        let fenced = try #require(Rich.parse("~~~python\nprint('<x>')\n~~~"))
        #expect(fenced.blocks == [.fencedCode(language: "python", text: "print('<x>')\n")])
        let tableSource = "| 项 | 值 |\n|:---:|:---:|\n| **粗** 与 `code` | [文档](https://example.org/docs) |"
        let target = try #require(URL(string: "https://example.org/docs"))
        let rows: [[[Rich.Span]]] = [
            [[.text("项")], [.text("值")]],
            [[.bold("粗"), .text(" 与 "), .code("code")],
             [.link(label: "文档", url: target, host: "example.org")]]
        ]
        #expect(Rich.parse(tableSource)?.blocks == [.table([.center, .center], rows)])
        #expect(Rich.parse("**粗体 *斜体* 粗体**")?.blocks ==
                [.paragraph([.bold("粗体 "), .boldItalic("斜体"), .bold(" 粗体")])])
        #expect(Rich.parse("*斜体 **粗体** 斜体*")?.blocks ==
                [.paragraph([.italic("斜体 "), .boldItalic("粗体"), .italic(" 斜体")])])
        #expect(Rich.parse("***粗斜***")?.blocks == [.paragraph([.boldItalic("粗斜")])])
        let indented = try #require(Rich.parse("- 顶层\n  - 子项\n    续行"))
        #expect(indented.blocks == [
            .item("•", [.text("顶层")]),
            .indentedItem(1, "•", [.text("子项"), .text("\n"), .text("续行")])
        ])
    }

    @Test func securityRedlinesStayClosed() throws {
        for source in ["[x](javascript:alert(1))", "[x](file:///etc/passwd)", "[x](http://example.org/a)",
                       "[x](https://user@example.org/a)", "http://example.org/a", "file:///tmp/a",
                       "![img](https://example.org/a.png)", "<script>alert(1)</script>",
                       "<img src='https://example.org/a'>"] {
            let document = try #require(Rich.parse(source))
            #expect(!document.blocks.contains(where: self.containsLink))
        }
        #expect(Rich.parse("![](https://example.org/a.png)")?.blocks ==
                [.paragraph([.text("![](https://example.org/a.png)")])])
        let longImage = "![\(String(repeating: "a", count: 512))](https://example.org/a.png)"
        #expect(Rich.parse(longImage)?.blocks == [.paragraph([.text(longImage)])])
        let incompleteImage = "![图片 https://example.org/a.png"
        #expect(Rich.parse(incompleteImage)?.blocks == [.paragraph([.text(incompleteImage)])])
        #expect(Rich.parse("<script>alert(1)</script>")?.blocks ==
                [.paragraph([.text("<script>alert(1)</script>")])])
        #expect(Rich.parse("安全\u{202E}文本") == nil)
        #expect(Rich.parse("安全\u{2066}文本") == nil)
        #expect(Rich.destination("https://example.org/\u{202E}") == nil)
        let valid = try #require(Rich.parse("看 [文档](https://example.org/a) 和 ~~旧~~"))
        #expect(valid.blocks.contains(where: self.containsLink))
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

    @Test func supervisorReplyTriggeredByWorkerHandoffConfirmsMarkdownWithoutWeakeningExternalBoundary() throws {
        let workerRef = AnpaiAPI.Ref(path: "fixture", sha256: String(repeating: "c", count: 64))
        let replyRef = AnpaiAPI.Ref(path: "fixture", sha256: String(repeating: "d", count: 64))
        let workerHandoff = AnpaiAPI.SessionMessage(
            seq: 55, session_id: "s", created_at: "today",
            message: .init(mid: "m55", thread: "s", to: "bot", kind: "handoff",
                           body_ref: workerRef, from: "orion", trust: "owner", hop: 0),
            turn_id: "t"
        )
        let supervisorReply = AnpaiAPI.SessionMessage(
            seq: 56, session_id: "s", created_at: "today",
            message: .init(mid: "m56", thread: "s", to: "orion", kind: "handoff",
                           body_ref: replyRef, from: "bot", trust: "owner", hop: 0),
            turn_id: "t"
        )
        let handoffTurn = ConversationModel.Turn(id: "t", sessionID: "s", state: "succeeded", inputMID: nil, kind: .conversation)
        let verified = confirmed([workerHandoff, supervisorReply], turns: [handoffTurn])
        #expect(verified == ["m56"])

        var row = ConversationModel.History(id: "m56", text: "### 汇总\n**已完成**：修复 `Markdown` 渲染。",
                                            outgoing: false, turnID: "t", source: supervisorReply)
        row.applyReceipt(verified)
        #expect(row.confirmedReply)
        let rich = try #require(row.richText)
        #expect(rich.blocks == [
            .heading(3, [.text("汇总")]),
            .paragraph([.bold("已完成"), .text("：修复 "), .code("Markdown"), .text(" 渲染。")]),
        ])
        #expect(rich.lastPreviewLine == "已完成：修复 Markdown 渲染。")

        // External / untrusted / mismatched handoffs remain unconfirmed.
        var externalInput = workerHandoff
        externalInput.message.trust = "external"
        #expect(confirmed([externalInput, supervisorReply], turns: [handoffTurn]).isEmpty)

        var wrongTarget = supervisorReply
        wrongTarget.message.to = "someone-else"
        #expect(confirmed([workerHandoff, wrongTarget], turns: [handoffTurn]).isEmpty)

        var externalSession = session
        externalSession.origin = "event"
        #expect(confirmed([workerHandoff, supervisorReply], in: [externalSession], turns: [handoffTurn]).isEmpty)

        var hoppedInput = workerHandoff
        hoppedInput.message.hop = 1
        #expect(confirmed([hoppedInput, supervisorReply], turns: [handoffTurn]).isEmpty)
    }
}

extension ChatRichTextTests {
    @Test func systemNoticeSummaryParsesDecisionAnswersAndHidesMachineIDs() {
        let receipt = """
            待收答复
            Decision-ID: dec-abc123456
            request_id: req-999999
            问题：是否合并分支 #49B 到主干？
            附：已完成对比度验证。
            签答：同意合并
            """
        let parsed = SystemNoticeSummary.parse(receipt)
        #expect(parsed.kind == .decisionAnswer(expired: false))
        #expect(parsed.hasDetails)
        #expect(parsed.headline == "已签答「是否合并分支 #49B 到主干？」：同意合并")
        #expect(!parsed.headline.contains("Decision-ID"))
        #expect(!parsed.headline.contains("dec-abc123456"))
        #expect(!parsed.headline.contains("request_id"))
        #expect(parsed.rawDetail.contains("Decision-ID: dec-abc123456"))

        let expired = SystemNoticeSummary.parse("待收答复（已过期）\nDecision-ID: d-old\n问题：旧问题\n签答：跳过")
        #expect(expired.kind == .decisionAnswer(expired: true))
        #expect(expired.headline == "已过期答复「旧问题」：跳过")
        #expect(!expired.headline.contains("d-old"))

        let background = SystemNoticeSummary.parse("待收后台结果\nRun-ID: r-1\n结局：succeeded\nDecision-ID: d-2\n问题：巡检任务\n决定状态：answered")
        #expect(background.kind == .backgroundResult)
        #expect(background.hasDetails)
        #expect(background.headline.contains("succeeded"))
        #expect(!background.headline.contains("Run-ID"))
        #expect(!background.headline.contains("Decision-ID"))
    }

    @Test func systemNoticeSummaryHandlesGenericAndMalformedInputsSafely() {
        let single = SystemNoticeSummary.parse("会话已自动恢复")
        #expect(single.kind == .generic)
        #expect(single.headline == "会话已自动恢复")
        #expect(!single.hasDetails)

        let multi = SystemNoticeSummary.parse("request_id: abc\n任务已重新排队\n第二行详情")
        #expect(multi.kind == .generic)
        #expect(multi.headline == "任务已重新排队")
        #expect(multi.hasDetails)
        #expect(!multi.headline.contains("request_id"))

        let empty = SystemNoticeSummary.parse("   \n\t  ")
        #expect(empty.kind == .generic)
        #expect(empty.headline == "系统通知")
        #expect(!empty.hasDetails)
        #expect(empty.rawDetail.isEmpty)

        let malformed = SystemNoticeSummary.parse("待收答复\nDecision-ID: only-id")
        #expect(malformed.kind == .decisionAnswer(expired: false))
        #expect(malformed.headline == "已签答")
        #expect(malformed.hasDetails)
    }

    @Test func richReplyBlockTopSpacingPreservesTypographicHierarchy() throws {
        let p1 = ChatRichText.Block.paragraph([.text("段一")])
        let p2 = ChatRichText.Block.paragraph([.text("段二")])
        let h = ChatRichText.Block.heading(2, [.text("标题")])
        let li1 = ChatRichText.Block.item("•", [.text("项一")])
        let li2 = ChatRichText.Block.item("•", [.text("项二")])
        let q1 = ChatRichText.Block.quote(1, [.text("引一")])
        let q2 = ChatRichText.Block.quote(1, [.text("引二")])
        let code = ChatRichText.Block.fencedCode(language: "swift", text: "let x = 1\n")
        let table = ChatRichText.Block.table([.leading], [[[.text("头")]], [[.text("值")]]])
        let divider = ChatRichText.Block.divider

        // First block has zero top spacing.
        for block in [p1, h, li1, q1, code, table, divider] {
            #expect(ChatRichText.blockTopSpacing(previous: nil, current: block) == 0)
        }
        // Paragraph gap > list item gap.
        let paragraphGap = ChatRichText.blockTopSpacing(previous: p1, current: p2)
        let listItemGap = ChatRichText.blockTopSpacing(previous: li1, current: li2)
        #expect(paragraphGap == 12)
        #expect(listItemGap == 5)
        #expect(paragraphGap > listItemGap)
        // Heading top margin > heading bottom proximity margin.
        let headingTop = ChatRichText.blockTopSpacing(previous: p1, current: h)
        let headingBottomParagraph = ChatRichText.blockTopSpacing(previous: h, current: p1)
        let headingBottomList = ChatRichText.blockTopSpacing(previous: h, current: li1)
        #expect(headingTop >= 14)
        #expect(headingTop > headingBottomParagraph)
        #expect(headingTop > headingBottomList)
        #expect(headingBottomParagraph == 6)
        // Entering/leaving lists & containers.
        #expect(ChatRichText.blockTopSpacing(previous: p1, current: li1) == 10)
        #expect(ChatRichText.blockTopSpacing(previous: li1, current: p1) == 10)
        #expect(ChatRichText.blockTopSpacing(previous: p1, current: q1) == 12)
        #expect(ChatRichText.blockTopSpacing(previous: q1, current: q2) == 4)
        #expect(ChatRichText.blockTopSpacing(previous: p1, current: code) == 12)
        #expect(ChatRichText.blockTopSpacing(previous: p1, current: table) == 12)
        #expect(ChatRichText.blockTopSpacing(previous: p1, current: divider) == 12)
        // Blank spacer recognition.
        #expect(ChatRichText.isBlankSpacer(.paragraph([.text("")])))
        #expect(ChatRichText.isBlankSpacer(.paragraph([.text("  \t")])))
        #expect(!ChatRichText.isBlankSpacer(p1))
    }

    @Test func replyBubbleAdaptiveWidthHugsShortTextAndExpandsStructuredReplies() throws {
        let shortDoc = try #require(ChatRichText.parse("好的，已收到。"))
        #expect(!shortDoc.prefersFullReadingWidth)

        for structured in ["- 列表项", "> 引用", "## 标题", "```swift\nlet a = 1\n```", "| A | B |\n|---|---|\n| 1 | 2 |", "---"] {
            let doc = try #require(ChatRichText.parse(structured))
            #expect(doc.prefersFullReadingWidth, "expected full width for: \(structured)")
        }

        let maxW: CGFloat = 768
        let padX: CGFloat = Metrics.chatReplyPaddingX
        let shortW = ReplyBubbleLayout.width(maxWidth: maxW, natural: 48, padX: padX, expands: false)
        #expect(shortW == 48 + padX * 2)
        #expect(shortW < maxW)

        let longW = ReplyBubbleLayout.width(maxWidth: maxW, natural: 2000, padX: padX, expands: false)
        #expect(longW == maxW)

        let expandedW = ReplyBubbleLayout.width(maxWidth: maxW, natural: 48, padX: padX, expands: true)
        #expect(expandedW == maxW)
    }

    @Test func inlineCodeUsesSubtleFillAndSmallerMonoFont() {
        for dark in [false, true] {
            let run = ChatRichText.attributed([.code("file.swift")], dark: dark)
            #expect(run.font == .system(size: Metrics.chatBody - 1, design: .monospaced))
            #expect(run.backgroundColor == ChatPalette.inlineCodeFill(dark: dark))
        }
    }
}
