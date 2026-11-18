// Reads AX metadata and performs actions only in the runner's temporary App.
import AppKit
import ApplicationServices
import Darwin
import Foundation

struct Target {
    let pid: pid_t
    let parent: pid_t
    let bundle: URL
    let launched: Date

    static func find(_ path: String) -> Target? {
        let bundle = URL(fileURLWithPath: path, isDirectory: true).resolvingSymlinksInPath()
        let directory = bundle.deletingLastPathComponent()
        var info = stat()
        guard bundle.path == path, bundle.lastPathComponent == "Anpai.app",
              directory.deletingLastPathComponent().path == "/private/tmp",
              directory.lastPathComponent.range(of: #"^anpai-ui-[a-z0-9_]{8}$"#, options: .regularExpression) != nil,
              lstat(directory.path, &info) == 0, info.st_uid == getuid(),
              info.st_mode & (S_IFMT | 0o777) == (S_IFDIR | 0o700) else { return nil }
        let parent = getppid()
        let matches = NSRunningApplication.runningApplications(withBundleIdentifier: "app.anpai.mac").compactMap { app -> Target? in
            guard let launched = app.launchDate else { return nil }
            let target = Target(pid: app.processIdentifier, parent: parent, bundle: bundle, launched: launched)
            return target.application() == nil ? nil : target
        }
        return matches.count == 1 ? matches[0] : nil
    }

    func application() -> NSRunningApplication? {
        guard parent > 1, getppid() == parent,
              let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated,
              app.bundleIdentifier == "app.anpai.mac", app.launchDate == launched,
              app.bundleURL?.resolvingSymlinksInPath().path == bundle.path,
              app.executableURL?.resolvingSymlinksInPath().path == bundle.path + "/Contents/MacOS/Anpai" else { return nil }
        var query = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        guard sysctl(&query, u_int(query.count), &info, &size, nil, 0) == 0,
              size == MemoryLayout<kinfo_proc>.stride, info.kp_eproc.e_ppid == parent else { return nil }
        return app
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

    func isModal(_ node: AXUIElement) -> Bool {
        guard (attribute(node, "AXHidden") as? Bool) != true,
              (attribute(node, "AXVisible") as? Bool) != false else { return false }
        let role = string(node, kAXRoleAttribute) ?? ""
        let subrole = string(node, kAXSubroleAttribute) ?? ""
        return [kAXSheetRole, kAXPopoverRole, kAXMenuRole, "AXDialog", "AXAlert"].contains(role)
            || ["AXDialog", "AXSystemDialog"].contains(subrole)
            || (attribute(node, kAXModalAttribute) as? Bool) == true
    }
}

let identifierPattern = #"^(?:section-(?:conversation|staff)|rail-logo|decisions|main-title|lead-(?:main|[a-f0-9]{32})|decision-(?:confirm|d-[a-f0-9]{32}-(?:option-[0-9]+|submit))|conversation-(?:start|input|send|stop|resume|confirm-resume)|bot-(?:add|edit|search|name|role(?:-lead|-worker|-reviewer)?|studio|brief|cancel|save|executor-add|executor-[0-9]+-(?:cli|model|effort|up|down|remove))|work-(?:section|refresh|view-toggle|content-close|(?:task|card)-[a-f0-9]{32}|handoff-[a-f0-9]{32}-[a-f0-9]{64}|review-[a-f0-9]{32}-notes|evidence-[a-f0-9]{64}))$"#

func safeTextFields(_ read: (String) -> String?) -> [String: Any] {
    var row: [String: Any] = [:]
    if let id = read("AXIdentifier") {
        row["id"] = id.range(of: identifierPattern, options: .regularExpression) != nil ? id : "[已隐去]"
    }
    for (key, name) in [("role", kAXRoleAttribute), ("subrole", kAXSubroleAttribute)] {
        if let role = read(name), role.range(of: #"^AX[A-Za-z]{1,35}$"#, options: .regularExpression) != nil {
            row[key] = role
        }
    }
    for (key, name) in [("title_length", kAXTitleAttribute), ("description_length", kAXDescriptionAttribute),
                        ("value_length", kAXValueAttribute)] {
        if let value = read(name) { row[key] = value.count }
    }
    return row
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
    var modal: AXUIElement?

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
        tree.nodes.contains { tree.scope.matches($0, title, exact: true) }
            || tree.select(["id": identifier]) != nil
    }

    mutating func locate(in tree: Tree) -> Bool {
        let candidates = tree.modals.filter { node in !prior.contains(where: { CFEqual($0, node) }) }
        if let modal { return candidates.contains { CFEqual($0, modal) } }
        // A native confirmation may expose no heading. Only accept an unambiguous new modal in that case.
        modal = candidates.last { known(Tree($0, scope: tree.scope)) }
        if modal == nil && candidates.count == 1 { modal = candidates[0] }
        return modal != nil
    }
}

func dismiss(_ tree: Tree, confirmation: Confirmation?) -> [String: Any] {
    let scope = tree.scope
    for modal in tree.modals.reversed() {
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
    }
    return tree.modals.isEmpty ? ["ok": true, "state": "clear"] : error("MODAL_UNCLOSABLE")
}

func error(_ code: String) -> [String: Any] { ["ok": false, "error": code] }

func actionReply(_ result: AXError, success: String = "pressed") -> [String: Any] {
    result == .success ? ["ok": true, "state": success] : error("AX_\(result.rawValue)")
}

struct Driver {
    var target: Target?
    var confirmation: Confirmation?

    mutating func response(_ request: [String: Any]) -> [String: Any] {
        let command = request["command"] as? String ?? ""
        guard request["pid"] == nil else { return error("INVALID_REQUEST") }
        if command == "trusted" { return ["ok": true, "trusted": AXIsProcessTrusted()] }
        if command == "running" {
            return ["ok": true, "running": !NSRunningApplication.runningApplications(withBundleIdentifier: "app.anpai.mac").isEmpty]
        }
        guard AXIsProcessTrusted() else { return error("ACCESSIBILITY_DENIED") }
        if command == "bind" {
            guard target == nil, let path = request["bundle"] as? String,
                  let selected = Target.find(path) else { return error("INVALID_APP") }
            target = selected
            return ["ok": true, "bound_pid": Int(selected.pid)]
        }
        guard let target, let app = target.application() else { return error("INVALID_APP") }
        if command == "quit" { return ["ok": app.terminate()] }

        let scope = Scope(pid: target.pid)
        let root = AXUIElementCreateApplication(target.pid)
        guard scope.owns(root) else { return error("INVALID_APP") }
        AXUIElementSetMessagingTimeout(root, 0.75)
        if command == "focus" {
            guard let node = scope.related(root, kAXFocusedUIElementAttribute) else { return error("NO_FOCUS") }
            return ["ok": true, "node": scope.describe(node)]
        }
        if command == "snapshot" || command == "tree" {
            guard !scope.elements(root, kAXWindowsAttribute).isEmpty || scope.related(root, kAXFocusedWindowAttribute) != nil else {
                return error("WINDOW_NOT_FOUND")
            }
            let labels = command == "snapshot" ? Array((request["labels"] as? [String] ?? []).prefix(8)) : []
            return ["ok": true, "nodes": Tree(root, scope: scope).rows(labels: labels)]
        }

        let tree = Tree(root, scope: scope)
        switch command {
        case "dismiss":
            return dismiss(tree, confirmation: confirmation)
        case "arm_confirmation":
            confirmation = Confirmation(trigger: request["trigger"] as? String ?? "", prior: tree.modals)
            return confirmation == nil ? error("INVALID_REQUEST") : ["ok": true]
        case "modal", "confirm":
            guard var pending = confirmation, pending.locate(in: tree), let modal = pending.modal else {
                return error("MODAL_NOT_FOUND")
            }
            confirmation = pending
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
        case "stop_owned_turn":
            guard let prompt = request["visible_prompt"] as? String, !prompt.isEmpty, tree.modals.isEmpty,
                  tree.nodes.contains(where: { scope.matches($0, prompt, exact: true) }),
                  let button = tree.select(["id": "conversation-stop"], action: "press", buttonOnly: true) else {
                return error("TURN_NOT_VISIBLE")
            }
            return actionReply(scope.press(button))
        case "press", "set", "wait":
            let action = command == "wait" ? request["action"] as? String ?? "" : command
            guard let node = tree.select(request, action: action) else { return error("ELEMENT_UNAVAILABLE") }
            if command == "wait" { return ["ok": true, "node": scope.describe(node)] }
            if command == "press" {
                guard scope.string(node, "AXIdentifier") != "conversation-stop" else { return error("INVALID_REQUEST") }
                return actionReply(scope.press(node))
            }
            guard let value = request["value"] as? String else { return error("MISSING_VALUE") }
            return actionReply(scope.set(node, value), success: "set")
        default:
            return error("UNKNOWN_COMMAND")
        }
    }
}

#if AX_DRIVER_CHECKS
let scope = Scope(pid: getpid())
let own = AXUIElementCreateApplication(getpid())
let foreign = AXUIElementCreateApplication(getppid())
precondition(scope.owns(own) && !scope.owns(foreign))
precondition(Tree(foreign, scope: scope).nodes.isEmpty)
precondition(scope.describe(foreign).isEmpty && scope.press(foreign) == .illegalArgument)
precondition(scope.set(foreign, "unused") == .illegalArgument && scope.related(foreign, kAXFocusedUIElementAttribute) == nil)
let fields = safeTextFields { ["AXIdentifier": "private id", kAXRoleAttribute: "AXTextArea",
    kAXTitleAttribute: "private title", kAXDescriptionAttribute: "private description",
    kAXValueAttribute: "private body", kAXHelpAttribute: "private help"][$0] }
let encoded = try JSONSerialization.data(withJSONObject: fields)
precondition(!String(decoding: encoded, as: UTF8.self).contains("private"))
precondition(Set(fields.keys) == ["id", "role", "title_length", "description_length", "value_length"])
precondition(fields["value_length"] as? Int == 12)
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
