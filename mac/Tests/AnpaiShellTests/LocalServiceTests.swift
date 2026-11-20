import Foundation
import Testing
@testable import AnpaiShell

private struct ReadinessTransport: APITransport {
    let botsResponse: String
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = try #require(request.url)
        let body = url.path == "/v1/status"
            ? #"{"service":"anpai","contract_version":"fixture","connectors":[],"plugins":[],"tripped":false}"# : botsResponse
        return (Data(body.utf8), try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)))
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

struct LocalServiceTests {
    @Test func configurationUsesTheSameDataDirectoryAndPort() {
        let home = URL(fileURLWithPath: "/tmp/anpai-test-home", isDirectory: true)
        let resources = home.appendingPathComponent("resources")
        let defaults = LocalServiceConfiguration(environment: [:], home: home, resources: resources)
        #expect(defaults.dataDirectory.path == home.appendingPathComponent("Library/Application Support/Anpai").path)
        #expect(defaults.tokenFile.path == defaults.dataDirectory.appendingPathComponent("run/token").path)
        #expect(defaults.python.path == home.appendingPathComponent(".local/bin/python3.12").path)
        #expect(defaults.endpoint.host == "127.0.0.1")
        #expect(defaults.endpoint.port == 18761)
        let isolated = LocalServiceConfiguration(environment: ["ANPAI_DATA_DIR": "/tmp/anpai-data", "ANPAI_API_PORT": "21555"],
                                                 home: home, resources: resources)
        #expect(isolated.tokenFile.path == "/tmp/anpai-data/run/token")
        #expect(isolated.endpoint.port == 21555)
    }

    @Test func serviceArgumentsPassAnExistingM3Configuration() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let data = root.appendingPathComponent("data")
        let plugin = data.appendingPathComponent("plugins/dingtalk")
        try FileManager.default.createDirectory(at: plugin, withIntermediateDirectories: true)
        let config = LocalServiceConfiguration(environment: ["ANPAI_DATA_DIR": data.path],
                                               home: root, resources: root)
        let launcher = root.appendingPathComponent("service-launch.py")
        let base = [launcher.path, "--data-dir", data.path, "--port", "18761"]
        #expect(config.serviceArguments(launcher: launcher) == base)
        let m3 = plugin.appendingPathComponent("m3.json")
        try Data(#"{"plugin_sources":{"dingtalk":["dingtalk"]},"secrets":["synthetic-secret"]}"#.utf8).write(to: m3)
        #expect(config.serviceArguments(launcher: launcher) == base + ["--m3-config", m3.path])
    }

    @Test @MainActor func readinessChecksBackendEnvelopeDespiteBrokenBot() async throws {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only".utf8).write(to: file)
        defer { try? FileManager.default.removeItem(at: file) }
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        for (response, ready) in [(#"{"items":[{}],"next_after":null}"#, true), ("{}", false)] {
            let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file,
                                       transport: ReadinessTransport(botsResponse: response))
            #expect(await LocalServiceLauncher.backendReady(client) == ready)
        }
    }
    @Test @MainActor func missingInterpreterIsShownAsAStartupError() async {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let config = LocalServiceConfiguration(environment: [:], home: home, resources: home)
        let launcher = LocalServiceLauncher(configuration: config)
        await launcher.start()
        guard case .failed(let message) = launcher.state else {
            Issue.record("缺少解释器时没有显示错误")
            return
        }
        #expect(message.contains("Python 3.12"))
        #expect(message.contains(config.python.path))
        #expect(!FileManager.default.fileExists(atPath: config.dataDirectory.path))
        launcher.stop()
    }
}
