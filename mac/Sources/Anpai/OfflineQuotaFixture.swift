import DataSources
import Foundation
import LiangCore
import LiangSupport
import Providers
import Quotas

/// Screenshot-only inputs. Each custom provider reads a temporary file and a
/// temporary history log; all external connections are replaced with stubs.
/// LiangCore performs the same refresh and history handling as normal launch.
@MainActor
enum OfflineQuotaFixture {
    struct Sample {
        let id: String
        let quotaJSON: String
        let model: String?
    }

    static func makeModel(home: URL, samples: [Sample], now: Date = Date()) -> QuotaModel {
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        var providers: [String: Provider] = [:]
        for sample in samples {
            let quotaFile = home.appendingPathComponent("\(sample.id)-usage.json")
            try? Data(sample.quotaJSON.utf8).write(to: quotaFile, options: .atomic)
            let mapping: Mapping = sample.id == "jwipc"
                ? .script(ScriptMapping(file: jwipcScriptName))
                : .usage(UsageMapping())
            let source = DataSourceDefinition(
                kind: "fixture", label: "Fixture", credential: .environment("ANPAI_FIXTURE_ACCOUNT"),
                fetch: .file(FileCall(path: PathPattern(quotaFile.path))), mapping: mapping)
            let definition = ProviderDefinition(profile: ProviderProfile(id: sample.id, name: sample.id),
                                                dataSources: [source], defaultDataSource: "fixture")
            var history: UsageHistory?
            if let model = sample.model {
                let logFile = home.appendingPathComponent("\(sample.id)-history.jsonl")
                let formatter = ISO8601DateFormatter()
                let days = Array(0...27) + [300]
                let lines = days.map { day -> String in
                    let timestamp = formatter.string(from: now.addingTimeInterval(TimeInterval(-day * 86400) - 600))
                    return #"{"t":"\#(timestamp)","m":"\#(model)","i":1200,"o":340}"#
                }
                try? Data(lines.joined(separator: "\n").utf8).write(to: logFile, options: .atomic)
                let logDefinition = UsageLog.Definition(
                    records: .init(files: logFile.path, at: "$.t", model: "$.m",
                                   tokens: .init(input: "$.i", output: "$.o")), sessionGap: 1800)
                let log = DataSources.makeUsageLog(logDefinition, environment: { _ in nil }, homeDirectory: home,
                                                   now: { now })
                history = UsageHistory(log: log)
            }
            providers[sample.id] = Provider(
                definition: definition, settings: InMemoryProviderSettings(),
                makeDataSource: { source, _ in
                    DataSources.make(source, providerId: definition.id, cliExecutor: NoCLI(), network: NoNetwork(),
                                     makeTransport: { _, _, _, _ in NoTransport() }, security: { _ in (1, "") },
                                     scripts: { file in file == jwipcScriptName ? jwipcScript : nil },
                                     environment: { $0 == "ANPAI_FIXTURE_ACCOUNT" ? "fixture-account" : nil },
                                     homeDirectory: home, now: { now })
                }, usageHistory: history, isExecutable: { _ in false }, locate: { _ in nil })
        }
        return QuotaModel(providers: providers, sourceIDs: QuotaModel.lineup + QuotaModel.archive,
                          snapshots: .init(url: nil), now: { now })
    }

    static func screenshotSamples() -> [Sample] {
        func quota(_ percent: Int) -> String {
            #"{"quotas":[{"type":"session","percentRemaining":\#(percent)}]}"#
        }
        return [
            Sample(id: "grok", quotaJSON: quota(40), model: "grok-4"),
            Sample(id: "kimi", quotaJSON: quota(14), model: "kimi-k2"),
            Sample(id: "antigravity", quotaJSON: quota(80), model: "gemini-3-pro"),
            Sample(id: "opencode-go", quotaJSON: #"{"quotas":[]}"#, model: "glm-4.7"),
            Sample(id: "jwipc", quotaJSON: #"{"remaining":430,"cap":500}"#, model: nil),
            Sample(id: "grok-team", quotaJSON: quota(70), model: nil),
            Sample(id: "minimax", quotaJSON: quota(44), model: nil),
            Sample(id: "zai", quotaJSON: quota(23), model: nil),
            Sample(id: "deepseek", quotaJSON: quota(100), model: nil),
        ]
    }
}

private let jwipcScriptName = "fixture-jwipc"

private let jwipcScript = """
function read(response, context) {
    const body = response.json || {};
    if (typeof body.remaining !== 'number' || !(body.cap > 0)) return {quotas: []};
    return {
        quotas: [{
            type: 'model',
            name: body.name || '员工周限额',
            group: 'jwipc-subscription:' + (body.subscription || 101),
            resetsAt: body.resetsAt || (context.now + 86400),
            windowSeconds: 7 * 86400,
            resetText: '重置',
            left: {money: body.remaining, of: body.cap, currency: 'CNY'}
        }]
    };
}
"""

private struct NoNetwork: NetworkClient {
    func request(_ request: URLRequest) async throws -> (Data, URLResponse) {
        throw URLError(.notConnectedToInternet)
    }
}

private struct NoCLI: CLIExecutor {
    func locate(_ binary: String) -> String? { nil }
    func execute(binary: String, args: [String], input: String?, timeout: TimeInterval,
                 workingDirectory: URL?, autoResponses: [String: String]) async throws -> CLIResult {
        throw UsageError.noData
    }
}

private struct NoTransport: RPCTransport {
    func send(_ data: Data) throws { throw UsageError.noData }
    func receive() async throws -> Data { throw UsageError.noData }
    func close() {}
}
