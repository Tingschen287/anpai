import Foundation
import Providers

final class ShellProviderSettings: MultiAccountSettingsRepository, @unchecked Sendable {
    private var accountConfigs: [String: [ProviderAccountConfig]] = [:]
    private var defaultLabels: [String: String] = [:]
    private var enabled: [String: Bool] = [:]
    private var kinds: [String: String] = [:]
    private var cardURLs: [String: String] = [:]
    private var flags: [String: Bool] = [:]
    private var hiddenKeys: [String: Set<String>] = [:]
    private var order: [String] = []
    private var values: [String: String] = [:]
    private var cliPaths: [String: String] = [:]
    private var orders: [String: [String]] = [:]

    func providerOrder() -> [String] { order }
    func setProviderOrder(_ order: [String]) { self.order = order }
    func isOn(_ setting: String, forProvider id: String) -> Bool? { flags["\(id).\(setting)"] }
    func setOn(_ on: Bool, _ setting: String, forProvider id: String) { flags["\(id).\(setting)"] = on }
    func value(_ setting: String, forProvider id: String) -> String? { values["\(id).\(setting)"] }
    func setValue(_ value: String?, _ setting: String, forProvider id: String) { values["\(id).\(setting)"] = value }
    func isEnabled(forProvider id: String) -> Bool { enabled[id] ?? true }
    func isEnabled(forProvider id: String, defaultValue: Bool) -> Bool { enabled[id] ?? defaultValue }
    func setEnabled(_ enabled: Bool, forProvider id: String) { self.enabled[id] = enabled }
    func customCardURL(forProvider id: String) -> String? { cardURLs[id] }
    func setCustomCardURL(_ url: String?, forProvider id: String) { cardURLs[id] = url }
    func dataSourceKind(forProvider id: String) -> String? { kinds[id] }
    func setDataSourceKind(_ kind: String, forProvider id: String) { kinds[id] = kind }
    func cliPath(forProvider id: String) -> String? { cliPaths[id] }
    func setCLIPath(_ path: String?, forProvider id: String) { cliPaths[id] = path }
    func accounts(forProvider id: String) -> [ProviderAccountConfig] { accountConfigs[id] ?? [] }

    func addAccount(_ config: ProviderAccountConfig, forProvider id: String) {
        accountConfigs[id, default: []].removeAll { $0.accountId == config.accountId }
        accountConfigs[id, default: []].append(config)
    }

    func removeAccount(accountId: String, forProvider id: String) {
        accountConfigs[id]?.removeAll { $0.accountId == accountId }
    }

    func updateAccount(_ config: ProviderAccountConfig, forProvider id: String) {
        guard let index = accountConfigs[id]?.firstIndex(where: { $0.accountId == config.accountId }) else { return }
        accountConfigs[id]?[index] = config
    }

    func defaultAccountLabel(forProvider id: String) -> String? { defaultLabels[id] }
    func setDefaultAccountLabel(_ label: String?, forProvider id: String) { defaultLabels[id] = label }
    func accountOrder(forProvider id: String) -> [String] { orders[id] ?? [] }
    func setAccountOrder(_ accountIds: [String], forProvider id: String) { orders[id] = accountIds }
    func hiddenQuotaKeys(forProvider id: String) -> Set<String> { hiddenKeys[id] ?? [] }
    func setHiddenQuotaKeys(_ keys: Set<String>, forProvider id: String) { hiddenKeys[id] = keys }
}
