import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

private actor PlanFormTransport: APITransport {
    private var requests: [URLRequest] = []

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let url = try #require(request.url)
        var reply = try #require(try JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any])
        reply["revision"] = 1
        reply["last_confirmed_nominal_utc"] = NSNull()
        return (try JSONSerialization.data(withJSONObject: reply),
                try #require(HTTPURLResponse(url: url, statusCode: 201, httpVersion: nil, headerFields: nil)))
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.unsupportedURL)
    }

    func writes() -> [URLRequest] { requests.filter { $0.httpMethod != "GET" } }
}

@MainActor private func planFixture() throws -> (PluginSettingsModel, PlanFormTransport, URL) {
    let directory = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp", isDirectory: true))
        .appendingPathComponent("anpai-plan-test-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                            attributes: [.posixPermissions: 0o700])
    let token = directory.appendingPathComponent("token")
    try Data("synthetic-test-token\n".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let transport = PlanFormTransport()
    let client = try APIClient(baseURL: #require(URL(string: "http://127.0.0.1:18762")),
                               tokenFile: token, transport: transport)
    let model = PluginSettingsModel(client: client)
    model.startNewPlan()
    return (model, transport, directory)
}

@MainActor private func textFields(in view: NSView) -> [NSTextField] {
    var result = (view as? NSTextField).map { [$0] } ?? []
    result.append(contentsOf: view.subviews.flatMap { textFields(in: $0) })
    return result
}

@MainActor private func hostedPlanFields(_ model: PluginSettingsModel) throws -> (NSView, [NSTextField]) {
    _ = NSApplication.shared
    let host = NSHostingView(rootView: PluginSettingsView(model: model))
    host.frame = NSRect(x: 0, y: 0, width: 600, height: 600)
    host.layoutSubtreeIfNeeded()
    let all = textFields(in: host)
    let id = try #require(all.first { $0.placeholderString == "ID" })
    let schedule = try #require(all.first { $0.placeholderString == "五段定时，例如 5 0 * * *" })
    let zone = try #require(all.first { $0.placeholderString == "时区，例如 Asia/Taipei" })
    return (host, [id, schedule, zone])
}

@MainActor private func requestBody(_ transport: PlanFormTransport) async throws -> [String: Any] {
    let request = try #require(await transport.writes().first)
    let data = try #require(request.httpBody)
    return try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
}

@Suite struct PlanFormRegressionTests {
    @MainActor @Test func rejectsUnknownTimezoneBeforeAnyWrite() async throws {
        let (model, transport, directory) = try planFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        model.updatePlanDraft(id: "trial-daily", timezone: "Invalid/Timezone")
        await model.savePlan()
        #expect(model.planDraft?.id == "trial-daily")
        #expect(model.planDraft?.timezone == "Invalid/Timezone")
        #expect((model.planMessage ?? "").contains("时区"))
        #expect((await transport.writes()).isEmpty)
    }

    @MainActor @Test func accessibilityEditsReachSavedRequest() async throws {
        let (model, transport, directory) = try planFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        let (host, fields) = try hostedPlanFields(model)
        withExtendedLifetime(host) {
            fields[0].accessibilitySetValue("trial-daily", forAttribute: .value)
            fields[1].setAccessibilityValue("20 9 * * *")
            fields[2].accessibilitySetValue("Europe/London", forAttribute: .value)
        }
        #expect(model.planDraft?.id == "trial-daily")
        #expect(model.planDraft?.schedule == "20 9 * * *")
        #expect(model.planDraft?.timezone == "Europe/London")
        await model.savePlan()
        let body = try await requestBody(transport)
        #expect(body["id"] as? String == "trial-daily")
        #expect(body["schedule"] as? String == "20 9 * * *")
        #expect(body["timezone"] as? String == "Europe/London")
    }

    @MainActor @Test func textChangeNotificationsReachSavedRequest() async throws {
        let (model, transport, directory) = try planFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        let (host, fields) = try hostedPlanFields(model)
        withExtendedLifetime(host) {
            for (field, value) in zip(fields, ["typed-daily", "15 6 * * *", "America/New_York"]) {
                field.stringValue = value
                field.delegate?.controlTextDidChange?(Notification(name: NSControl.textDidChangeNotification, object: field))
            }
        }
        #expect(model.planDraft?.id == "typed-daily")
        #expect(model.planDraft?.schedule == "15 6 * * *")
        #expect(model.planDraft?.timezone == "America/New_York")
        await model.savePlan()
        let body = try await requestBody(transport)
        #expect(body["id"] as? String == "typed-daily")
        #expect(body["schedule"] as? String == "15 6 * * *")
        #expect(body["timezone"] as? String == "America/New_York")
    }

    @MainActor @Test func childIdentifiersStayDistinctFromSettingsContainer() throws {
        let (model, _, directory) = try planFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        let (host, fields) = try hostedPlanFields(model)
        withExtendedLifetime(host) {
            #expect(fields.map { $0.accessibilityIdentifier() }
                    == ["schedule-id", "schedule-expression", "schedule-timezone"])
            #expect(fields.allSatisfy { $0.accessibilityIdentifier() != "plugin-settings" })
        }
    }

    @MainActor @Test func accessibilityCannotChangeReadOnlyPlan() async throws {
        let (model, transport, directory) = try planFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        model.updatePlanDraft(id: "saved-plan")
        await model.savePlan()
        model.beginPlanEdit("saved-plan")
        let original = try #require(model.planDraft)
        let (host, fields) = try hostedPlanFields(model)
        withExtendedLifetime(host) {
            #expect(fields.allSatisfy { !$0.isEnabled })
            for field in fields { field.setAccessibilityValue("changed") }
        }
        #expect(model.planDraft == original)
        await model.savePlan()
        #expect(await transport.writes().count == 1)
    }
}
