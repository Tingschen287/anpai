import Foundation
import Observation

extension SidebarPanelStore {
    /// Refresh the sidebar when the settings model receives new plugin values.
    /// The settings sheet may change while the panel's event stream is quiet.
    func observeSettings(_ settings: PluginSettingsModel) async {
        let (changes, continuation) = AsyncStream<Void>.makeStream(bufferingPolicy: .bufferingNewest(1))
        defer { continuation.finish() }

        func observeNextChange() {
            withObservationTracking {
                _ = settings.plugins
            } onChange: {
                continuation.yield(())
            }
        }

        observeNextChange()
        for await _ in changes {
            guard !Task.isCancelled else { return }
            // Register before awaiting the read, so a second save during a
            // refresh cannot be lost.
            observeNextChange()
            await refresh()
        }
    }
}
