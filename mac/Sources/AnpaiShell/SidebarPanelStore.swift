import Foundation
import Observation

/// The API stream applies checkpoints synchronously. Deliver them to the UI in
/// that same order, including reconnect notifications.
private final class PanelMailbox: @unchecked Sendable {
    enum Item: Sendable { case update(APIStream.Update), reconnect }
    private let lock = NSLock()
    private var items: [Item] = []
    func put(_ item: Item) { lock.lock(); items.append(item); lock.unlock() }
    func take() -> [Item] {
        lock.lock(); defer { lock.unlock() }
        let result = items; items.removeAll(); return result
    }
}

/// A single panel that could not be decoded. Limits apply per `(plugin_id,
/// panel_id)`, so the failure stays local to that block.
struct PanelFailure: Equatable, Sendable {
    /// Shown when the supplied title is itself inadmissible.
    static let fixedTitle = "面板"

    let key: PanelKey
    let title: String
    let message: String

    init(key: PanelKey, title: String, error: PluginPanel.ParseError) {
        self.key = key
        // An error card gets no privilege over a normal title: apply the same
        // byte budget and closed-sequence rule, after the bytes the plugin and
        // panel identifiers already spent, before the display cleaner, and
        // fall back to a fixed label when the raw title is inadmissible.
        self.title = PanelDisplayText.acceptsTitle(title, pluginID: key.pluginID, panelID: key.panelID)
            ? PanelDisplayText.display(title) : Self.fixedTitle
        switch error {
        case .invalidData:
            message = "面板内容无效或超出本机上限（每面板最多 \(PluginPanel.maxInputValues) 个数据值、\(PluginPanel.maxInputBytes) 字节）"
        case .invalidPanel:
            message = "面板格式无效"
        case .invalidPluginID:
            message = "插件标识无效"
        }
    }
}

/// One visible right-hand block: either a decoded panel or its local error.
enum SidebarPanelEntry: Identifiable, Equatable {
    case panel(PluginPanel)
    case failure(PanelFailure)

    var id: PanelKey {
        switch self {
        case .panel(let panel): panel.id
        case .failure(let failure): failure.key
        }
    }
}

@MainActor @Observable
final class SidebarPanelStore {
    private let client: APIClient
    let graph: GraphPanelStore
    let actions: PanelActionStore
    private var byKey: [PanelKey: PluginPanel] = [:]
    private var failures: [PanelKey: PanelFailure] = [:]
    private var declared: Set<PanelKey> = []
    private var changedAt: [PanelKey: Int] = [:]
    private var revision = 0
    private var epoch: String?
    private var refreshing = false
    private var refreshAgain = false
    private var refreshTask: Task<Void, Never>?
    private var mailbox: PanelMailbox?
    private var running = false
    private(set) var loading = true
    private(set) var hasError = false

    var panels: [PluginPanel] {
        byKey.values.sorted {
            if $0.id.pluginID != $1.id.pluginID { return $0.id.pluginID < $1.id.pluginID }
            return $0.id.panelID < $1.id.panelID
        }
    }

    /// Decoded panels and local per-panel failures, in panel-key order.
    var entries: [SidebarPanelEntry] {
        let decoded = byKey.values.map(SidebarPanelEntry.panel)
        return (decoded + failures.values.map(SidebarPanelEntry.failure)).sorted {
            if $0.id.pluginID != $1.id.pluginID { return $0.id.pluginID < $1.id.pluginID }
            return $0.id.panelID < $1.id.panelID
        }
    }

    init(client: APIClient, actions: PanelActionStore? = nil) {
        self.client = client
        graph = GraphPanelStore(client: client)
        self.actions = actions ?? PanelActionStore(client: client)
    }

    static func local(actions: PanelActionStore? = nil) -> SidebarPanelStore {
        let configuration = LocalServiceConfiguration(resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL)
        let client = try! APIClient(baseURL: configuration.endpoint, tokenFile: configuration.tokenFile)
        return SidebarPanelStore(client: client, actions: actions)
    }

    /// Snapshot does not contain panels. Read the directory and every declared
    /// right-hand panel; a 404 means that panel has not published data yet.
    func refresh() async {
        if refreshing { refreshAgain = true; return }
        refreshing = true
        defer { refreshing = false }
        repeat {
            refreshAgain = false
            let startedAt = revision, startedEpoch = epoch
            do {
                let (declaredKeys, fetched, failed) = try await readPanels()
                try Task.checkCancellation()
                guard epoch == startedEpoch else { refreshAgain = true; continue }
                declared = declaredKeys
                // Directory membership always wins over a replay, even one received
                // during this read. Versions only resolve content for valid keys.
                for key in Array(byKey.keys) where !declaredKeys.contains(key)
                    || (fetched[key] == nil && (changedAt[key] ?? 0) <= startedAt) {
                    byKey.removeValue(forKey: key)
                    changedAt.removeValue(forKey: key)
                }
                for (key, panel) in fetched where (changedAt[key] ?? 0) <= startedAt { byKey[key] = panel }
                // A panel that fails its own decode keeps its error here and does
                // not disturb any other panel's result. A withdrawn panel drops
                // both its content and its error.
                var nextFailures = failures.filter { declaredKeys.contains($0.key) }
                for key in nextFailures.keys where (changedAt[key] ?? 0) <= startedAt
                    && fetched[key] == nil && failed[key] == nil {
                    nextFailures.removeValue(forKey: key)
                }
                for (key, failure) in failed where (changedAt[key] ?? 0) <= startedAt {
                    byKey.removeValue(forKey: key)
                    nextFailures[key] = failure
                }
                for key in fetched.keys where (changedAt[key] ?? 0) <= startedAt {
                    nextFailures.removeValue(forKey: key)
                }
                failures = nextFailures
                if !declaredKeys.contains(GraphPanelStore.panelKey) { graph.clearAccess() }
                loading = false
                hasError = false
            } catch is CancellationError {
                return
            } catch {
                loading = false
                hasError = true
            }
        } while refreshAgain && !Task.isCancelled
    }

    private func readPanels() async throws -> (Set<PanelKey>, [PanelKey: PluginPanel], [PanelKey: PanelFailure]) {
        var declared: Set<PanelKey> = []
        var result: [PanelKey: PluginPanel] = [:]
        var failed: [PanelKey: PanelFailure] = [:]
        var after = 0
        while true {
            let page = try await client.get(["v1", "plugins"], query: ["after": String(after), "limit": "100"],
                                            as: AnpaiAPI.Page<AnpaiAPI.Plugin>.self)
            for plugin in page.items where plugin.enabled {
                for descriptor in plugin.panels where descriptor.slot == "right" {
                    let key = PanelKey(pluginID: plugin.id, panelID: descriptor.id)
                    guard declared.insert(key).inserted else { throw APIClientError.invalidResponse }
                    let panel: AnpaiAPI.Panel
                    do {
                        panel = try await client.get(["v1", "plugins", plugin.id, "panels", descriptor.id], as: AnpaiAPI.Panel.self)
                    } catch APIClientError.remote(status: 404, code: _) {
                        continue
                    } catch is DecodingError {
                        // One block's body failing to decode is that block's
                        // error; the rest of this round keeps reading.
                        failed[key] = PanelFailure(key: key, title: descriptor.title, error: .invalidData)
                        continue
                    }
                    guard panel.id == descriptor.id, panel.kind == descriptor.kind, panel.slot == descriptor.slot else {
                        failed[key] = PanelFailure(key: key, title: descriptor.title, error: .invalidData)
                        continue
                    }
                    do {
                        let item = try PluginPanel(update: .init(plugin_id: plugin.id, panel: panel))
                        guard result.updateValue(item, forKey: item.id) == nil else { throw APIClientError.invalidResponse }
                    } catch let error as PluginPanel.ParseError {
                        failed[key] = PanelFailure(key: key, title: panel.title, error: error)
                    }
                }
            }
            guard let next = page.next_after else { return (declared, result, failed) }
            guard next > after else { throw APIClientError.invalidResponse }
            after = next
        }
    }

    private func requestRefresh() {
        guard refreshTask == nil else { refreshAgain = true; return }
        refreshTask = Task { [weak self] in
            guard let self else { return }
            await self.refresh()
            self.refreshTask = nil
        }
    }

    private func apply(_ item: PanelMailbox.Item) {
        switch item {
        case .reconnect:
            requestRefresh()
        case .update(.snapshot(let snapshot)):
            if epoch != snapshot.epoch {
                graph.clearAccess()
                epoch = snapshot.epoch
                revision += 1
                byKey.removeAll(); failures.removeAll(); changedAt.removeAll(); declared.removeAll()
            }
            requestRefresh()
        case .update(.skipped):
            requestRefresh()
        case .update(.event(let event)):
            guard case .panel(let update) = event.payload else { return }
            guard epoch == event.epoch else { requestRefresh(); return }
            let key = PanelKey(pluginID: update.plugin_id, panelID: update.panel.id)
            guard declared.contains(key) else { requestRefresh(); return }
            revision += 1
            changedAt[key] = revision
            do {
                let panel = try PluginPanel(update: update)
                byKey[key] = panel
                failures.removeValue(forKey: key)
                if key == GraphPanelStore.panelKey { graph.panelUpdated() }
            } catch let error as PluginPanel.ParseError {
                byKey.removeValue(forKey: key)
                failures[key] = PanelFailure(key: key, title: update.panel.title, error: error)
            } catch {
                requestRefresh()
            }
        }
    }

    func run() async {
        guard !running else { return }
        running = true
        let mailbox = PanelMailbox()
        self.mailbox = mailbox
        defer {
            running = false
            if self.mailbox === mailbox { self.mailbox = nil }
            refreshTask?.cancel(); refreshTask = nil
        }
        let stream = APIStream(client: client)
        let deliver: @Sendable (PanelMailbox.Item) -> Void = { [weak self] item in
            mailbox.put(item)
            Task { @MainActor [weak self] in
                guard let self, self.mailbox === mailbox else { return }
                for item in mailbox.take() { self.apply(item) }
            }
        }
        while !Task.isCancelled {
            do {
                try await stream.run(onConnected: { deliver(.reconnect) }) { update, _ in deliver(.update(update)) }
            } catch is CancellationError {
                return
            } catch {
                hasError = true
                try? await Task.sleep(for: .seconds(1))
            }
        }
    }
}
