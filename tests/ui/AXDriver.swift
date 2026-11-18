// A single, stable accessibility client. Never asks macOS to show a permission prompt.
import AppKit
import ApplicationServices
import Foundation

func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success ? value : nil
}

func string(_ element: AXUIElement, _ name: String) -> String? {
    attribute(element, name) as? String
}

func related(_ element: AXUIElement, _ name: String) -> AXUIElement? {
    guard let value = attribute(element, name), CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return (value as! AXUIElement)
}

func elements(_ element: AXUIElement, _ name: String) -> [AXUIElement] {
    attribute(element, name) as? [AXUIElement] ?? []
}

struct Tree {
    var entries: [(element: AXUIElement, parent: Int?)] = []

    init(_ root: AXUIElement) {
        append(root, parent: nil, depth: 0)
    }

    private mutating func append(_ node: AXUIElement, parent: Int?, depth: Int) {
        guard depth < 45, entries.count < 3000,
              !entries.contains(where: { CFEqual($0.element, node) }) else { return }
        let index = entries.count
        entries.append((node, parent))
        let role = string(node, kAXRoleAttribute)
        var children = elements(node, kAXChildrenAttribute).filter { string($0, kAXRoleAttribute) != kAXMenuBarRole }
        if role == kAXApplicationRole {
            children += elements(node, kAXWindowsAttribute)
            children += [kAXFocusedWindowAttribute, kAXMainWindowAttribute].compactMap { related(node, $0) }
        }
        if [kAXApplicationRole, kAXWindowRole, kAXSheetRole, kAXButtonRole, kAXPopUpButtonRole]
            .contains(where: { $0 == role }) {
            children += ["AXShownMenuUIElement", "AXMenu", "AXPopover"].compactMap { related(node, $0) }
            children += elements(node, "AXSheets")
        }
        if role == kAXApplicationRole, let focus = related(node, kAXFocusedUIElementAttribute) {
            // SwiftUI may expose an active menu/sheet through focus before it appears in AXChildren.
            var ancestor = focus
            for _ in 0..<12 {
                guard let next = related(ancestor, kAXParentAttribute), !CFEqual(next, node),
                      !children.contains(where: { CFEqual($0, next) }) else { break }
                ancestor = next
            }
            children.append(ancestor)
            children.append(focus)
        }
        for child in children { append(child, parent: index, depth: depth + 1) }
    }

    func rows() -> [[String: Any]] {
        entries.map { entry in
            var row = describe(entry.element)
            row["parent"] = entry.parent.map { $0 as Any } ?? NSNull()
            return row
        }
    }
}


func describe(_ node: AXUIElement) -> [String: Any] {
    var row: [String: Any] = [:]
    for (key, name) in [("id", "AXIdentifier"), ("role", kAXRoleAttribute), ("title", kAXTitleAttribute),
                        ("description", kAXDescriptionAttribute), ("value", kAXValueAttribute), ("help", kAXHelpAttribute)] {
        if let value = string(node, name) { row[key] = value }
    }
    if let enabled = attribute(node, kAXEnabledAttribute) as? Bool { row["enabled"] = enabled }
    if let value = attribute(node, kAXPositionAttribute), CFGetTypeID(value) == AXValueGetTypeID() {
        var position = CGPoint.zero
        if AXValueGetValue(value as! AXValue, .cgPoint, &position) { row["x"] = Double(position.x) }
    }
    return row
}

func actions(_ node: AXUIElement) -> [String] {
    var names: CFArray?
    guard AXUIElementCopyActionNames(node, &names) == .success else { return [] }
    return names as? [String] ?? []
}

func isPressable(_ node: AXUIElement) -> Bool { actions(node).contains(kAXPressAction) }

func isEditable(_ node: AXUIElement) -> Bool {
    guard [kAXTextFieldRole, kAXTextAreaRole, kAXComboBoxRole].contains(string(node, kAXRoleAttribute) ?? "") else { return false }
    var settable = DarwinBoolean(false)
    return AXUIElementIsAttributeSettable(node, kAXValueAttribute as CFString, &settable) == .success && settable.boolValue
}

func enabled(_ node: AXUIElement) -> Bool { (attribute(node, kAXEnabledAttribute) as? Bool) != false }

func select(_ tree: Tree, request: [String: Any], operation: String) -> AXUIElement? {
    let identifier = request["id"] as? String
    let title = request["title"] as? String
    let role = request["role"] as? String
    let nodes = tree.entries.map(\.element)
    func target(_ node: AXUIElement) -> AXUIElement? {
        if let role, string(node, kAXRoleAttribute) != role { return nil }
        switch operation {
        case "press":
            if isPressable(node) { return enabled(node) ? node : nil }
            return Tree(node).entries.dropFirst().map(\.element).first { enabled($0) && isPressable($0) }
        case "set":
            return Tree(node).entries.map(\.element).first { enabled($0) && isEditable($0) }
        default:
            return node
        }
    }
    if let identifier {
        let matches = nodes.filter { string($0, "AXIdentifier") == identifier }
        if let match = matches.lazy.compactMap(target).first { return match }
    }
    if let title {
        return nodes.lazy.filter { node in
            [kAXTitleAttribute, kAXDescriptionAttribute].contains { name in string(node, name) == title }
        }.compactMap(target).first
    }
    return nil
}

func dismiss(_ tree: Tree) -> Bool {
    let modalRoles = [kAXSheetRole, kAXPopoverRole, kAXMenuRole, "AXDialog", "AXAlert"]
    for entry in tree.entries.reversed() {
        let node = entry.element
        let role = string(node, kAXRoleAttribute)
        let subrole = string(node, kAXSubroleAttribute)
        guard modalRoles.contains(role ?? "") || ["AXDialog", "AXSystemDialog"].contains(subrole ?? "") else { continue }
        if actions(node).contains(kAXCancelAction),
           AXUIElementPerformAction(node, kAXCancelAction as CFString) == .success { return true }
        if let cancel = related(node, kAXCancelButtonAttribute), enabled(cancel),
           AXUIElementPerformAction(cancel, kAXPressAction as CFString) == .success { return true }
        let modal = Tree(node)
        for title in ["取消", "Cancel", "关闭", "Close"] {
            if let button = select(modal, request: ["title": title], operation: "press"),
               AXUIElementPerformAction(button, kAXPressAction as CFString) == .success { return true }
        }
    }
    return false
}

func response(_ request: [String: Any]) -> [String: Any] {
    let command = request["command"] as? String ?? ""
    if command == "trusted" { return ["ok": true, "trusted": AXIsProcessTrusted()] }
    if command == "screen" { return ["ok": true, "trusted": CGPreflightScreenCaptureAccess()] }
    if command == "running" {
        return ["ok": true, "pids": NSRunningApplication.runningApplications(withBundleIdentifier: "app.anpai.mac").map { Int($0.processIdentifier) }]
    }
    guard AXIsProcessTrusted() else { return ["ok": false, "error": "ACCESSIBILITY_DENIED"] }
    guard let number = request["pid"] as? Int, number > 0,
          let app = NSRunningApplication(processIdentifier: pid_t(number)),
          app.bundleIdentifier == "app.anpai.mac" else { return ["ok": false, "error": "INVALID_APP"] }
    if command == "quit" { return ["ok": app.terminate()] }
    if command == "window_id" {
        let list = (CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]) ?? []
        let window = list.first { ($0[kCGWindowOwnerPID as String] as? Int) == number && ($0[kCGWindowLayer as String] as? Int) == 0 }
        if let id = window?[kCGWindowNumber as String] as? Int { return ["ok": true, "window_id": id] }
        return ["ok": false, "error": "WINDOW_NOT_FOUND"]
    }
    let root = AXUIElementCreateApplication(pid_t(number))
    AXUIElementSetMessagingTimeout(root, 0.75)
    if command == "focus" {
        guard let node = related(root, kAXFocusedUIElementAttribute) else { return ["ok": false, "error": "NO_FOCUS"] }
        return ["ok": true, "node": describe(node)]
    }
    if command == "snapshot" || command == "tree" {
        guard !elements(root, kAXWindowsAttribute).isEmpty || related(root, kAXFocusedWindowAttribute) != nil else {
            return ["ok": false, "error": "WINDOW_NOT_FOUND"]
        }
        return ["ok": true, "nodes": Tree(root).rows()]
    }
    if command == "dismiss" { return ["ok": dismiss(Tree(root))] }
    guard ["press", "set", "wait"].contains(command) else { return ["ok": false, "error": "UNKNOWN_COMMAND"] }
    // Wait in short bounded probes so the client can enforce its own overall deadline.
    let budget = command == "wait" ? min(1.0, max(0, request["seconds"] as? Double ?? 0)) : 0
    let deadline = ProcessInfo.processInfo.systemUptime + budget
    repeat {
        if let node = select(Tree(root), request: request, operation: command == "wait" ? (request["action"] as? String ?? "") : command) {
            if command == "wait" { return ["ok": true, "node": describe(node)] }
            let result: AXError
            if command == "press" {
                result = AXUIElementPerformAction(node, kAXPressAction as CFString)
            } else if let value = request["value"] as? String {
                result = AXUIElementSetAttributeValue(node, kAXValueAttribute as CFString, value as CFString)
            } else { return ["ok": false, "error": "MISSING_VALUE"] }
            return ["ok": result == .success, "error": "AX_\(result.rawValue)"]
        }
        if ProcessInfo.processInfo.systemUptime < deadline { Thread.sleep(forTimeInterval: 0.05) }
    } while ProcessInfo.processInfo.systemUptime < deadline
    return ["ok": false, "error": "ELEMENT_UNAVAILABLE"]
}

while let line = readLine() {
    guard let data = line.data(using: .utf8) else { continue }
    let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    var reply = response(request)
    reply["request"] = request["request"]
    if let data = try? JSONSerialization.data(withJSONObject: reply, options: [.sortedKeys]),
       let line = String(data: data, encoding: .utf8) { print(line); fflush(stdout) }
}
