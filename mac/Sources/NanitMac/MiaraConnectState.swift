import Foundation

/// Whether the bridge this app installed is running without a Miara link, so the menu bar can offer
/// "Connect Miara…". Checked at launch and after setup closes, never on popover open.
@MainActor
public final class MiaraConnectState: ObservableObject {
    public init() {}
    @Published public var canConnect = false

    func refresh() {
        guard BridgeInstaller.isInstalled else { canConnect = false; return }
        Task {
            let m = await AppSetupProcess.first("status")
            canConnect = m.status == "ok" && m.miara == false
        }
    }
}
