import Foundation
import Testing
@testable import AnpaiShell

/// Create two saved plans locally, then simulate a stale revision on reschedule.
private struct PlanSwitchTransport: APITransport {
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = try #require(request.url)
        let status: Int
        let body: Data
        switch request.httpMethod {
        case "POST":
            var plan = try #require(try JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any])
            plan["revision"] = 1
            body = try JSONSerialization.data(withJSONObject: plan)
            status = 201
        case "PATCH":
            body = Data(#"{"error":{"code":"CONFLICT"}}"#.utf8)
            status = 409
        default:
            throw APIClientError.invalidRequest
        }
        return (body, try #require(HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)))
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.unsupportedURL)
    }
}

@MainActor
struct M4PlanDraftSwitchTests {
    private func withDraft(_ check: (PluginSettingsModel) async throws -> Void) async throws {
        let directory = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp"))
            .appendingPathComponent("plan-switch-" + UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: directory) }
        let fixture = directory.appendingPathComponent("fixture")
        try Data("fixture".utf8).write(to: fixture)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: fixture.path)
        let client = try APIClient(baseURL: #require(URL(string: "http://127.0.0.1:18762")),
                                   tokenFile: fixture, transport: PlanSwitchTransport())
        let model = PluginSettingsModel(client: client)
        for id in ["first", "second"] {
            model.startNewPlan()
            model.updatePlanDraft(id: id, timezone: "UTC")
            await model.savePlan()
        }
        try #require(model.plans.map(\.id) == ["first", "second"])
        model.beginPlanReschedule("first")
        model.updateCustomPlanSchedule("25 9 * * 3")
        try #require(model.hasUnsavedPlanChanges)
        try await check(model)
    }

    @Test func rescheduleAnotherPlanKeepsDraft() async throws {
        try await withDraft { model in
            let draft = try #require(model.planDraft)
            model.beginPlanReschedule("second")
            #expect(model.planDraft == draft)
            #expect(model.planMoreExpanded)
        }
    }

    @Test func newPlanKeepsDraft() async throws {
        try await withDraft { model in
            let draft = try #require(model.planDraft)
            model.startNewPlan()
            #expect(model.planDraft == draft)
            #expect(model.planMoreExpanded)
        }
    }

    @Test func switchAfterConflictKeepsDraftAndMessage() async throws {
        try await withDraft { model in
            let draft = try #require(model.planDraft)
            await model.savePlan()
            try #require(model.planConflict)
            let message = try #require(model.planMessage)
            model.beginPlanReschedule("second")
            #expect(model.planDraft == draft)
            #expect(model.planConflict)
            #expect(model.planMessage == message)
        }
    }

    @Test func stayPreservesConflictAndDiscardOpensRequestedPlan() async throws {
        try await withDraft { model in
            await model.savePlan()
            let draft = try #require(model.planDraft)
            let message = try #require(model.planMessage)
            model.beginPlanReschedule("second")
            try #require(model.showsPlanSwitchAlert)
            model.cancelPlanSwitch()
            #expect(!model.showsPlanSwitchAlert)
            #expect(model.planDraft == draft)
            #expect(model.planMoreExpanded)
            #expect(model.planMessage == message)
            #expect(model.planConflict)

            model.beginPlanReschedule("second")
            model.discardAndSwitchPlan()
            #expect(!model.showsPlanSwitchAlert)
            #expect(model.planDraft?.id == "second")
            #expect(model.planDraft?.mode == .reschedule)
            #expect(model.planDraft?.baseRevision == 1)
            #expect(!model.planMoreExpanded)
            #expect(!model.planConflict)
            #expect(model.planMessage == nil)
            #expect(!model.hasUnsavedPlanChanges)

            model.beginPlanReschedule("first")
            #expect(!model.showsPlanSwitchAlert)
            #expect(model.planDraft?.id == "first")
        }
    }

    @Test func discardOpensNewPlanOnlyAfterConfirmation() async throws {
        try await withDraft { model in
            let draft = try #require(model.planDraft)
            model.startNewPlan()
            try #require(model.showsPlanSwitchAlert)
            model.cancelPlanSwitch()
            #expect(!model.showsPlanSwitchAlert)
            #expect(model.planDraft == draft)

            model.startNewPlan()
            model.discardAndSwitchPlan()
            #expect(!model.showsPlanSwitchAlert)
            #expect(model.planDraft?.mode == .create)
            #expect(model.planDraft?.baseRevision == nil)
            #expect(!model.planMoreExpanded)
        }
    }
}
