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
/// Opens Nanit Notch at login (SMAppService.mainApp). The parent's choice is remembered so a
/// login item macOS dropped (after a rename or move) is put back at launch.
public enum LoginItemController {
    private static let choiceKey = "NanitStartAtLogin"

    public static var isEnabled: Bool {
        SMAppService.mainApp.status == .enabled
    }

    /// macOS registered it but wants the parent's OK in System Settings › Login Items.
    public static var needsApproval: Bool {
        SMAppService.mainApp.status == .requiresApproval
    }

    /// What the parent chose, whether or not macOS has approved it yet.
    public static var isChosen: Bool {
        UserDefaults.standard.object(forKey: choiceKey) as? Bool ?? isEnabled
    }

    @discardableResult
    public static func setEnabled(_ enabled: Bool) -> Bool {
        UserDefaults.standard.set(enabled, forKey: choiceKey)
        do {
            if enabled {
                if SMAppService.mainApp.status != .enabled {
                    try SMAppService.mainApp.register()
                }
            } else if SMAppService.mainApp.status != .notRegistered {
                try SMAppService.mainApp.unregister()
            }
            return true
        } catch {
            return false
        }
    }

    /// At launch: if the parent chose "open at login" but macOS lost the item, register it again.
    public static func repairIfNeeded() {
        guard UserDefaults.standard.object(forKey: choiceKey) as? Bool == true,
              SMAppService.mainApp.status == .notRegistered else { return }
        try? SMAppService.mainApp.register()
    }

    public static func openSystemSettings() {
        SMAppService.openSystemSettingsLoginItems()
    }
}
