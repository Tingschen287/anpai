import DataSources
import Foundation
import Providers

/// 外壳到量 provider 的唯一门。`LiveQuotaModel` 只经这里拿来源：真实实现
/// 就是内嵌的量模块——照量 App 自己的组法（`ProviderFactory.make(id,
/// settings:)`）构造全部内建来源，包括读钥匙串（服务名 `Liang Coding Plan`）
/// 的那些；方案 C 之后只有这一处按量 App 相同的规则读钥匙串，外壳其他代码
/// 不碰钥匙串。测试与截图把替身放这里（不读真实钥匙串）。
@MainActor
public protocol ProviderBuilding: AnyObject {
    /// The ids in `ids` this builder is willing to read, in their original order.
    func readableIDs(from ids: [String]) -> [String]
    /// A provider for a readable id; `nil` for anything refused.
    func make(_ id: String) -> Provider?
}

/// 内嵌的量模块：量 App 的构造路径原样搬来——同一份定义、同一个工厂、
/// 无凭据库（`setting` 查找自然找不到 key，与量菜单栏 App 一致），钥匙串
/// 按量定义里的服务名读取。不在这里做任何外壳自己的取舍。
@MainActor
public final class LiangProviderBuilder: ProviderBuilding {
    private let settings = ShellProviderSettings()

    public init() {}

    public func readableIDs(from ids: [String]) -> [String] {
        ids.filter { ProviderFactory.definition(forLineupId: $0) != nil }
    }

    public func make(_ id: String) -> Provider? {
        guard let definition = ProviderFactory.definition(forLineupId: id) else { return nil }
        return try? ProviderFactory.make(definition, settings: settings)
    }
}

/// 额度截图（`ANPAI_RENDER_QUOTA`）的替身：与量 App 同一条构造路径
/// （`ProviderFactory.make`），只是数据全部来自临时目录——本地 JSON 文
/// 件当接口（无网络）、环境变量当钥匙（不读真实钥匙串）、本地 JSONL
/// 当历史。额度和历史因此都走真的读取与映射代码，截图是真实渲染路径
/// 的产物，不是画上去的数字。
@MainActor
public final class OfflineProviderBuilder: ProviderBuilding {
    public struct Sample {
        var id: String
        var name: String
        /// usage 输出格式的接口文件内容（`{"quotas":[…],"costUsage":…}`）。
        var quotaJSON: String
        /// 是否给这个来源配历史（JSONL 路径相对 `home`）。
        var history: History?
        /// 额度条之上的套餐徽标，写在接口文件里。
        var tier: String?

        public struct History {
            var records: [String]
        }

        public init(id: String, name: String, quotaJSON: String, history: History? = nil, tier: String? = nil) {
            self.id = id
            self.name = name
            self.quotaJSON = quotaJSON
            self.history = history
            self.tier = tier
        }
    }

    private let settings = ShellProviderSettings()
    private let environment: @Sendable (String) -> String?
    private let samples: [String: Sample]
    /// 每个来源的接口文件，按 id。
    private let quotaFiles: [String: String]
    /// 每个来源的历史定义，按 id。
    private let histories: [String: UsageHistory]

    /// 把样例写进 `home` 下的临时文件并构造全部 provider。钥匙统一是
    /// `ANPAI_RENDER_TOKEN` 环境变量（有值 = 有账号），归属指纹按量同一
    /// 函数算，keep 键因此与真实账号同构。
    public init(home: URL, samples: [Sample]) {
        var made: [String: Sample] = [:]
        var quotaFiles: [String: String] = [:]
        var histories: [String: UsageHistory] = [:]
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        for sample in samples {
            made[sample.id] = sample
            let file = home.appendingPathComponent("\(sample.id)-usage.json")
            try? Data(sample.quotaJSON.utf8).write(to: file, options: .atomic)
            quotaFiles[sample.id] = file.path
            if let history = sample.history {
                let logFile = home.appendingPathComponent("\(sample.id)-history.jsonl")
                try? Data(history.records.joined(separator: "\n").utf8).write(to: logFile, options: .atomic)
                let definition = UsageLog.Definition(
                    records: UsageLog.Records(files: logFile.path, at: "$.t", model: "$.m",
                                              tokens: UsageLog.Tokens(input: "$.i", output: "$.o")),
                    sessionGap: 1800)
                histories[sample.id] = UsageHistory(log: DataSources.makeUsageLog(definition, environment: { _ in nil },
                                                                                  homeDirectory: home))
            }
        }
        self.samples = made
        self.quotaFiles = quotaFiles
        self.histories = histories
        environment = { name in name == "ANPAI_RENDER_TOKEN" ? "anpai-render-account" : nil }
    }

    public func readableIDs(from ids: [String]) -> [String] {
        ids.filter { samples[$0] != nil }
    }

    public func make(_ id: String) -> Provider? {
        guard let sample = samples[id], let path = quotaFiles[id] else { return nil }
        let source = DataSourceDefinition(
            kind: "api",
            label: "Fixture",
            summary: nil,
            credential: .environment("ANPAI_RENDER_TOKEN"),
            fetch: .file(FileCall(path: PathPattern(path))),
            mapping: .usage(UsageMapping())
        )
        let definition = ProviderDefinition(
            profile: ProviderProfile(id: sample.id, name: sample.name),
            dataSources: [source],
            defaultDataSource: "api"
        )
        return try? ProviderFactory.make(definition, settings: settings, usageHistory: histories[id],
                                         environment: environment)
    }

    /// 截图样例：与 `QuotaSnapshotFixture` 同一套故事——grok 40%（超时过
    /// 时）、kimi 14%（CNY）、antigravity 80%、OpenCode 用 jwipc 的员工周
    /// 限额 86%、四个团队来源；claude 与 codex 无来源（未配置）。有历史
    /// 记录的来源卡片与看板才有数：grok／kimi／antigravity／OpenCode 的
    /// 近 30 天与近一年都配了记录。
    public static func screenshotSamples(now: Date = Date()) -> [Sample] {
        let formatter = ISO8601DateFormatter()
        func entry(_ daysAgo: Int, model: String = "grok-4", input: Int = 1200, output: Int = 340) -> String {
            let date = now.addingTimeInterval(TimeInterval(-daysAgo * 86400) - 600)
            return #"{"t":"\#(formatter.string(from: date))","m":"\#(model)","i":\#(input),"o":\#(output)}"#
        }
        func history(_ model: String) -> Sample.History {
            // 今天几条、本周每天、300 天前各一条：卡片（今天/30 天）与看板
            // （近一年）都有非零历史。
            var records = (0..<3).map { entry($0 == 0 ? 0 : $0, model: model) }
            records += (1...27).map { entry($0, model: model) }
            records += [entry(300, model: model)]
            return Sample.History(records: records)
        }
        func quota(_ type: String, _ percent: Double) -> String {
            #"{"type":"\#(type)","percentRemaining":\#(percent)}"#
        }
        return [
            Sample(id: "grok", name: "Grok",
                   quotaJSON: #"{"quotas":[\#(quota("weekly", 40))]}"#, history: history("grok-4")),
            Sample(id: "kimi", name: "Kimi",
                   quotaJSON: #"{"quotas":[\#(quota("session", 14))]}"#, history: history("kimi-k2")),
            Sample(id: "antigravity", name: "Antigravity",
                   quotaJSON: #"{"quotas":[\#(quota("session", 80))]}"#, history: history("gemini-3-pro")),
            Sample(id: "opencode-go", name: "OpenCode Go",
                   quotaJSON: #"{"quotas":[]}"#, history: history("glm-4.7")),
            Sample(id: "jwipc", name: "JWIPC",
                   quotaJSON: #"{"quotas":[{"type":"weekly","percentRemaining":86,"dollarRemaining":430.66}]}"#),
            Sample(id: "grok-team", name: "Grok Team",
                   quotaJSON: #"{"quotas":[\#(quota("session", 70))]}"#),
            Sample(id: "minimax", name: "MiniMax",
                   quotaJSON: #"{"quotas":[\#(quota("session", 44))]}"#),
            Sample(id: "zai", name: "Zai",
                   quotaJSON: #"{"quotas":[\#(quota("session", 23))]}"#),
            Sample(id: "deepseek", name: "DeepSeek",
                   quotaJSON: #"{"quotas":[{"type":"余额","percentRemaining":100,"dollarRemaining":38.2}]}"#),
        ]
    }
}
