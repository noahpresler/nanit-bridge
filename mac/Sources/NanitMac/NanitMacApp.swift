import AppKit
import NanitMacCore

@MainActor
final class NanitMacAppDelegate: NSObject, NSApplicationDelegate {
    private var model: MonitorAppModel?
    private var panelController: NotchPanelController?
    private var statusBarController: StatusBarController?
    private var onboardingController: OnboardingWindowController?
    private var updaterController: UpdaterController?

    private static let onboardingCompletedKey = "NanitOnboardingCompleted"

    func applicationDidFinishLaunching(_ notification: Notification) {
        MiaraFonts.registerBundledFonts()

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

        let onboarding = OnboardingWindowController { [weak self] chosenEndpoint, _ in
            guard let self else { return }
            UserDefaults.standard.set(true, forKey: Self.onboardingCompletedKey)
            self.model?.updateEndpoint(chosenEndpoint)
            self.model?.watchLiveNow()
        }
        self.onboardingController = onboarding

        self.statusBarController = StatusBarController(
            model: model,
            updater: updater,
            onOpenSetup: { [weak self] in
                self?.onboardingController?.show(pairingLink: nil)
            }
        )

        model.start()

        // First run on a fresh install without pre-baked bridge config: open Option 1 onboarding.
        if !hasConfiguredBridge && !defaults.bool(forKey: Self.onboardingCompletedKey) {
            onboarding.show(pairingLink: nil)
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        for url in urls {
            if let parsed = PairingLinkParser.parseDeepLink(url) {
                onboardingController?.show(pairingLink: parsed)
                break
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        onboardingController?.close()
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
