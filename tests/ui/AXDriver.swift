// Reads AX metadata and performs actions only in the runner's temporary App.
import AppKit
import ApplicationServices
import Darwin
import Foundation

// NOTE_EXIT is latched by the kernel even while the driver waits for its next request.
final class ProcessExit {
    private let queue: Int32
    private var exited = false

    init?(_ pid: pid_t) {
        let fd = kqueue()
        guard fd >= 0 else { return nil }
        var watch = kevent(ident: UInt(pid), filter: Int16(EVFILT_PROC), flags: UInt16(EV_ADD | EV_ONESHOT),
                           fflags: UInt32(NOTE_EXIT), data: 0, udata: nil)
        guard kevent(fd, &watch, 1, nil, 0, nil) == 0 else {
            close(fd)
            return nil
        }
        queue = fd
    }

    deinit { close(queue) }

    func hasExited() -> Bool {
        if exited { return true }
        var event = kevent()
        var immediate = timespec()
        // A failed read (for example EINTR) is not an exit. Every use also checks kernel identity.
        exited = kevent(queue, nil, 0, &event, 1, &immediate) == 1
            && event.flags & UInt16(EV_ERROR) == 0 && event.fflags & UInt32(NOTE_EXIT) != 0
        return exited
    }
}

struct BindFailure: Error {
    let stage: String
    var facts: [String: Bool] = [:]
}

protocol BindingApplication {
    var processIdentifier: pid_t { get }
    var isTerminated: Bool { get }
    var bundleIdentifier: String? { get }
    var bundleURL: URL? { get }
    var executableURL: URL? { get }
}

extension NSRunningApplication: BindingApplication {}

struct Target {
    let pid: pid_t
    let parent: pid_t
    let bundle: URL
    let started: timeval

    private static func resolves(_ path: String, to expected: String) -> Bool {
        guard let resolved = realpath(path, nil) else { return false }
        defer { free(resolved) }
        return String(cString: resolved) == expected
    }

    private static func checkAppPath(_ url: URL?, _ expected: String, _ stage: String) throws(BindFailure) {
        guard let path = url?.path,
              path == expected || path == String(expected.dropFirst("/private".count)) else {
            throw BindFailure(stage: stage, facts: ["url_present": url != nil, "path_matches": false])
        }
        guard resolves(path, to: expected) else {
            throw BindFailure(stage: stage, facts: ["url_present": true, "path_matches": true, "realpath_matches": false])
        }
    }

    static func bundlePath(_ path: String) throws(BindFailure) -> URL {
        let parts = path.split(separator: "/", omittingEmptySubsequences: false)
        guard parts.count == 5, parts[0].isEmpty, parts[1] == "private", parts[2] == "tmp",
              parts[4] == "Anpai.app",
              parts[3].range(of: #"\Aanpai-ui-[a-z0-9_]{8}\z"#, options: .regularExpression) != nil else {
            throw BindFailure(stage: "BUNDLE_PATH_FORMAT_INVALID")
        }
        let directory = "/private/tmp/" + parts[3]
        var info = stat()
        guard lstat(directory, &info) == 0, info.st_uid == getuid(),
              info.st_mode & (S_IFMT | 0o777) == (S_IFDIR | 0o700),
              lstat(path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
              resolves(path, to: path) else { throw BindFailure(stage: "BUNDLE_PATH_VALIDATION_FAILED") }
        return URL(fileURLWithPath: path, isDirectory: true)
    }

    static func find(_ path: String) throws(BindFailure) -> Target {
        let bundle = try bundlePath(path)
        let parent = getppid()
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "app.anpai.mac")
        return try select(apps, parent: parent, bundle: bundle,
                          lookupApp: NSRunningApplication.init(processIdentifier:), lookupProcess: processInfo)
    }

    static func select<App: BindingApplication>(
        _ apps: [App], parent: pid_t, bundle: URL,
        lookupApp: (pid_t) -> App?, lookupProcess: (pid_t) -> kinfo_proc?
    ) throws(BindFailure) -> Target {
        var firstFailure: BindFailure?
        let matches = apps.compactMap { app -> Target? in
            do throws(BindFailure) {
                let pid = app.processIdentifier
                let (started, _) = try processIdentity(lookupProcess(pid))
                let target = Target(pid: pid, parent: parent, bundle: bundle, started: started)
                _ = try target.validate(lookupApp: lookupApp, lookupProcess: lookupProcess)
                return target
            } catch {
                if firstFailure == nil { firstFailure = error }
                return nil
            }
        }
        if matches.count == 1 { return matches[0] }
        var failure = matches.isEmpty ? firstFailure ?? BindFailure(stage: "NOT_ENUMERATED")
                                      : BindFailure(stage: "MULTIPLE_MATCHES")
        failure.facts["multiple_enumerated"] = apps.count > 1
        throw failure
    }

    func validate<App: BindingApplication>(
        lookupApp: (pid_t) -> App?, lookupProcess: (pid_t) -> kinfo_proc?
    ) throws(BindFailure) -> App {
        guard parent > 1, getppid() == parent else { throw BindFailure(stage: "DRIVER_PARENT_INVALID") }
        let candidate = Result<App, BindFailure> { () throws(BindFailure) in
            guard let app = lookupApp(pid), app.processIdentifier == pid, !app.isTerminated else {
                throw BindFailure(stage: "APP_NOT_RUNNING")
            }
            guard app.bundleIdentifier == "app.anpai.mac" else { throw BindFailure(stage: "BUNDLE_ID_MISMATCH") }
            try Self.checkAppPath(app.bundleURL, bundle.path, "BUNDLE_URL_MISMATCH")
            try Self.checkAppPath(app.executableURL, bundle.path + "/Contents/MacOS/Anpai", "EXECUTABLE_URL_MISMATCH")
            return app
        }
        let (current, currentParent) = try Self.processIdentity(lookupProcess(pid))
        guard current.tv_sec == started.tv_sec, current.tv_usec == started.tv_usec else {
            throw BindFailure(stage: "PROCESS_START_TIME_MISMATCH")
        }
        guard currentParent == parent else { throw BindFailure(stage: "PARENT_PID_MISMATCH") }
        return try candidate.get()
    }

    private static func processIdentity(_ info: kinfo_proc?) throws(BindFailure) -> (timeval, pid_t) {
        guard let info else { throw BindFailure(stage: "PROCESS_START_TIME_UNAVAILABLE") }
        // Swift imports the field behind Darwin's p_starttime macro.
        let started = info.kp_proc.p_un.__p_starttime
        guard started.tv_sec > 0, (0..<1_000_000).contains(started.tv_usec) else {
            throw BindFailure(stage: "PROCESS_START_TIME_UNAVAILABLE")
        }
        return (started, info.kp_eproc.e_ppid)
    }

    static func processInfo(_ pid: pid_t) -> kinfo_proc? {
        var query = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        guard sysctl(&query, u_int(query.count), &info, &size, nil, 0) == 0,
              size == MemoryLayout<kinfo_proc>.stride, info.kp_proc.p_pid == pid else { return nil }
        return info
    }
}

struct Scope {
    let pid: pid_t

    func owns(_ element: AXUIElement) -> Bool {
        var actual: pid_t = 0
        return AXUIElementGetPid(element, &actual) == .success && actual == pid
    }

    func attribute(_ node: AXUIElement, _ name: String) -> CFTypeRef? {
        guard owns(node) else { return nil }
        var value: CFTypeRef?
        return AXUIElementCopyAttributeValue(node, name as CFString, &value) == .success ? value : nil
    }

    func string(_ node: AXUIElement, _ name: String) -> String? {
        attribute(node, name) as? String
    }

    func related(_ node: AXUIElement, _ name: String) -> AXUIElement? {
        guard let value = attribute(node, name), CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
        let child = value as! AXUIElement
        return owns(child) ? child : nil
    }

    func elements(_ node: AXUIElement, _ name: String) -> [AXUIElement] {
        (attribute(node, name) as? [AXUIElement] ?? []).filter(owns)
    }

    func pressable(_ node: AXUIElement) -> Bool {
        guard owns(node), (attribute(node, kAXEnabledAttribute) as? Bool) != false else { return false }
        var names: CFArray?
        return AXUIElementCopyActionNames(node, &names) == .success && (names as? [String])?.contains(kAXPressAction) == true
    }

    func editable(_ node: AXUIElement) -> Bool {
        guard [kAXTextFieldRole, kAXTextAreaRole, kAXComboBoxRole].contains(string(node, kAXRoleAttribute) ?? ""),
              (attribute(node, kAXEnabledAttribute) as? Bool) != false, owns(node) else { return false }
        var settable = DarwinBoolean(false)
        return AXUIElementIsAttributeSettable(node, kAXValueAttribute as CFString, &settable) == .success && settable.boolValue
    }

    func press(_ node: AXUIElement) -> AXError {
        guard owns(node) else { return .illegalArgument }
        return AXUIElementPerformAction(node, kAXPressAction as CFString)
    }

    func set(_ node: AXUIElement, _ value: String) -> AXError {
        guard owns(node) else { return .illegalArgument }
        return AXUIElementSetAttributeValue(node, kAXValueAttribute as CFString, value as CFString)
    }

    func focusField(_ node: AXUIElement) -> AXError {
        guard owns(node) else { return .illegalArgument }
        if (attribute(node, kAXFocusedAttribute) as? Bool) == true { return .success }
        let result = AXUIElementSetAttributeValue(node, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        guard result == .success else { return result }
        return (attribute(node, kAXFocusedAttribute) as? Bool) == true ? .success : .failure
    }

    func edit(_ node: AXUIElement, _ value: String) -> AXError {
        guard owns(node) else { return .illegalArgument }
        return replaceFocusedText(value, focus: { focusField(node) }, read: { string(node, kAXValueAttribute) },
            select: { range in
                var range = range
                guard let selection = AXValueCreate(.cfRange, &range) else { return .illegalArgument }
                return AXUIElementSetAttributeValue(node, kAXSelectedTextRangeAttribute as CFString, selection)
            }, replace: { AXUIElementSetAttributeValue(node, kAXSelectedTextAttribute as CFString, $0 as CFString) })
    }

    func describe(_ node: AXUIElement) -> [String: Any] {
        guard owns(node) else { return [:] }
        var row = safeTextFields { string(node, $0) }
        if let enabled = attribute(node, kAXEnabledAttribute) as? Bool { row["enabled"] = enabled }
        if let value = attribute(node, kAXPositionAttribute), CFGetTypeID(value) == AXValueGetTypeID() {
            var position = CGPoint.zero
            if AXValueGetValue(value as! AXValue, .cgPoint, &position) { row["x"] = Double(position.x) }
        }
        return row
    }

    func matches(_ node: AXUIElement, _ text: String, exact: Bool = false) -> Bool {
        [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].contains { name in
            guard let value = string(node, name) else { return false }
            return exact ? value == text : value.contains(text)
        }
    }

    func label(_ node: AXUIElement, _ title: String) -> Bool {
        [kAXTitleAttribute, kAXDescriptionAttribute].contains { string(node, $0) == title }
    }

    func visible(_ node: AXUIElement) -> Bool {
        (attribute(node, "AXHidden") as? Bool) != true && (attribute(node, "AXVisible") as? Bool) != false
    }

    func isModal(_ node: AXUIElement) -> Bool {
        guard visible(node) else { return false }
        let role = string(node, kAXRoleAttribute) ?? ""
        let subrole = string(node, kAXSubroleAttribute) ?? ""
        return [kAXSheetRole, kAXPopoverRole, kAXMenuRole, "AXDialog", "AXAlert"].contains(role)
            || ["AXDialog", "AXSystemDialog"].contains(subrole)
            || (attribute(node, kAXModalAttribute) as? Bool) == true
    }
}

// Replace text through the focused editor instead of setting its display value.
func replaceFocusedText(_ value: String, focus: () -> AXError, read: () -> String?,
                        select: (CFRange) -> AXError, replace: (String) -> AXError) -> AXError {
    let focused = focus()
    guard focused == .success else { return focused }
    guard let before = read() else { return .noValue }
    let selected = select(CFRange(location: 0, length: before.utf16.count))
    guard selected == .success else { return selected }
    let replaced = replace(value)
    guard replaced == .success else { return replaced }
    return read() == value ? .success : .failure
}

func safeTextFields(_ read: (String) -> String?) -> [String: Any] {
    var row: [String: Any] = [:]
    if let id = read("AXIdentifier") {
        if allowedIdentifier(id) {
            row["id"] = id
        } else {
            row["id"] = redactedID
            row["id_length"] = id.count
        }
    }
    for (key, name, allowed) in [("role", kAXRoleAttribute, axRoles), ("subrole", kAXSubroleAttribute, axSubroles)] {
        if let role = read(name) {
            row[key] = allowed.contains(role) ? role : "other"
        }
    }
    for (key, name) in [("title_length", kAXTitleAttribute), ("description_length", kAXDescriptionAttribute),
                        ("value_length", kAXValueAttribute)] {
        if let value = read(name) { row[key] = value.count }
    }
    return row
}

func allowedIdentifier(_ identifier: String) -> Bool {
    identifier.range(of: "\\A(?:\(identifierPattern))\\z", options: .regularExpression) != nil
}

struct Tree {
    let scope: Scope
    var entries: [(element: AXUIElement, parent: Int?)] = []

    init(_ root: AXUIElement, scope: Scope) {
        self.scope = scope
        append(root, parent: nil, depth: 0)
    }

    var nodes: [AXUIElement] { entries.map(\.element) }
    var modals: [AXUIElement] { nodes.filter(scope.isModal) }

    private mutating func append(_ node: AXUIElement, parent: Int?, depth: Int) {
        guard scope.owns(node), depth < 45, entries.count < 3000,
              !entries.contains(where: { CFEqual($0.element, node) }) else { return }
        let index = entries.count
        entries.append((node, parent))
        let role = scope.string(node, kAXRoleAttribute)
        var children = scope.elements(node, kAXChildrenAttribute).filter { scope.string($0, kAXRoleAttribute) != kAXMenuBarRole }
        if role == kAXApplicationRole {
            children += scope.elements(node, kAXWindowsAttribute)
            children += [kAXFocusedWindowAttribute, kAXMainWindowAttribute].compactMap { scope.related(node, $0) }
        }
        if [kAXApplicationRole, kAXWindowRole, kAXSheetRole, kAXButtonRole, kAXPopUpButtonRole]
            .contains(where: { $0 == role }) {
            children += ["AXShownMenuUIElement", "AXMenu", "AXPopover"].compactMap { scope.related(node, $0) }
            children += scope.elements(node, "AXSheets")
        }
        if role == kAXApplicationRole, let focus = scope.related(node, kAXFocusedUIElementAttribute) {
            var ancestor = focus
            for _ in 0..<12 {
                guard let next = scope.related(ancestor, kAXParentAttribute), !CFEqual(next, node),
                      !children.contains(where: { CFEqual($0, next) }) else { break }
                ancestor = next
            }
            children += [ancestor, focus]
        }
        for child in children { append(child, parent: index, depth: depth + 1) }
    }

    func rows(labels: [String] = []) -> [[String: Any]] {
        entries.map { entry in
            var row = scope.describe(entry.element)
            row["parent"] = entry.parent.map { $0 as Any } ?? NSNull()
            if !labels.isEmpty { row["matches"] = labels.map { scope.matches(entry.element, $0, exact: true) } }
            return row
        }
    }

    func select(_ request: [String: Any], action: String = "", buttonOnly: Bool = false) -> AXUIElement? {
        func target(_ node: AXUIElement) -> AXUIElement? {
            switch action {
            case "press":
                if buttonOnly && ![kAXButtonRole, kAXMenuItemRole].contains(scope.string(node, kAXRoleAttribute) ?? "") {
                    return nil
                }
                return scope.pressable(node) ? node : nil
            case "set":
                return Tree(node, scope: scope).nodes.first(where: scope.editable)
            default:
                return node
            }
        }
        if let identifier = request["id"] as? String,
           let found = nodes.lazy.filter({ scope.string($0, "AXIdentifier") == identifier }).compactMap(target).first {
            return found
        }
        if let title = request["title"] as? String {
            return nodes.lazy.filter { scope.label($0, title) }.compactMap(target).first
        }
        return nil
    }
}

struct Confirmation {
    let title: String
    let identifier: String
    let button: String
    let prior: [AXUIElement]

    init?(trigger: String, prior: [AXUIElement]) {
        switch trigger {
        case "decision":
            (title, identifier, button) = ("确认提交所选答复？", "decision-confirm", "确认答复")
        case "resume":
            (title, identifier, button) = ("确认续接这个会话？", "conversation-confirm-resume", "确认续接")
        default:
            return nil
        }
        self.prior = prior
    }

    func known(_ tree: Tree) -> Bool {
        tree.nodes.contains { tree.scope.label($0, title) }
            || tree.select(["id": identifier, "title": button]) != nil
    }

    func locate(in tree: Tree) -> AXUIElement? {
        matchingModal(tree.modals) { known(Tree($0, scope: tree.scope)) }
    }

    func matchingModal(_ candidates: [AXUIElement], known: (AXUIElement) -> Bool) -> AXUIElement? {
        candidates.last { node in !prior.contains(where: { CFEqual($0, node) }) && known(node) }
    }
}

func dismiss(_ tree: Tree, confirmation: Confirmation?) -> [String: Any] {
    guard let modal = tree.modals.last else { return ["ok": true, "state": "clear"] }
    let scope = tree.scope
    let local = Tree(modal, scope: scope)
    for identifier in ["bot-cancel", "work-content-close"] {
        if let button = local.select(["id": identifier], action: "press", buttonOnly: true) {
            return actionReply(scope.press(button), success: "closed")
        }
    }
    if let confirmation, confirmation.known(local),
       let button = scope.related(modal, kAXCancelButtonAttribute),
       scope.string(button, kAXRoleAttribute) == kAXButtonRole, scope.pressable(button) {
        return actionReply(scope.press(button), success: "closed")
    }
    return error("MODAL_UNCLOSABLE")
}

func error(_ code: String) -> [String: Any] { ["ok": false, "error": code] }

func actionReply(_ result: AXError, success: String = "pressed") -> [String: Any] {
    result == .success ? ["ok": true, "state": success] : error("AX_\(result.rawValue)")
}

enum Binding {
    case unbound
    case bound(Target, ProcessExit)
    case expired(BindFailure)
}

let stopControlID = "conversation-stop"

func ownedStopID(_ request: [String: Any]) -> String? {
    guard let session = request["session_id"] as? String, let turn = request["turn_id"] as? String,
          session.utf8.count == 32, turn.utf8.count == 32 else { return nil }
    let identifier = "\(stopControlID)-\(session)-\(turn)"
    return allowedIdentifier(identifier) ? identifier : nil
}

struct Driver {
    var binding: Binding = .unbound
    var confirmation: Confirmation?

    mutating func validateBinding<App: BindingApplication>(
        lookupApp: (pid_t) -> App?, lookupProcess: (pid_t) -> kinfo_proc?
    ) -> Result<(Target, App)?, BindFailure> {
        switch binding {
        case .unbound: return .success(nil)
        case let .expired(failure): return .failure(failure)
        case let .bound(target, exit):
            do throws(BindFailure) {
                guard !exit.hasExited() else { throw BindFailure(stage: "PROCESS_EXITED") }
                return .success((target, try target.validate(lookupApp: lookupApp, lookupProcess: lookupProcess)))
            } catch {
                if ["PROCESS_EXITED", "PROCESS_START_TIME_MISMATCH"].contains(error.stage) {
                    binding = .expired(error)
                    confirmation = nil
                }
                return .failure(error)
            }
        }
    }

    private func bindingReply(_ failure: BindFailure) -> [String: Any] {
        let code: String
        if case .expired = binding { code = "BINDING_EXPIRED" }
        else { code = "BINDING_UNAVAILABLE" }
        return ["ok": false, "error": code, "stage": failure.stage, "facts": failure.facts]
    }

    mutating func response(_ request: [String: Any]) -> [String: Any] {
        let command = request["command"] as? String ?? ""
        func reject(_ stage: String, code: String = "INVALID_APP", facts: [String: Bool] = [:]) -> [String: Any] {
            guard command == "bind" else { return error(code) }
            return ["ok": false, "error": code, "stage": stage, "facts": facts]
        }
        let bound: (Target, NSRunningApplication)?
        switch validateBinding(lookupApp: NSRunningApplication.init(processIdentifier:), lookupProcess: Target.processInfo) {
        case let .success(value): bound = value
        case let .failure(failure): return bindingReply(failure)
        }
        guard request["pid"] == nil else { return reject("INVALID_REQUEST", code: "INVALID_REQUEST") }
        if command == "trusted" { return ["ok": true, "trusted": AXIsProcessTrusted()] }
        if command == "running" {
            return ["ok": true, "running": !NSRunningApplication.runningApplications(withBundleIdentifier: "app.anpai.mac").isEmpty]
        }
        guard AXIsProcessTrusted() else { return reject("ACCESSIBILITY_DENIED", code: "ACCESSIBILITY_DENIED") }
        if command == "bind" {
            guard bound == nil else { return reject("ALREADY_BOUND") }
            guard let path = request["bundle"] as? String else { return reject("BUNDLE_PATH_MISSING") }
            do throws(BindFailure) {
                let selected = try Target.find(path)
                guard let exit = ProcessExit(selected.pid) else { return reject("EXIT_WATCH_FAILED") }
                binding = .bound(selected, exit)
                return ["ok": true, "bound_pid": Int(selected.pid)]
            } catch { return reject(error.stage, facts: error.facts) }
        }
        guard let (target, app) = bound else { return error("INVALID_APP") }
        if command == "quit" { return ["ok": app.terminate()] }

        let scope = Scope(pid: target.pid)
        let root = AXUIElementCreateApplication(target.pid)
        guard scope.owns(root) else { return error("INVALID_APP") }
        AXUIElementSetMessagingTimeout(root, 0.75)
        if command == "focus" {
            guard let node = scope.related(root, kAXFocusedUIElementAttribute) else { return error("NO_FOCUS") }
            return ["ok": true, "node": scope.describe(node)]
        }
        if ["snapshot", "tree", "dismiss", "escape_modal"].contains(command) {
            guard !scope.elements(root, kAXWindowsAttribute).isEmpty || scope.related(root, kAXFocusedWindowAttribute) != nil else {
                return error("WINDOW_NOT_FOUND")
            }
        }
        if command == "snapshot" || command == "tree" {
            let labels = command == "snapshot" ? Array((request["labels"] as? [String] ?? []).prefix(8)) : []
            return ["ok": true, "nodes": Tree(root, scope: scope).rows(labels: labels)]
        }

        let tree = Tree(root, scope: scope)
        switch command {
        case "dismiss":
            if request["inspect_only"] as? Bool == true {
                return ["ok": true, "state": tree.modals.isEmpty ? "clear" : "blocked"]
            }
            return dismiss(tree, confirmation: confirmation)
        case "escape_modal":
            guard !tree.modals.isEmpty else { return ["ok": true, "state": "clear"] }
            switch validateBinding(lookupApp: NSRunningApplication.init(processIdentifier:), lookupProcess: Target.processInfo) {
            case .success(.some): break
            case .success(nil): return error("INVALID_APP")
            case let .failure(failure): return bindingReply(failure)
            }
            let escape: CGKeyCode = 53
            guard let down = CGEvent(keyboardEventSource: nil, virtualKey: escape, keyDown: true),
                  let up = CGEvent(keyboardEventSource: nil, virtualKey: escape, keyDown: false) else {
                return error("ESCAPE_UNAVAILABLE")
            }
            // Never post to the session or another App.
            down.postToPid(target.pid)
            up.postToPid(target.pid)
            return ["ok": true, "state": "escape"]
        case "arm_confirmation":
            confirmation = Confirmation(trigger: request["trigger"] as? String ?? "", prior: tree.modals)
            return confirmation == nil ? error("INVALID_REQUEST") : ["ok": true]
        case "modal", "confirm":
            guard let pending = confirmation, let modal = pending.locate(in: tree) else {
                return error("MODAL_NOT_FOUND")
            }
            if command == "modal" { return ["ok": true] }
            let local = Tree(modal, scope: scope)
            guard let button = local.select(["id": pending.identifier, "title": pending.button], action: "press", buttonOnly: true) else {
                return error("MODAL_BUTTON_NOT_FOUND")
            }
            let result = scope.press(button)
            if result == .success { confirmation = nil }
            return actionReply(result)
        case "match":
            guard let texts = request["texts"] as? [String], (1...8).contains(texts.count) else { return error("INVALID_REQUEST") }
            let exact = request["exact"] as? Bool == true
            if request["id"] != nil {
                let node = tree.select(request, action: "set")
                let value = node.flatMap { scope.string($0, kAXValueAttribute) }
                return ["ok": true, "matches": texts.map { value == $0 }]
            }
            return ["ok": true, "matches": texts.map { text in tree.nodes.contains { scope.matches($0, text, exact: exact) } }]
        case "check_owned_turn", "stop_owned_turn":
            // This ID must be provided by the stop button for the selected session and its active turn.
            guard let identifier = ownedStopID(request), tree.modals.isEmpty,
                  let window = scope.related(root, kAXFocusedWindowAttribute) ?? scope.related(root, kAXMainWindowAttribute) else {
                return error("TURN_IDENTITY_UNVERIFIED")
            }
            let buttons = Tree(window, scope: scope).nodes.filter { node in
                scope.string(node, "AXIdentifier") == identifier
                    && scope.string(node, kAXRoleAttribute) == kAXButtonRole && scope.visible(node)
            }
            guard buttons.count == 1, let button = buttons.first, scope.pressable(button) else {
                return error("TURN_IDENTITY_UNVERIFIED")
            }
            if command == "check_owned_turn" { return ["ok": true] }
            return actionReply(scope.press(button))
        case "press", "set", "wait", "edit", "focus_field":
            let action = switch command {
            case "wait": request["action"] as? String ?? ""
            case "edit", "focus_field": "set"
            default: command
            }
            guard let node = tree.select(request, action: action) else { return error("ELEMENT_UNAVAILABLE") }
            if command == "wait" { return ["ok": true, "node": scope.describe(node)] }
            if command == "press" {
                let identifier = scope.string(node, "AXIdentifier") ?? ""
                guard identifier != stopControlID, !identifier.hasPrefix(stopControlID + "-") else {
                    return error("INVALID_REQUEST")
                }
                return actionReply(scope.press(node))
            }
            if command == "focus_field" { return actionReply(scope.focusField(node), success: "focused") }
            guard let value = request["value"] as? String else { return error("MISSING_VALUE") }
            if command == "edit" { return actionReply(scope.edit(node, value), success: "edited") }
            return actionReply(scope.set(node, value), success: "set")
        default:
            return error("UNKNOWN_COMMAND")
        }
    }
}

#if AX_DRIVER_CHECKS
switch CommandLine.arguments.dropFirst().first {
case "redaction":
    let scope = Scope(pid: getpid())
    let own = AXUIElementCreateApplication(getpid())
    let foreign = AXUIElementCreateApplication(getppid())
    precondition(scope.owns(own) && !scope.owns(foreign))
    precondition(Tree(foreign, scope: scope).nodes.isEmpty)
    precondition(scope.describe(foreign).isEmpty && scope.press(foreign) == .illegalArgument)
    precondition(scope.set(foreign, "unused") == .illegalArgument && scope.related(foreign, kAXFocusedUIElementAttribute) == nil)
    precondition(scope.edit(foreign, "unused") == .illegalArgument && scope.focusField(foreign) == .illegalArgument)
    let fields = safeTextFields { ["AXIdentifier": "private id", kAXRoleAttribute: "AXTextArea",
        kAXSubroleAttribute: "AXPrivateSubrole", kAXTitleAttribute: "private title",
        kAXDescriptionAttribute: "private description", kAXValueAttribute: "private body",
        kAXHelpAttribute: "private help"][$0] }
    let encoded = try JSONSerialization.data(withJSONObject: fields)
    precondition(!String(decoding: encoded, as: UTF8.self).lowercased().contains("private"))
    precondition(Set(fields.keys) == ["id", "id_length", "role", "subrole", "title_length", "description_length", "value_length"])
    precondition(fields["value_length"] as? Int == 12 && fields["id_length"] as? Int == 10)
    precondition(fields["id"] as? String == redactedID && fields["subrole"] as? String == "other")
    precondition(fields["role"] as? String == "AXTextArea")
    let id = "decision-d-\(String(repeating: "a", count: 32))-option-1"
    precondition(safeTextFields { $0 == "AXIdentifier" ? id : nil }["id"] as? String == id)
    precondition(!allowedIdentifier(id + "\n") && !allowedIdentifier(id + "٣"))
case "focused-edit":
    var value = "旧🙂"
    var actions: [String] = []
    let result = replaceFocusedText("新🙂", focus: {
        actions.append("focus"); return .success
    }, read: {
        actions.append("read"); return value
    }, select: { range in
        precondition(range.location == 0 && range.length == 3)
        actions.append("select"); return .success
    }, replace: { text in
        actions.append("replace"); value = text; return .success
    })
    precondition(result == .success && value == "新🙂")
    precondition(actions == ["focus", "read", "select", "replace", "read"])
    precondition(replaceFocusedText("未提交", focus: { .success }, read: { value },
                                    select: { _ in .success }, replace: { _ in .success }) == .failure)
    precondition(replaceFocusedText("不可聚焦", focus: { .cannotComplete }, read: { preconditionFailure() },
                                    select: { _ in preconditionFailure() }, replace: { _ in preconditionFailure() }) == .cannotComplete)
case "confirmation":
    // Use opaque AX handles as identities without reading any of their AX attributes.
    let first = AXUIElementCreateApplication(1)
    let replacement = AXUIElementCreateApplication(2)
    let unrelated = AXUIElementCreateApplication(3)
    let pending = Confirmation(trigger: "decision", prior: [first])!
    precondition(pending.matchingModal([unrelated]) { _ in false } == nil)
    precondition(pending.matchingModal([first]) { _ in true } == nil)
    let fresh = Confirmation(trigger: "decision", prior: [])!
    precondition(fresh.matchingModal([first, unrelated]) { CFEqual($0, first) }.map { CFEqual($0, first) } == true)
    precondition(fresh.matchingModal([unrelated, replacement]) { CFEqual($0, replacement) }
        .map { CFEqual($0, replacement) } == true)
case "turn":
    let session = String(repeating: "a", count: 32), turn = String(repeating: "b", count: 32)
    precondition(ownedStopID(["session_id": session, "turn_id": turn]) == "\(stopControlID)-\(session)-\(turn)")
    precondition(ownedStopID(["session_id": session]) == nil)
    precondition(ownedStopID(["session_id": session, "turn_id": String(repeating: "x", count: 32)]) == nil)
case "binding-without-launch-date", "binding-without-kernel-time", "binding-renewal":
    struct FakeApplication: BindingApplication {
        let processIdentifier = getpid()
        let isTerminated = false
        let bundleIdentifier: String? = "app.anpai.mac"
        let bundleURL: URL?
        let executableURL: URL?
        let launchDate: Date? = nil
    }
    let folder = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
    let executable = folder.appendingPathComponent("Anpai.app/Contents/MacOS/Anpai")
    try FileManager.default.createDirectory(at: executable.deletingLastPathComponent(), withIntermediateDirectories: true)
    try Data().write(to: executable)
    let bundle = try Target.bundlePath(folder.appendingPathComponent("Anpai.app").path)
    let app = FakeApplication(bundleURL: bundle, executableURL: executable)
    let canReadStart = CommandLine.arguments[1] != "binding-without-kernel-time"
    precondition(app.launchDate == nil)
    guard let liveProcess = Target.processInfo(app.processIdentifier) else {
        preconditionFailure("could not read test process from kernel")
    }
    let lookupApp: (pid_t) -> FakeApplication? = { $0 == app.processIdentifier ? app : nil }
    do {
        let target = try Target.select([app], parent: getppid(), bundle: bundle, lookupApp: lookupApp,
                                       lookupProcess: { $0 == app.processIdentifier && canReadStart ? liveProcess : nil })
        precondition(canReadStart && target.pid == app.processIdentifier)

        var replacement = liveProcess
        let micros = replacement.kp_proc.p_un.__p_starttime.tv_usec
        replacement.kp_proc.p_un.__p_starttime.tv_usec = (micros + 1) % 1_000_000
        if CommandLine.arguments[1] == "binding-renewal" {
            let exit = ProcessExit(app.processIdentifier)!
            var driver = Driver(binding: .bound(target, exit), confirmation: Confirmation(trigger: "decision", prior: []))
            func stage(_ result: Result<(Target, FakeApplication)?, BindFailure>) -> String? {
                if case let .failure(error) = result { return error.stage }
                return nil
            }

            precondition(stage(driver.validateBinding(lookupApp: { _ in nil }, lookupProcess: { _ in liveProcess }))
                == "APP_NOT_RUNNING")
            precondition(stage(driver.validateBinding(lookupApp: lookupApp, lookupProcess: { _ in nil }))
                == "PROCESS_START_TIME_UNAVAILABLE")
            let renewed = try driver.validateBinding(lookupApp: lookupApp, lookupProcess: { _ in liveProcess }).get()
            precondition(renewed?.0.pid == target.pid)
            precondition(driver.confirmation != nil)

            precondition(stage(driver.validateBinding(lookupApp: lookupApp, lookupProcess: { _ in replacement }))
                == "PROCESS_START_TIME_MISMATCH")
            precondition(driver.confirmation == nil)
            precondition(stage(driver.validateBinding(lookupApp: lookupApp, lookupProcess: { _ in liveProcess }))
                == "PROCESS_START_TIME_MISMATCH")
            let reply = driver.response(["command": "quit"])
            precondition(reply["error"] as? String == "BINDING_EXPIRED")
            precondition(reply["stage"] as? String == "PROCESS_START_TIME_MISMATCH")
        }
        do {
            _ = try target.validate(lookupApp: lookupApp, lookupProcess: { _ in replacement })
            preconditionFailure("accepted a different generation of the same PID")
        } catch {
            precondition(error.stage == "PROCESS_START_TIME_MISMATCH", error.stage)
        }
    } catch {
        precondition(!canReadStart && error.stage == "PROCESS_START_TIME_UNAVAILABLE", error.stage)
        precondition(error.facts == ["multiple_enumerated": false])
    }
case "binding":
    let files = FileManager.default
    let folder = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
    let bundle = folder.appendingPathComponent("Anpai.app", isDirectory: true)
    try files.createDirectory(at: bundle, withIntermediateDirectories: false)
    precondition((try? Target.bundlePath(bundle.path))?.path == bundle.path)
    precondition((try? Target.bundlePath(folder.path + "/../" + folder.lastPathComponent + "/Anpai.app")) == nil)
    try files.removeItem(at: bundle)
    try files.createSymbolicLink(atPath: bundle.path, withDestinationPath: "/")
    precondition((try? Target.bundlePath(bundle.path)) == nil)

    let child = Process()
    let input = Pipe()
    child.executableURL = URL(fileURLWithPath: "/bin/cat")
    child.standardInput = input
    try child.run()
    let exit = ProcessExit(child.processIdentifier)!
    precondition(!exit.hasExited())
    input.fileHandleForWriting.closeFile()
    child.waitUntilExit()
    precondition(exit.hasExited() && exit.hasExited())
    let target = Target(pid: child.processIdentifier, parent: getppid(), bundle: bundle, started: timeval())
    var driver = Driver(binding: .bound(target, exit), confirmation: Confirmation(trigger: "decision", prior: []))
    precondition(driver.response(["command": "trusted"])["error"] as? String == "BINDING_EXPIRED")
    if case .expired = driver.binding {} else { preconditionFailure("binding was not retired") }
    precondition(driver.confirmation == nil)
    for command in ["bind", "tree", "quit", "running", "dismiss", "escape_modal"] {
        precondition(driver.response(["command": command, "bundle": bundle.path])["error"] as? String == "BINDING_EXPIRED")
    }
default:
    preconditionFailure("Missing AX check")
}
#else
var driver = Driver()
while let line = readLine() {
    guard let data = line.data(using: .utf8) else { continue }
    let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    var reply = driver.response(request)
    reply["request"] = request["request"] as? Int
    if let data = try? JSONSerialization.data(withJSONObject: reply, options: [.sortedKeys]),
       let line = String(data: data, encoding: .utf8) { print(line); fflush(stdout) }
}
#endif
