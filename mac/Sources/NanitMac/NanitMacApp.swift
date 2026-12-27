import AppKit
import Combine
import NanitMacCore

@MainActor
final class NanitMacAppDelegate: NSObject, NSApplicationDelegate {
    private var model: MonitorAppModel?
    private var panelController: NotchPanelController?
    private var statusBarController: StatusBarController?
    private var setupController: SetupIslandController?
    private let miaraConnect = MiaraConnectState()
    private var updaterController: UpdaterController?
    private let bridgeUpdater = BridgeUpdater()
    private var statusWatch: AnyCancellable?
    private var askedAboutBridge = false

    private static let onboardingCompletedKey = "NanitOnboardingCompleted"

    func applicationDidFinishLaunching(_ notification: Notification) {
        #if DEBUG
        if ProcessInfo.processInfo.environment["NANITMAC_DISCOVERY_TEST"] == "1" {
            Task { _ = await PreviewRenderer.runDiscoveryTestIfRequested(); NSApp.terminate(nil) }
            return
        }
        if ProcessInfo.processInfo.environment["NANITMAC_UPDATE_TEST"] != nil {
            Task { await PreviewRenderer.runUpdateTest(); NSApp.terminate(nil) }
            return
        }
        if PreviewRenderer.runIfRequested() {
            NSApp.terminate(nil)
            return
        }
        #endif
        MiaraFonts.registerBundledFonts()
        installEditMenu()

        let updater = UpdaterController()
        self.updaterController = updater

        let env = ProcessInfo.processInfo.environment
        let defaults = UserDefaults.standard
        let info = Bundle.main.infoDictionary ?? [:]

        let hasConfiguredBridge =
            (env["NANIT_BRIDGE_URL"]?.isEmpty == false)
            || (defaults.string(forKey: "NanitBridgeURL")?.isEmpty == false)
            || ((info["NanitBridgeURL"] as? String)?.isEmpty == false)

        let urlStr: String
        if let envURL = env["NANIT_BRIDGE_URL"], !envURL.isEmpty {
            urlStr = envURL
        } else if let savedURL = defaults.string(forKey: "NanitBridgeURL"), !savedURL.isEmpty {
            urlStr = savedURL
        } else if let plistURL = info["NanitBridgeURL"] as? String, !plistURL.isEmpty {
            urlStr = plistURL
        } else {
            let port = Int(env["NANIT_LOCAL_PORT"] ?? "") ?? 18492
            urlStr = "http://127.0.0.1:\(port)"
        }

        let fallbackRaw: String =
            defaults.string(forKey: "NanitBridgeFallbacks")
            ?? (info["NanitBridgeFallbacks"] as? String)
            ?? ""
        let fallbacks = fallbackRaw
            .split(separator: ",")
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }

        let token: String? =
            env["NANIT_LOCAL_TOKEN"]
            ?? defaults.string(forKey: "NanitBridgeToken")
            ?? (info["NanitBridgeToken"] as? String)

        let endpoint = BridgeEndpointConfig(
            baseURLString: urlStr,
            fallbackURLStrings: fallbacks,
            token: token
        )
        let model = MonitorAppModel(endpoint: endpoint)
        self.model = model
        self.panelController = NotchPanelController(model: model)

        let setup = SetupIslandController(monitor: model, updater: bridgeUpdater) { [weak self] result in
            guard let self, let model = self.model else { return }
            UserDefaults.standard.set(true, forKey: Self.onboardingCompletedKey)
            model.updateEndpoint(result.bridge.endpoint)
            model.updatePreferences(result.preferences)
            if result.saveCurrentNetworkAsHome {
                model.useCurrentNetworkAsHome()
            }
        }
        self.setupController = setup
        setup.onDismiss = { [weak self] in self?.miaraConnect.refresh() }
        miaraConnect.refresh()

        self.statusBarController = StatusBarController(
            model: model,
            updater: updater,
            onOpenSetup: { [weak self] in
                self?.setupController?.show(firstRun: false)
            },
            miaraConnect: miaraConnect,
            onConnectMiara: { [weak self] in
                self?.setupController?.show(firstRun: false, connectMiara: true)
            }
        )

        statusWatch = model.$lastStatus
            .compactMap { $0 }
            .receive(on: RunLoop.main)
            .sink { [weak self] status in self?.considerBridgeUpdate(status) }

        model.start()

        if AppMover.renameOldInstallIfNeeded() { return }
        AppMover.ejectVolumeIfAsked()
        if !AppMover.needsMove {
            AppMover.removeOldNamedCopy()
            LoginItemController.repairIfNeeded()
        }
        // Opened straight from the disk image: move to Applications before anything else.
        if AppMover.needsMove {
            setup.show(firstRun: true, moveFirst: true)
            return
        }

        // First run: setup opens as a larger island in the notch, then shows how it works.
        if !hasConfiguredBridge && !defaults.bool(forKey: Self.onboardingCompletedKey) {
            setup.show(firstRun: true)
        }
    }

    /// After this app updates, the bridge may be behind: ask once per launch, between naps.
    private func considerBridgeUpdate(_ status: BridgeStatusResponse) {
        guard let model, let setup = setupController, !setup.isShowing, !bridgeUpdater.isBusy,
              UserDefaults.standard.bool(forKey: Self.onboardingCompletedKey)
                || UserDefaults.standard.string(forKey: "NanitBridgeURL")?.isEmpty == false
        else { return }
        let endpoint = BridgeEndpointConfig(
            baseURLString: model.activeBaseURLString,
            fallbackURLStrings: [model.endpoint.baseURLString] + model.endpoint.fallbackURLStrings,
            token: model.endpoint.token
        )
        let bridge = DiscoveredBridge(
            endpoint: endpoint,
            hostName: status.hostName ?? endpoint.baseHTTPURL.host ?? "the other computer",
            isLocalMac: endpoint.baseHTTPURL.host == "127.0.0.1",
            status: status,
            requiresToken: false
        )
        guard !status.babies.isEmpty else { return }  // just started: it doesn't know yet who is asleep
        let plan = BridgeUpdater.plan(for: bridge)
        if plan == .installHere, BridgeUpdater.isWaiting {
            bridgeUpdater.start(bridge)  // they already said yes, then the app quit during the nap
            return
        }
        guard plan != .none, !askedAboutBridge, !BridgeUpdater.declined, status.sleepingBaby == nil,
              !model.state.shouldShowMonitor else { return }
        askedAboutBridge = true
        setup.show(firstRun: false, updateFor: bridge)
    }

    /// A menu-bar-only app has no menu bar of its own, and macOS sends ⌘V, ⌘C, ⌘X, ⌘A and ⌘Z
    /// through the Edit menu. Without one, paste does nothing in the setup fields.
    private func installEditMenu() {
        let main = NSMenu()
        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)
        NSApp.mainMenu = main
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        for url in urls {
            if let parsed = PairingLinkParser.parseDeepLink(url) {
                let firstRun = !UserDefaults.standard.bool(forKey: Self.onboardingCompletedKey)
                setupController?.show(firstRun: firstRun, pairingLink: parsed)
                break
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        setupController?.close(animated: false)
        model?.stop()
    }
}

@main
struct NanitMacMain {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let delegate = NanitMacAppDelegate()
        app.delegate = delegate
        app.run()
    }
}
