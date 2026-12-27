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
        let m = SetupIslandModel(discovery: d, updater: BridgeUpdater(), preferences: .defaults, showsTour: true)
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

    /// `NANITMAC_UPDATE_TEST=http://127.0.0.1:PORT` updates that bridge the way the island does and
    /// prints each phase. Use with the NANITMAC_TEST_* settings so it never touches a real bridge.
    static func runUpdateTest() async {
        guard let url = ProcessInfo.processInfo.environment["NANITMAC_UPDATE_TEST"],
              case .success(let bridge) = await BridgeDiscovery().probeEndpoint(BridgeEndpointConfig(baseURLString: url)) else {
            print("no bridge answered")
            return
        }
        print("version:", bridge.status?.version ?? "none", "plan:", BridgeUpdater.plan(for: bridge))
        let updater = BridgeUpdater()
        let t0 = Date()
        var last: BridgeUpdatePhase?
        updater.start(bridge)
        repeat {
            if let p = updater.phase, p != last { last = p; print(String(format: "%5.1fs", Date().timeIntervalSince(t0)), p) }
            try? await Task.sleep(for: .milliseconds(50))
        } while updater.isBusy
        if let p = updater.phase, p != last { print(String(format: "%5.1fs", Date().timeIntervalSince(t0)), p) }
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

        let awake = DiscoveredBridge(
            endpoint: lan.endpoint, hostName: "Mac mini", isLocalMac: false,
            status: BridgeStatusResponse(ok: true, hostName: "Mac mini", babies: [
                BabyMonitorStatus(babyUID: "demo", name: "Maya", asleep: false, napActive: false, roomTempC: 21.4, humidity: 46),
            ]),
            requiresToken: false
        )

        let thisMac = DiscoveredBridge(endpoint: BridgeEndpointConfig(), hostName: "This Mac", isLocalMac: true, status: awake.status, requiresToken: false)
        let longName = DiscoveredBridge(endpoint: lan.endpoint, hostName: "Alexandria’s Nursery Mac Studio.local", isLocalMac: false, status: lan.status, requiresToken: false)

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
            ("16-choose-laptop", .chooseSetup, { _ in HostHardware.isLaptopOverride = true }),
            ("17-choose-desktop", .chooseSetup, { _ in HostHardware.isLaptopOverride = false }),
            ("18-mac-sign-in-downloading", .macSignIn(error: nil), {
                $0.flow.install = .downloading(done: 38_000_000, total: 61_000_000)
                $0.flow.email = "parent@example.com"; $0.flow.password = "correct horse"
            }),
            ("19-mac-sign-in-installing", .macSignIn(error: "Nanit didn’t accept that email and password."), {
                $0.flow.install = .installing("Installing the bridge"); $0.flow.email = "parent@example.com"
            }),
            ("20-mac-sign-in-waiting", .macSignIn(error: nil), {
                $0.flow.install = .downloading(done: 12_000_000, total: 61_000_000)
                $0.flow.email = "parent@example.com"; $0.flow.password = "correct horse"; $0.flow.busy = true
            }),
            ("21-mac-code", .macCode(error: nil), { $0.flow.code = "481" }),
            ("22-mac-code-sent-to", .macCode(error: "That code didn’t work. Check it and try again."), { $0.flow.sentTo = "•••• 4471"; $0.flow.code = "481250" }),
            ("23-mac-miara-offer", .macMiaraOffer(error: nil), { $0.flow.babyName = "Maya" }),
            ("24-mac-miara-whats", .macMiaraOffer(error: nil), { $0.flow.babyName = "Maya"; $0.flow.showWhatsMiara = true }),
            ("25-mac-miara-approve", .macMiaraApprove, { $0.flow.babyName = "Maya"; $0.flow.miaraCode = "K7P 4QX"; $0.flow.miaraExpiresAt = Date().addingTimeInterval(9 * 60 + 41) }),
            ("25b-mac-choose-child", .macChooseChild, { $0.flow.children = [.init(id: "c1", name: "Maya"), .init(id: "c2", name: "Theo")] }),
            ("26-mac-starting", .macStarting, { _ in }),
            ("27-mac-running-miara", .macRunning, { $0.flow.babyName = "Maya"; $0.flow.miaraLinked = true }),
            ("28-mac-running-no-miara", .macRunning, { $0.flow.babyName = "Maya"; $0.flow.miaraLinked = false }),
            ("29-mac-download-failed", .macDownloadFailed, { $0.flow.install = .failed("Check this Mac’s internet connection. Nothing was saved, and you won’t need a new Nanit code if you try again in the next few minutes.", network: true) }),
            ("30-other-computer", .otherComputer, { _ in }),
            ("31-coding-agent", .codingAgent, { _ in }),
            ("40-update-offer", .bridgeUpdate(.offer, awake), { _ in }),
            ("40b-update-offer-this-mac", .bridgeUpdate(.offer, thisMac), { _ in }),
            ("40c-update-offer-long-name", .bridgeUpdate(.offer, longName), { _ in }),
            ("42b-update-downloading", .bridgeUpdate(.updating(.downloading(0.6)), awake), { _ in }),
            ("41-update-offer-asleep", .bridgeUpdate(.offer, lan), { _ in }),
            ("42-update-running", .bridgeUpdate(.updating(.restarting), awake), { _ in }),
            ("43-update-waiting", .bridgeUpdate(.waiting(asleep: "Maya"), lan), { _ in }),
            ("43b-update-waiting-watched", .bridgeUpdate(.waiting(asleep: nil), awake), { _ in }),
            ("44-update-done", .bridgeUpdate(.done, awake), { _ in }),
            ("45-update-failed", .bridgeUpdate(.failed("The new version didn’t start, so the bridge went back to the old one. The camera is on."), awake), { _ in }),
            ("46-update-other", .bridgeUpdate(.otherComputer, awake), { _ in }),
        ]
        for notch in [true, false] {
            for (name, step, configure) in steps {
                let m = SetupIslandModel(discovery: BridgeDiscovery(), updater: BridgeUpdater(), preferences: .defaults, showsTour: true)
                m.flow.autoStartsInstall = false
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
        func popover(_ name: String, connectMiara: Bool = false, update: BridgeUpdateInfo? = nil, _ build: (inout MonitorStateMachine) -> Void, prefs: MonitorPreferences = .defaults) {
            let model = MonitorAppModel(endpoint: BridgeEndpointConfig(baseURLString: "http://127.0.0.1:1"))
            model.updatePreferences(prefs)
            var sm = MonitorStateMachine()
            sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [baby]), now: Date())
            build(&sm)
            model.debugSetState(sm)
            model.debugSetBridgeUpdate(update)
            let miaraState = MiaraConnectState()
            miaraState.canConnect = connectMiara
            let view = MenuBarPopoverView(model: model, updater: updater, onOpenSetup: {}, miaraConnect: miaraState, onConnectMiara: {}, closePopover: {})
            write(view, to: out.appendingPathComponent("popover-\(name).png"))
        }
        popover("asleep", { _ in })
        popover("bridge-updates", update: BridgeUpdateInfo(auto: true, choice: "on"), { _ in })
        popover("bridge-update-waiting", update: BridgeUpdateInfo(auto: true, choice: "on", latest: "1.6.0", state: "waiting"), { _ in })
        popover("connect-miara", connectMiara: true, { _ in })
        popover("snoozed", { sm in
            let cal = Calendar.current
            let end = cal.date(bySettingHour: 15, minute: 40, second: 0, of: Date()) ?? Date()
            sm.snooze(until: max(end, Date().addingTimeInterval(60)))
        })
        popover("snoozed-rest-of-day", { sm in sm.snooze(until: SnoozePreset.restOfDay.endDate(from: Date())) })
        popover("away", { sm in sm.setAwayFromHome(true) })

        // Notch island: beside the notch and the open card, with and without a nap, live and busy.
        let awakeBaby = BabyMonitorStatus(
            babyUID: "demo", name: "Maya", asleep: false, napActive: false, roomTempC: 21.4, humidity: 46
        )
        func island(_ name: String, baby: BabyMonitorStatus, hovering: Bool, phase: StreamPhase, settings: Bool = false, update: BridgeUpdateInfo? = nil) {
            let model = MonitorAppModel(endpoint: BridgeEndpointConfig(baseURLString: "http://127.0.0.1:1"))
            var sm = MonitorStateMachine()
            sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [baby]), now: Date())
            sm.setManualWatch(true)
            sm.setHovering(hovering)
            model.debugSetState(sm)
            model.player.debugSetPhase(phase)
            model.debugSetBridgeUpdate(update)
            model.showingSettings = settings
            let metrics = DisplayNotchMetrics(
                screenFrame: NSRect(x: 0, y: 0, width: 1512, height: 982),
                visibleFrame: NSRect(x: 0, y: 0, width: 1512, height: 945),
                hasHardwareNotch: true, notchWidth: 185, notchHeight: 32
            )
            let size = metrics.panelSize(for: model.state.presentationMode)
            let view = NotchIslandView(model: model, metrics: metrics)
                .frame(width: size.width, height: size.height)
                .padding(20)
                .background(Color(white: 0.55))
            write(view, to: out.appendingPathComponent("island-\(name).png"))
        }
        island("calm-nap", baby: baby, hovering: false, phase: .live)
        island("calm-no-nap", baby: awakeBaby, hovering: false, phase: .live)
        island("open-nap-live", baby: baby, hovering: true, phase: .live)
        island("open-no-nap-live", baby: awakeBaby, hovering: true, phase: .live)
        island("open-busy", baby: awakeBaby, hovering: true, phase: .error(WebRTCPlayerController.busyMessage))
        island("settings", baby: baby, hovering: true, phase: .live, settings: true, update: BridgeUpdateInfo(auto: true, choice: "on"))
        island("settings-no-bridge-updates", baby: baby, hovering: true, phase: .live, settings: true)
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
        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: Int(size.width * 2), pixelsHigh: Int(size.height * 2),
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
        ) else { return }
        rep.size = size
        hosting.cacheDisplay(in: hosting.bounds, to: rep)
        let scaled = rep
        if let data = scaled.representation(using: .png, properties: [:]) {
            try? data.write(to: url)
        }
    }
}
#endif
