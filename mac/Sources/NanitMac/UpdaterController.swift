import Foundation
import ServiceManagement
import Sparkle

/// Wraps Sparkle 2 automatic updates; cleanly no-ops during local `swift run` builds
/// when `SUFeedURL` is not configured in Info.plist.
@MainActor
public final class UpdaterController: ObservableObject {
    @Published public private(set) var canCheckForUpdates: Bool = false
    public let isConfigured: Bool
    private var controller: SPUStandardUpdaterController?

    public init() {
        let feedURL = Bundle.main.infoDictionary?["SUFeedURL"] as? String
        if let feedURL, !feedURL.isEmpty {
            self.isConfigured = true
            let ctrl = SPUStandardUpdaterController(
                startingUpdater: true,
                updaterDelegate: nil,
                userDriverDelegate: nil
            )
            self.controller = ctrl
            self.canCheckForUpdates = ctrl.updater.canCheckForUpdates
        } else {
            self.isConfigured = false
            self.controller = nil
            self.canCheckForUpdates = false
        }
    }

    public func checkForUpdates() {
        controller?.checkForUpdates(nil)
    }
}

/// Manages macOS Login Item registration via native `SMAppService.mainApp`.
@MainActor
public enum LoginItemController {
    public static var isEnabled: Bool {
        SMAppService.mainApp.status == .enabled
    }

    @discardableResult
    public static func setEnabled(_ enabled: Bool) -> Bool {
        do {
            if enabled {
                if SMAppService.mainApp.status != .enabled {
                    try SMAppService.mainApp.register()
                }
            } else {
                if SMAppService.mainApp.status == .enabled {
                    try SMAppService.mainApp.unregister()
                }
            }
            return true
        } catch {
            return false
        }
    }
}
