import Foundation
import Testing
@testable import AnpaiShell

private func titlePanel(_ title: String, key: PanelKey) throws -> PluginPanel {
    let json: [String: Any] = [
        "plugin_id": key.pluginID,
        "panel": ["id": key.panelID, "title": title, "slot": "right", "kind": "markdown",
                  "data": ["text": "fixture"]],
    ]
    let data = try JSONSerialization.data(withJSONObject: json)
    return try PluginPanel(update: JSONDecoder().decode(AnpaiAPI.PanelUpdate.self, from: data))
}

@Suite(.serialized)
struct M4PanelTitleValidationTests {
    @Test func normalAndFailureTitlesFollowSameRules() throws {
        let key = PanelKey(pluginID: "panel_a", panelID: "bulk")
        for title in ["", String(repeating: "a", count: 262_140), "bad\u{1b}]0;unterminated"] {
            let parsed = try? titlePanel(title, key: key)
            let failure = PanelFailure(key: key, title: title, error: .invalidData)
            #expect(parsed == nil)
            #expect(failure.title == PanelFailure.fixedTitle)
        }
        let valid = "Title \u{1b}]0;hidden\u{7} token=synthetic"
        let panel = try titlePanel(valid, key: key)
        let failure = PanelFailure(key: key, title: valid, error: .invalidData)
        #expect(panel.title == failure.title)
        #expect(panel.title.contains("[REDACTED]"))
        #expect(!panel.title.contains("hidden"))
    }

    @Test func arbitraryResultTextRejectsUnboundedOrUnclosedInput() {
        let unclosed = PanelDisplayText.display("safe \u{1b}]0;hidden payload")
        #expect(!unclosed.contains("hidden payload"))
        let tooLarge = String(repeating: "A", count: PluginPanel.maxInputBytes + 1)
        let rejected = PanelDisplayText.display(tooLarge)
        #expect(!rejected.contains(String(repeating: "A", count: 100)))
        #expect(rejected.unicodeScalars.count <= PluginPanel.maxFieldScalars)
        // The byte budget is not a Unicode scalar budget.
        let multibyte = String(repeating: "界", count: PluginPanel.maxInputBytes / 3 + 1)
        let rejectedMultibyte = PanelDisplayText.display(multibyte)
        #expect(!rejectedMultibyte.contains(String(repeating: "界", count: 100)))
    }
}
