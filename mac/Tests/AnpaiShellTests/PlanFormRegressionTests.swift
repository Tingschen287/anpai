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
    if model.planDraft?.mode != .edit { model.updatePlanSchedule(frequency: .custom) }
    _ = NSApplication.shared
    let host = NSHostingView(rootView: PluginSettingsView(model: model))
    host.frame = NSRect(x: 0, y: 0, width: 600, height: 600)
    host.layoutSubtreeIfNeeded()
    let all = textFields(in: host)
    let schedule = try #require(all.first { $0.placeholderString == "要写五段，例如 0 8 * * *" })
    return (host, [schedule])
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
        model.updatePlanDraft(id: "trial-daily", timezone: "Europe/London")
        let (host, fields) = try hostedPlanFields(model)
        withExtendedLifetime(host) {
            fields[0].setAccessibilityValue("20 9 * * *")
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
        model.updatePlanDraft(id: "typed-daily", timezone: "America/New_York")
        let (host, fields) = try hostedPlanFields(model)
        withExtendedLifetime(host) {
            for field in fields {
                field.stringValue = "15 6 * * *"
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
            #expect(fields.map { $0.accessibilityIdentifier() } == ["schedule-expression"])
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

    @MainActor @Test func timeControlsGenerateExpressionsAndKeepRescheduleIdentity() async throws {
        let (model, transport, directory) = try planFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        model.updatePlanDraft(id: "weekly-probe")
        let time = try #require(Calendar.current.date(from: DateComponents(hour: 9, minute: 20)))
        model.updatePlanSchedule(frequency: .weekly, weekday: 3, time: time)
        #expect(model.planDraft?.schedule == "20 9 * * 3")
        #expect(model.planDraft?.timezone == TimeZone.current.identifier)
        await model.savePlan()
        let body = try await requestBody(transport)
        #expect(body["schedule"] as? String == "20 9 * * 3")

        model.beginPlanReschedule("weekly-probe")
        #expect(model.planDraft?.id == "weekly-probe")
        #expect(model.planDraft?.kind == "daily")
        #expect(model.planDraft?.baseRevision == 1)
        model.updatePlanSchedule(frequency: .daily, time: time)
        #expect(model.planDraft?.schedule == "20 9 * * *")
        #expect(model.planDraft?.timezone == TimeZone.current.identifier)
    }

    @MainActor @Test func validationErrorsHaveTheirOwnField() async throws {
        let (model, transport, directory) = try planFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        model.updatePlanDraft(schedule: "not a schedule")
        await model.savePlan()
        #expect(model.planValidationIssue == .schedule)
        #expect(model.planMessage == "要写五段，例如 0 8 * * *")
        model.updatePlanDraft(schedule: "5 0 * * *", timezone: "Invalid/Timezone")
        await model.savePlan()
        #expect(model.planValidationIssue == .timezone)
        model.updatePlanDraft(id: "bad id")
        await model.savePlan()
        #expect(model.planValidationIssue == .id)
        #expect(model.planMessage == "计划 ID 只能包含字母、数字、点、下划线和连字符")
        #expect(await transport.writes().isEmpty)
    }

    @Test func scheduleAndPermissionPresentationUsesFinalCopy() {
        #expect(SchedulePlanPresentation.kind("daily") == "日常事件")
        #expect(SchedulePlanPresentation.kind("weekly") == "复盘")
        #expect(SchedulePlanPresentation.kind("health") == "检查工作空间")
        #expect(SchedulePlanPresentation.kind("pull") == "补拉事件")
        #expect(SchedulePlanPresentation.schedule("20 9 * * *") == "每天 09:20")
        #expect(SchedulePlanPresentation.schedule("20 9 * * 3") == "每周三 09:20")
        #expect(PluginPermissionDisplay.name("events.emit") == "发事件")
        #expect(PluginPermissionDisplay.toggleHelp("panels.update", granted: false) == "允许它更新面板")
        #expect(PluginPermissionDisplay.toggleHelp("panels.update", granted: true) == "不再允许它更新面板")
    }

    @Test func serviceErrorsKeepTechnicalDetailsAfterTheReason() {
        #expect(PluginServiceErrorText.action(APIClientError.remote(status: 422, code: "INVALID_REQUEST"))
                == "没成功：提交的内容不对（HTTP 422 · INVALID_REQUEST）")
        #expect(PanelActionFailure(APIClientError.remote(status: 403, code: "FORBIDDEN")).message
                == "没成功：没被允许（HTTP 403 · FORBIDDEN）")
        #expect(PluginServiceErrorText.reason(status: 409, code: "OTHER") == "和现在的状态对不上")
        #expect(PluginServiceErrorText.reason(status: 499, code: "OTHER") == "出了点问题，暂时没法判断原因")
    }
}
