import Foundation
import Testing
@testable import AnpaiShell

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
