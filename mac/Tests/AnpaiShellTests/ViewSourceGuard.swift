import Foundation
import Testing

/// Source-level guard for a view that shows plugin-chosen content. A test can count what such a view
/// does while its body is evaluated and for a short while after; it cannot see work the body defers
/// for longer than that. So the view's source is checked as well: nothing in it may schedule, defer,
/// load or keep state, and every name it uses is listed in the test that applies this guard.
enum ViewSourceGuard {
    struct Rule {
        let pattern: String
        /// A snippet that breaks the rule. The guard's self-test checks that each rule catches its own.
        let sample: String
        let why: String
    }

    static let rules: [Rule] = [
        Rule(pattern: #"\bTask\b"#, sample: "let _ = Task {}", why: "starts a task"),
        Rule(pattern: #"\.task\b"#, sample: ".task {}", why: "runs work when the view appears"),
        Rule(pattern: #"\bTimer\b"#, sample: "Timer.publish(every: 1, on: .main, in: .common)", why: "schedules a timer"),
        Rule(pattern: #"\bDispatchQueue\b"#, sample: "DispatchQueue.main.async {}", why: "queues work"),
        Rule(pattern: #"\bDispatchWorkItem\b"#, sample: "DispatchWorkItem {}", why: "queues work"),
        Rule(pattern: #"\bOperationQueue\b"#, sample: "OperationQueue.main.addOperation {}", why: "queues work"),
        Rule(pattern: #"\basyncAfter\b"#, sample: "queue.asyncAfter(deadline: .now(), execute: work)", why: "defers work"),
        Rule(pattern: #"\bRunLoop\b"#, sample: "RunLoop.main.run(until: date)", why: "spins a run loop"),
        Rule(pattern: #"\bThread\b"#, sample: "Thread.detachNewThread {}", why: "starts a thread"),
        Rule(pattern: #"\bsleep\s*\("#, sample: "try await Task.sleep(for: .milliseconds(10))", why: "waits on the clock"),
        Rule(pattern: #"\bwithAnimation\b"#, sample: "withAnimation {}", why: "animates a change"),
        Rule(pattern: #"\.animation\s*\("#, sample: ".animation(.default, value: 1)", why: "animates a change"),
        Rule(pattern: #"\.onAppear\b"#, sample: ".onAppear {}", why: "runs work when the view appears"),
        Rule(pattern: #"\.onDisappear\b"#, sample: ".onDisappear {}", why: "runs work when the view disappears"),
        Rule(pattern: #"\.onReceive\b"#, sample: ".onReceive(publisher) { _ in }", why: "subscribes to a publisher"),
        Rule(pattern: #"\.onChange\b"#, sample: ".onChange(of: 1) { _, _ in }", why: "runs work on a change"),
        Rule(pattern: #"\.onHover\b"#, sample: ".onHover { _ in }", why: "runs work on the pointer"),
        Rule(pattern: #"\.refreshable\b"#, sample: ".refreshable {}", why: "runs work on a gesture"),
        Rule(pattern: #"\bAsyncImage\b"#, sample: "AsyncImage(url: remote)", why: "loads a remote resource"),
        Rule(pattern: #"\bImage\s*\("#, sample: "Image(uiImage: picture)", why: "shows an image"),
        Rule(pattern: #"\bWebView\b"#, sample: "WebView(url: remote)", why: "shows web content"),
        Rule(pattern: #"\bWKWebView\b"#, sample: "WKWebView()", why: "shows web content"),
        Rule(pattern: #"\bNSViewRepresentable\b"#, sample: "NSViewRepresentable", why: "embeds an AppKit view"),
        Rule(pattern: #"\bNSAttributedString\b"#, sample: "NSAttributedString()", why: "renders markup that can load"),
        Rule(pattern: #"\bAttributedString\b"#, sample: "AttributedString()", why: "renders markup that can load"),
        Rule(pattern: #"\bData\s*\(\s*contentsOf"#, sample: "Data(contentsOf: file)", why: "reads a file"),
        Rule(pattern: #"\bURLRequest\b"#, sample: "URLRequest(url: remote)", why: "builds a request"),
        Rule(pattern: #"\bURL\s*\("#, sample: "URL(string: address)", why: "builds a URL"),
        Rule(pattern: #"\bBundle\b"#, sample: "Bundle.main", why: "looks in the bundle"),
        Rule(pattern: #"\bFileManager\b"#, sample: "FileManager.default", why: "touches the file system"),
        Rule(pattern: #"\bNotificationCenter\b"#, sample: "NotificationCenter.default", why: "listens for events"),
        Rule(pattern: #"\bopenWindow\b"#, sample: "openWindow(id: other)", why: "opens a window"),
        Rule(pattern: #"@(State|StateObject|ObservedObject|EnvironmentObject|Bindable|FocusState|GestureState|Namespace|SceneStorage|AppStorage|Observable)\b"#,
             sample: "@State private var count = 0", why: "keeps state"),
    ]

    /// The source with comments and string literals removed. Code inside string interpolation stays,
    /// because it runs. Each removed part leaves one space, so that no two names are glued together.
    static func code(_ source: String) -> String {
        enum Frame { case code(parens: Int), string(multiline: Bool) }
        let scalars = Array(source.unicodeScalars)
        var frames: [Frame] = [.code(parens: 0)]
        var out = String.UnicodeScalarView()
        var blockDepth = 0
        var lineComment = false
        var removed = false
        func emit(_ scalar: Unicode.Scalar) {
            if case .code = frames[frames.count - 1] {
                if removed && out.last != " " { out.append(" ") }
                removed = false
                out.append(scalar)
            }
        }
        var index = 0
        func ahead(_ offset: Int) -> Unicode.Scalar? {
            let position = index + offset
            return position < scalars.count ? scalars[position] : nil
        }
        while index < scalars.count {
            let scalar = scalars[index]
            if lineComment {
                if scalar == "\n" { lineComment = false; removed = true; emit(scalar) } else { removed = true }
                index += 1
                continue
            }
            if blockDepth > 0 {
                if scalar == "/" && ahead(1) == "*" { blockDepth += 1; index += 2 } else
                if scalar == "*" && ahead(1) == "/" { blockDepth -= 1; index += 2 } else { index += 1 }
                removed = true
                continue
            }
            switch frames[frames.count - 1] {
            case .code(let parens):
                if scalar == "/" && ahead(1) == "/" { lineComment = true; index += 2; continue }
                if scalar == "/" && ahead(1) == "*" { blockDepth = 1; index += 2; continue }
                if scalar == "\"" && ahead(1) == "\"" && ahead(2) == "\"" {
                    frames.append(.string(multiline: true)); index += 3; continue
                }
                if scalar == "\"" { frames.append(.string(multiline: false)); index += 1; continue }
                if scalar == "(" { frames[frames.count - 1] = .code(parens: parens + 1) }
                if scalar == ")" {
                    // The parenthesis that closes an interpolation returns to the string around it.
                    if parens == 0, frames.count > 1 { frames.removeLast(); removed = true; index += 1; continue }
                    frames[frames.count - 1] = .code(parens: parens - 1)
                }
                emit(scalar)
            case .string(let multiline):
                if scalar == "\\" && ahead(1) == "(" { frames.append(.code(parens: 0)); index += 2; continue }
                if scalar == "\\" { index += 2; continue }
                if scalar == "\"" && (!multiline || (ahead(1) == "\"" && ahead(2) == "\"")) {
                    frames.removeLast(); removed = true; index += multiline ? 3 : 1; continue
                }
                // A one-line string ends at its line's end, so a stray quote cannot hide the rest of the file.
                if scalar == "\n" && !multiline { frames.removeLast(); removed = true; emit(scalar); index += 1; continue }
            }
            index += 1
        }
        return String(out)
    }

    /// The rules the source breaks, one `"matched text — why"` line per distinct match.
    static func violations(in source: String) throws -> [String] {
        let code = code(source)
        var found: [String] = []
        for rule in rules {
            let expression = try NSRegularExpression(pattern: rule.pattern)
            let range = NSRange(code.startIndex..., in: code)
            for match in expression.matches(in: code, range: range) {
                guard let span = Range(match.range, in: code) else { continue }
                let line = "\(code[span]) — \(rule.why)"
                if !found.contains(line) { found.append(line) }
            }
        }
        return found
    }

    /// Every name the code uses, each once, in order.
    static func identifiers(in source: String) throws -> [String] {
        let code = code(source)
        let expression = try NSRegularExpression(pattern: #"[A-Za-z_][A-Za-z_0-9]*"#)
        let range = NSRange(code.startIndex..., in: code)
        return expression.matches(in: code, range: range).compactMap { Range($0.range, in: code) }.map { String(code[$0]) }
            .reduce(into: [String]()) { names, name in if !names.contains(name) { names.append(name) } }
            .sorted()
    }
}
