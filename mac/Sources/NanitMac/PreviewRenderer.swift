#if DEBUG
import AppKit
import NanitMacCore
import SwiftUI

/// `NANITMAC_RENDER_DIR=/path swift run NanitMac` writes PNGs of every setup island step and
/// the menu bar popover states, then quits. Synthetic demo data only ("Maya" is not a real child).
@MainActor
enum PreviewRenderer {
    /// `NANITMAC_DISCOVERY_TEST=1` runs one setup scan, prints what it found and the step it lands on.
    static func runDiscoveryTestIfRequested() async -> Bool {
        guard ProcessInfo.processInfo.environment["NANITMAC_DISCOVERY_TEST"] == "1" else { return false }
        print("tailscale peers:", TailscalePeers.online().map { "\($0.name) \($0.ipv4)" })
        let d = BridgeDiscovery()
        let m = SetupIslandModel(discovery: d, preferences: .defaults, showsTour: true)
        let t0 = Date()
        m.startScan()
        while Date().timeIntervalSince(t0) < 8 {
            if case .finding = m.step {} else { break }
            try? await Task.sleep(for: .milliseconds(100))
        }
        print(String(format: "after %.1fs step:", Date().timeIntervalSince(t0)), m.step)
        for b in d.bridges { print("found:", b.hostName, b.endpoint.baseURLString, "token needed:", b.requiresToken) }
        return true
    }

    static func runIfRequested() -> Bool {
        guard let dir = ProcessInfo.processInfo.environment["NANITMAC_RENDER_DIR"], !dir.isEmpty else { return false }
        let out = URL(fileURLWithPath: dir)
        try? FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        MiaraFonts.registerBundledFonts()

        let baby = BabyMonitorStatus(
            babyUID: "demo", name: "Maya", asleep: true, napActive: true,
            sleepStartedAt: Date().addingTimeInterval(-42 * 60), roomTempC: 21.4, humidity: 46
        )
        let lan = DiscoveredBridge(
            endpoint: BridgeEndpointConfig(baseURLString: "http://192.168.1.20:18492"),
            hostName: "Mac mini", isLocalMac: false,
            status: BridgeStatusResponse(ok: true, hostName: "Mac mini", babies: [baby]),
            requiresToken: false
        )
        let remote = DiscoveredBridge(
            endpoint: BridgeEndpointConfig(baseURLString: "http://100.90.12.4:18492"),
            hostName: "Mac mini", isLocalMac: false,
            status: BridgeStatusResponse(ok: true, hostName: "Mac mini", babies: [baby]),
            requiresToken: false
        )
        let other = DiscoveredBridge(
            endpoint: BridgeEndpointConfig(baseURLString: "http://192.168.1.31:18492"),
            hostName: "Studio", isLocalMac: false,
            status: BridgeStatusResponse(ok: true, hostName: "Studio", babies: [
                BabyMonitorStatus(babyUID: "demo2", name: "Theo", asleep: false, napActive: false),
            ]),
            requiresToken: false
        )

        let steps: [(String, SetupStep, (SetupIslandModel) -> Void)] = [
            ("1-finding", .finding, { _ in }),
            ("2-connect-empty", .connect(error: nil, needsToken: false), { _ in }),
            ("3-connect-error", .connect(error: "No bridge answered at 100.90.12.4.", needsToken: false), { $0.address = "http://100.90.12.4:18492" }),
            ("4-connect-token", .connect(error: "Token not accepted. Run bridge.py pair on Mac mini.", needsToken: true), { $0.address = "http://100.90.12.4:18492" }),
            ("5-local-network-off", .localNetworkBlocked, { _ in }),
            ("6-picker", .picker([lan, other]), { $0.selectedBridgeID = lan.id }),
            ("7-preferences-defaults", .preferences(lan), { _ in }),
            ("8-preferences-remote", .preferences(remote), { _ in }),
            ("9-preferences-stay-muted", .preferences(lan), { $0.cryBehavior = .stayMuted; $0.onlyOnHomeWiFi = false }),
            ("10-tour-1", .tour(page: 0, bridge: lan), { _ in }),
            ("11-tour-2", .tour(page: 1, bridge: lan), { _ in }),
            ("12-tour-3", .tour(page: 2, bridge: lan), { _ in }),
            ("13-move", .moveToApplications(error: nil), { _ in }),
            ("14-move-error", .moveToApplications(error: "Move cancelled. Nothing was changed."), { _ in }),
            ("15-found-token", .connect(error: nil, needsToken: true), { $0.tokenHost = "Noah’s Mac Mini"; $0.address = "http://100.90.12.4:18492" }),
        ]
        for notch in [true, false] {
            for (name, step, configure) in steps {
                let m = SetupIslandModel(discovery: BridgeDiscovery(), preferences: .defaults, showsTour: true)
                m.step = step
                configure(m)
                let view = SetupIslandView(model: m, notchHeight: 32, hasHardwareNotch: notch)
                    .frame(width: SetupIslandView.width + 40)
                    .padding(.bottom, 30)
                    .background(Color(white: 0.55))
                write(view, to: out.appendingPathComponent("setup-\(notch ? "notch" : "external")-\(name).png"))
                if !notch && name != "7-preferences-defaults" { continue }
            }
        }

        // Menu bar popover states.
        let updater = UpdaterController()
        func popover(_ name: String, _ build: (inout MonitorStateMachine) -> Void, prefs: MonitorPreferences = .defaults) {
            let model = MonitorAppModel(endpoint: BridgeEndpointConfig(baseURLString: "http://127.0.0.1:1"))
            model.updatePreferences(prefs)
            var sm = MonitorStateMachine()
            sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [baby]), now: Date())
            build(&sm)
            model.debugSetState(sm)
            let view = MenuBarPopoverView(model: model, updater: updater, onOpenSetup: {}, closePopover: {})
            write(view, to: out.appendingPathComponent("popover-\(name).png"))
        }
        popover("asleep", { _ in })
        popover("snoozed", { sm in
            let cal = Calendar.current
            let end = cal.date(bySettingHour: 15, minute: 40, second: 0, of: Date()) ?? Date()
            sm.snooze(until: max(end, Date().addingTimeInterval(60)))
        })
        popover("snoozed-rest-of-day", { sm in sm.snooze(until: SnoozePreset.restOfDay.endDate(from: Date())) })
        popover("away", { sm in sm.setAwayFromHome(true) })
        return true
    }

    private static func write<V: View>(_ view: V, to url: URL) {
        let hosting = NSHostingView(rootView: view.environment(\.colorScheme, .dark))
        let size = hosting.fittingSize
        hosting.frame = NSRect(origin: .zero, size: size)
        let window = NSWindow(contentRect: hosting.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = hosting
        window.appearance = NSAppearance(named: .darkAqua)
        hosting.layoutSubtreeIfNeeded()
        RunLoop.main.run(until: Date().addingTimeInterval(0.15))
        guard let rep = hosting.bitmapImageRepForCachingDisplay(in: hosting.bounds) else { return }
        hosting.cacheDisplay(in: hosting.bounds, to: rep)
        let scaled = rep
        if let data = scaled.representation(using: .png, properties: [:]) {
            try? data.write(to: url)
        }
    }
}
#endif
