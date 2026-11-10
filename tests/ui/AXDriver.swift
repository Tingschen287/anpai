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

func children(_ element: AXUIElement) -> [AXUIElement] {
    (attribute(element, kAXChildrenAttribute) as? [AXUIElement]) ?? []
}

func traverse(_ element: AXUIElement, _ depth: Int = 0, _ visit: (AXUIElement) -> Void) {
    guard depth < 40 else { return }
    visit(element)
    for child in children(element) { traverse(child, depth + 1, visit) }
}

func mainWindow(_ pid: pid_t) -> AXUIElement? {
    let app = AXUIElementCreateApplication(pid)
    return (attribute(app, kAXWindowsAttribute) as? [AXUIElement])?.first
}

func nodes(_ root: AXUIElement) -> [[String: Any]] {
    var rows: [[String: Any]] = []
    traverse(root) { node in
        var row: [String: Any] = [:]
        for (key, name) in [("id", "AXIdentifier"), ("role", kAXRoleAttribute),
                            ("title", kAXTitleAttribute), ("description", kAXDescriptionAttribute),
                            ("value", kAXValueAttribute), ("help", kAXHelpAttribute)] {
            if let value = string(node, name), !value.isEmpty { row[key] = value }
        }
        if let enabled = attribute(node, kAXEnabledAttribute) as? Bool { row["enabled"] = enabled }
        if !row.isEmpty { rows.append(row) }
    }
    return rows
}

func select(_ root: AXUIElement, id: String?, title: String?) -> AXUIElement? {
    var found: AXUIElement?
    traverse(root) { node in
        guard found == nil else { return }
        if let id, string(node, "AXIdentifier") == id { found = node }
        else if let title, string(node, kAXTitleAttribute) == title { found = node }
    }
    return found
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
    guard let root = mainWindow(pid_t(number)) else { return ["ok": false, "error": "WINDOW_NOT_FOUND"] }
    if command == "snapshot" { return ["ok": true, "nodes": nodes(root)] }
    // A confirmation dialog may be exposed outside the window's subtree.
    let appRoot = AXUIElementCreateApplication(pid_t(number))
    guard let node = select(root, id: request["id"] as? String, title: request["title"] as? String)
            ?? select(appRoot, id: request["id"] as? String, title: request["title"] as? String) else {
        return ["ok": false, "error": "ELEMENT_NOT_FOUND"]
    }
    var result: AXError = .failure
    if command == "press" { result = AXUIElementPerformAction(node, kAXPressAction as CFString) }
    if command == "set", let value = request["value"] as? String {
        // TextEditor sometimes puts the identifier on a wrapper, not the AXTextArea.
        var target = node
        if string(node, kAXRoleAttribute) != kAXTextAreaRole {
            traverse(node) { child in if string(child, kAXRoleAttribute) == kAXTextAreaRole { target = child } }
        }
        result = AXUIElementSetAttributeValue(target, kAXValueAttribute as CFString, value as CFString)
    }
    return ["ok": result == .success, "error": "AX_\(result.rawValue)"]
}

while let line = readLine() {
    guard let data = line.data(using: .utf8) else { continue }
    let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    let reply = response(request)
    if let data = try? JSONSerialization.data(withJSONObject: reply, options: [.sortedKeys]),
       let line = String(data: data, encoding: .utf8) { print(line); fflush(stdout) }
}
