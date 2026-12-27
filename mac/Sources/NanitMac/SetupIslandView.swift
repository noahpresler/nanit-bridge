import AppKit
import Combine
import NanitMacCore
import SwiftUI

enum SetupStep: Equatable {
    case finding
    case connect(error: String?, needsToken: Bool)
    case localNetworkBlocked
    case picker([DiscoveredBridge])
    case checkingLink(String)
    case preferences(DiscoveredBridge)
    case tour(page: Int, bridge: DiscoveredBridge)
    case moveToApplications(error: String?)
    case loginItemApproval
    // No bridge answered: the three ways to set one up.
    case chooseSetup
    case macSignIn(error: String?)
    case macCode(error: String?)
    case macMiaraOffer(error: String?)
    case macMiaraApprove
    case macChooseChild
    case macStarting
    case macRunning
    case macDownloadFailed
    case otherComputer
    case codingAgent
    /// The bridge that answered is older than this app.
    case bridgeUpdate(BridgeUpdatePhase, DiscoveredBridge)
}

/// Everything the setup island decides, handed back when the parent finishes.
struct SetupResult {
    let bridge: DiscoveredBridge
    let preferences: MonitorPreferences
    let startAtLogin: Bool
    /// Save the networks this Mac is on now as home.
    let saveCurrentNetworkAsHome: Bool
}

@MainActor
final class SetupIslandModel: ObservableObject {
    @Published var step: SetupStep = .finding {
        didSet { stepChanged(from: oldValue) }
    }
    /// "On this Mac": download, Nanit sign-in, optional Miara, start.
    let flow = BridgeSetupFlow()
    private var rescanTask: Task<Void, Never>?
    @Published var cryBehavior: CryBehavior
    @Published var onlyOnHomeWiFi: Bool
    @Published var onHomeWiFiNow: Bool = false
    @Published var startAtLogin: Bool
    @Published var address: String = ""
    @Published var token: String = ""
    @Published var isConnecting = false
    @Published var snapshot: NSImage?
    @Published var selectedBridgeID: String?
    /// Set when a bridge answered but wants its token, e.g. "Mac mini" over Tailscale.
    @Published var tokenHost: String?
    /// The bridge waiting for its token; its other addresses are kept when the token is added.
    private var tokenBridge: DiscoveredBridge?

    let discovery: BridgeDiscovery
    let updater: BridgeUpdater
    /// Opened only to ask about an update: close afterwards instead of going on to preferences.
    var updateOnly = false
    /// One question per setup, whatever the answer.
    private var askedToUpdate = false
    let showsTour: Bool
    var onFinish: (SetupResult) -> Void = { _ in }
    var onClose: () -> Void = {}
    private var cancellables: Set<AnyCancellable> = []

    init(discovery: BridgeDiscovery, updater: BridgeUpdater, preferences: MonitorPreferences, showsTour: Bool) {
        self.discovery = discovery
        self.updater = updater
        self.cryBehavior = preferences.cryBehavior
        self.onlyOnHomeWiFi = preferences.onlyOnHomeWiFi
        self.startAtLogin = showsTour ? true : LoginItemController.isEnabled
        self.showsTour = showsTour

        flow.objectWillChange
            .sink { [weak self] _ in self?.objectWillChange.send() }
            .store(in: &cancellables)
        flow.go = { [weak self] step in self?.step = step }
        flow.isOnThisMacStep = { [weak self] in self?.step.isOnThisMac ?? false }
        flow.probe = { [weak self] config in
            guard let self, case .success(let bridge) = await self.discovery.probeEndpoint(config, hostHint: "This Mac") else { return nil }
            return bridge
        }

        updater.$phase
            .compactMap { $0 }
            .receive(on: RunLoop.main)
            .sink { [weak self] phase in
                guard let self, case .bridgeUpdate(_, let bridge) = self.step else { return }
                self.step = .bridgeUpdate(phase, bridge)
            }
            .store(in: &cancellables)

        // The view observes this model, not the discovery object, so discovery's progress
        // is forwarded here; otherwise the island never leaves "Looking for your bridge".
        discovery.$isScanning
            .removeDuplicates()
            .dropFirst()
            .filter { !$0 }
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in self?.scanFinished() }
            .store(in: &cancellables)
        discovery.$bridges
            .receive(on: RunLoop.main)
            .sink { [weak self] found in
                if let first = found.first(where: { !$0.requiresToken }) { self?.bridgeAppeared(first) }
            }
            .store(in: &cancellables)
        discovery.$localNetworkBlocked
            .removeDuplicates()
            .receive(on: RunLoop.main)
            .sink { [weak self] blocked in
                guard let self, blocked, case .finding = self.step, self.discovery.bridges.isEmpty else { return }
                self.step = .localNetworkBlocked
            }
            .store(in: &cancellables)
    }

    // MARK: Finding

    func startScan() {
        snapshot = nil
        step = .finding
        discovery.startScan()
    }

    func scanFinished() {
        guard case .finding = step else { return }
        let found = discovery.bridges
        if found.isEmpty {
            step = discovery.localNetworkBlocked ? .localNetworkBlocked : .chooseSetup
        } else if found.count == 1 {
            let one = found[0]
            choose(one)
        } else {
            selectedBridgeID = found.first?.id
            step = .picker(found)
        }
    }

    func bridgeAppeared(_ bridge: DiscoveredBridge) {
        guard !bridge.requiresToken else { return }
        switch step {
        case .finding, .otherComputer, .codingAgent: break
        default: return
        }
        discovery.stopScan()
        choose(bridge)
    }

    func choose(_ bridge: DiscoveredBridge) {
        if bridge.requiresToken {
            address = ""
            token = ""
            tokenHost = bridge.hostName
            tokenBridge = bridge
            step = .connect(error: nil, needsToken: true)
            return
        }
        if !askedToUpdate, !updater.isBusy, BridgeUpdater.plan(for: bridge) != .none {
            askToUpdate(bridge)
            return
        }
        showPreferences(bridge)
    }

    private func showPreferences(_ bridge: DiscoveredBridge) {
        onHomeWiFiNow = Self.isHomeLAN(bridge)
        step = .preferences(bridge)
        loadSnapshot(for: bridge)
    }

    // MARK: Setting one up

    private func stepChanged(from old: SetupStep) {
        if step.isWatching, !old.isWatching {
            rescanTask?.cancel()
            rescanTask = Task { [weak self] in
                // The new bridge may take a few minutes; look again every 10 seconds.
                while !Task.isCancelled {
                    try? await Task.sleep(for: .seconds(10))
                    guard let self, !Task.isCancelled, self.step.isWatching else { return }
                    self.discovery.startScan()
                }
            }
            discovery.startScan()
        } else if !step.isWatching, old.isWatching {
            rescanTask?.cancel()
            rescanTask = nil
            discovery.stopScan()
        }
        if step.isOnThisMac, !old.isOnThisMac, flow.autoStartsInstall, !flow.reconnectOnly { flow.startInstall() }
    }

    func chooseThisMac() { step = .macSignIn(error: nil) }
    func chooseAnotherComputer() { step = .otherComputer }
    func chooseCodingAgent() { step = .codingAgent }
    func backToChoices() {
        flow.abandonSignIn()
        step = .chooseSetup
    }
    func useAnotherComputerInstead() { step = .otherComputer }

    func continueFromRunning() {
        if flow.reconnectOnly { closeSetup(); return }
        guard let bridge = flow.runningBridge else { return }
        choose(bridge)
    }

    func closeSetup() {
        rescanTask?.cancel()
        flow.cancel()
        onClose()
    }

    func enterAddressInstead() {
        discovery.stopScan()
        tokenHost = nil
        tokenBridge = nil
        step = .connect(error: nil, needsToken: false)
    }

    // MARK: Connect

    func connect() {
        let tok = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let parsed = PairingLinkParser.parse(address, fallbackToken: tok.isEmpty ? nil : tok) else {
            step = .connect(error: "Paste a bridge address or a nanitmac:// link.", needsToken: isTokenStep)
            return
        }
        if !parsed.isDeepLink, let pending = tokenBridge,
           parsed.endpoint.baseURLString == pending.endpoint.baseURLString {
            probe(ParsedPairingLink(
                endpoint: BridgeEndpointConfig(
                    baseURLString: pending.endpoint.baseURLString,
                    fallbackURLStrings: pending.endpoint.fallbackURLStrings,
                    token: parsed.endpoint.token
                ),
                displayName: pending.hostName,
                isDeepLink: false
            ))
            return
        }
        probe(parsed)
    }

    func openPairingLink(_ link: ParsedPairingLink) {
        discovery.stopScan()
        address = link.endpoint.baseURLString
        token = link.endpoint.token ?? ""
        probe(link)
    }

    private var isTokenStep: Bool {
        if case .connect(_, true) = step { return true }
        return false
    }

    private func probe(_ parsed: ParsedPairingLink) {
        let host = parsed.displayName ?? parsed.endpoint.baseHTTPURL.host ?? "your bridge"
        isConnecting = true
        if parsed.isDeepLink {
            step = .checkingLink(host)
        }
        Task {
            let res = await discovery.probeEndpoint(parsed.endpoint, hostHint: parsed.displayName)
            isConnecting = false
            switch res {
            case .success(let bridge):
                choose(bridge)
            case .failure(.unauthorized):
                step = .connect(error: "Token not accepted. Run bridge.py pair on \(host).", needsToken: true)
            case .failure(.network(let msg)) where msg.localizedCaseInsensitiveContains("Local Network"):
                step = .localNetworkBlocked
            case .failure:
                step = .connect(error: "No bridge answered at \(host).", needsToken: isTokenStep)
            }
        }
    }

    // MARK: Bridge update

    func askToUpdate(_ bridge: DiscoveredBridge) {
        askedToUpdate = true
        if BridgeUpdater.plan(for: bridge) == .showCommand {
            step = .bridgeUpdate(.otherComputer, bridge)
            updater.start(bridge)
        } else {
            step = .bridgeUpdate(.offer, bridge)
        }
    }

    func updateBridge(_ bridge: DiscoveredBridge) { updater.start(bridge) }

    func skipBridgeUpdate(_ bridge: DiscoveredBridge) {
        BridgeUpdater.decline()
        updater.stopWatching()
        continueAfterUpdate(bridge)
    }

    func continueAfterUpdate(_ bridge: DiscoveredBridge) {
        if updateOnly { closeSetup() } else { showPreferences(bridge) }
    }

    // MARK: Move

    func moveToApplications() {
        isConnecting = true
        do {
            try AppMover.moveAndRelaunch()
        } catch {
            isConnecting = false
            step = .moveToApplications(error: error.localizedDescription)
        }
    }

    // MARK: Finish

    func confirmPreferences(bridge: DiscoveredBridge) {
        if showsTour {
            step = .tour(page: 0, bridge: bridge)
        } else {
            finish(bridge: bridge)
        }
    }

    func nextTourPage() {
        guard case .tour(let page, let bridge) = step else { return }
        if page >= 2 {
            finish(bridge: bridge)
        } else {
            step = .tour(page: page + 1, bridge: bridge)
        }
    }

    func finish(bridge: DiscoveredBridge) {
        var prefs = MonitorPreferences.load()
        prefs.cryBehavior = cryBehavior
        prefs.onlyOnHomeWiFi = onlyOnHomeWiFi
        onFinish(
            SetupResult(
                bridge: bridge,
                preferences: prefs,
                startAtLogin: startAtLogin,
                saveCurrentNetworkAsHome: onlyOnHomeWiFi && onHomeWiFiNow
            )
        )
    }

    static func isHomeLAN(_ bridge: DiscoveredBridge) -> Bool {
        guard let host = bridge.endpoint.baseHTTPURL.host else { return false }
        return HomeNetwork.isHomeLANHost(host)
    }

    private func loadSnapshot(for bridge: DiscoveredBridge) {
        guard let uid = bridge.status?.babies.first?.babyUID else { return }
        let req = bridge.endpoint.authorizedRequest(url: bridge.endpoint.snapshotURL(babyUID: uid))
        Task {
            let cfg = URLSessionConfiguration.ephemeral
            cfg.timeoutIntervalForRequest = 6
            cfg.connectionProxyDictionary = [:]
            let session = URLSession(configuration: cfg)
            if let (data, resp) = try? await session.data(for: req),
               let http = resp as? HTTPURLResponse, (200..<300).contains(http.statusCode),
               let img = NSImage(data: data) {
                snapshot = img
            }
        }
    }
}

/// First-run setup drawn as a larger notch island: find the bridge, confirm the two
/// defaults, then a three-beat look at how the island behaves during naps.
struct SetupIslandView: View {
    @ObservedObject var model: SetupIslandModel
    let notchHeight: CGFloat
    let hasHardwareNotch: Bool
    var onSizeChange: (CGSize) -> Void = { _ in }

    static let width: CGFloat = 404

    private var topInset: CGFloat { hasHardwareNotch ? notchHeight + 14 : 18 }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            content
                .transition(.opacity)
                .id(stepIdentity)
        }
        .padding(.top, topInset)
        .padding(.horizontal, 20)
        .padding(.bottom, 20)
        .frame(width: Self.width, alignment: .topLeading)
        .background(islandShape)
        .fixedSize(horizontal: false, vertical: true)
        .onGeometryChange(for: CGSize.self) { $0.size } action: { onSizeChange($0) }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .animation(.spring(response: 0.38, dampingFraction: 0.9), value: stepIdentity)
        .environment(\.colorScheme, .dark)
        .onExitCommand { model.closeSetup() }
    }

    private var stepIdentity: String {
        switch model.step {
        case .finding: return "finding"
        case .connect(_, let token): return "connect-\(token)"
        case .localNetworkBlocked: return "blocked"
        case .picker: return "picker"
        case .checkingLink: return "checking"
        case .preferences: return "prefs"
        case .tour(let page, _): return "tour-\(page)"
        case .moveToApplications: return "move"
        case .loginItemApproval: return "login-item"
        case .chooseSetup: return "choose"
        case .macSignIn: return "mac-sign-in"
        case .macCode: return "mac-code"
        case .macMiaraOffer: return "mac-miara"
        case .macMiaraApprove: return "mac-approve"
        case .macChooseChild: return "mac-child"
        case .macStarting: return "mac-starting"
        case .macRunning: return "mac-running"
        case .macDownloadFailed: return "mac-failed"
        case .otherComputer: return "other"
        case .codingAgent: return "agent"
        case .bridgeUpdate(let phase, _):
            switch phase {
            case .offer: return "update-offer"
            case .updating: return "update-running"
            case .waiting: return "update-waiting"
            case .done: return "update-done"
            case .failed: return "update-failed"
            case .otherComputer: return "update-other"
            }
        }
    }

    @ViewBuilder
    private var islandShape: some View {
        if hasHardwareNotch {
            let shape = UnevenRoundedRectangle(
                topLeadingRadius: 0, bottomLeadingRadius: 24,
                bottomTrailingRadius: 24, topTrailingRadius: 0, style: .continuous
            )
            GeometryReader { geo in
                shape
                    .fill(
                        LinearGradient(
                            stops: [
                                .init(color: MiaraPalette.bezelBlack, location: 0),
                                .init(color: MiaraPalette.bezelBlack, location: min(0.5, notchHeight / max(1, geo.size.height))),
                                .init(color: MiaraPalette.standGround, location: min(0.5, notchHeight / max(1, geo.size.height))),
                                .init(color: MiaraPalette.standGround, location: 1),
                            ],
                            startPoint: .top, endPoint: .bottom
                        )
                    )
                    .overlay(shape.strokeBorder(MiaraPalette.charcoalHairline.opacity(0.75), lineWidth: 0.75))
            }
            .shadow(color: .black.opacity(0.34), radius: 18, y: 8)
        } else {
            RoundedRectangle(cornerRadius: 22, style: .continuous)
                .fill(MiaraPalette.standGround)
                .overlay(
                    RoundedRectangle(cornerRadius: 22, style: .continuous)
                        .strokeBorder(MiaraPalette.charcoalHairline.opacity(0.75), lineWidth: 0.75)
                )
                .shadow(color: .black.opacity(0.34), radius: 18, y: 8)
        }
    }

    @ViewBuilder
    private var content: some View {
        switch model.step {
        case .finding:
            findingView
        case .connect(let error, let needsToken):
            connectView(error: error, needsToken: needsToken)
        case .localNetworkBlocked:
            localNetworkBlockedView
        case .picker(let bridges):
            pickerView(bridges)
        case .checkingLink(let host):
            checkingView(host: host)
        case .preferences(let bridge):
            preferencesView(bridge)
        case .loginItemApproval:
            LoginItemApprovalView(onDone: { model.onClose() })
        case .moveToApplications(let error):
            moveView(error: error)
        case .tour(let page, let bridge):
            tourView(page: page, bridge: bridge)
        case .chooseSetup:
            chooseSetupView
        case .macSignIn(let error):
            macSignInView(error: error)
        case .macCode(let error):
            macCodeView(error: error)
        case .macMiaraOffer(let error):
            macMiaraOfferView(error: error)
        case .macMiaraApprove:
            macMiaraApproveView
        case .macChooseChild:
            macChooseChildView
        case .macStarting:
            macStartingView
        case .macRunning:
            macRunningView
        case .macDownloadFailed:
            macDownloadFailedView
        case .otherComputer:
            otherComputerView
        case .codingAgent:
            codingAgentView
        case .bridgeUpdate(let phase, let bridge):
            bridgeUpdateView(phase, bridge: bridge)
        }
    }

    // MARK: - Opened from the disk image

    private func moveView(error: String?) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Move to Applications first")
                .font(MiaraFonts.serif(20))
                .foregroundStyle(MiaraPalette.charcoalInk)
            Text("You opened Nanit Notch from the disk image. It needs to live in Applications to start at login and update itself.")
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 6)
            if let error {
                Label {
                    Text(error).fixedSize(horizontal: false, vertical: true)
                } icon: {
                    Image(systemName: "exclamationmark.circle")
                }
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.clayDark)
                .padding(.top, 10)
            }
            HStack {
                SetupTextButton("Quit") { NSApp.terminate(nil) }
                Spacer()
                Button(model.isConnecting ? "Moving" : "Move and open") { model.moveToApplications() }
                    .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                    .disabled(model.isConnecting)
                    .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 18)
        }
    }

    // MARK: - Finding

    private var findingView: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                ProgressView()
                    .controlSize(.small)
                    .tint(MiaraPalette.paleOlive)
                Text("Looking for your bridge")
                    .font(MiaraFonts.serif(20))
                    .foregroundStyle(MiaraPalette.charcoalInk)
            }
            Text("Checking this Mac, home Wi-Fi and Tailscale.")
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
                .padding(.top, 6)

            HStack {
                SetupTextButton("Enter an address") { model.enterAddressInstead() }
                Spacer()
                SetupTextButton("Not now") { model.onClose() }
            }
            .padding(.top, 18)
        }
    }

    private func checkingView(host: String) -> some View {
        HStack(spacing: 10) {
            ProgressView()
                .controlSize(.small)
                .tint(MiaraPalette.paleOlive)
            Text("Connecting to \(host)")
                .font(MiaraFonts.serif(20))
                .foregroundStyle(MiaraPalette.charcoalInk)
                .lineLimit(1)
                .truncationMode(.middle)
        }
    }

    // MARK: - Connect (no bridge found, remote pairing, token)

    private func connectView(error: String?, needsToken: Bool) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(needsToken ? "Pair with \(model.tokenHost ?? "your bridge")" : "Connect your bridge")
                .font(MiaraFonts.serif(20))
                .foregroundStyle(MiaraPalette.charcoalInk)
            Text(
                needsToken
                    ? "Found it, but it wants its pairing link. On that computer, run this in the nanit-bridge folder:"
                    : "Nothing answered on this Mac, home Wi-Fi or your Tailscale. On the computer that runs the bridge, run this in the nanit-bridge folder:"
            )
            .font(MiaraFonts.sans(12.5))
            .foregroundStyle(MiaraPalette.charcoalInkMuted)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.top, 6)

            CommandBox(command: ".venv/bin/python bridge.py pair")
                .padding(.top, 10)

            VStack(spacing: 8) {
                SetupField(placeholder: "Paste the nanitmac:// link it prints", text: $model.address)
                    .onSubmit { model.connect() }
            }
            .padding(.top, 10)

            if let error {
                Label {
                    Text(error).fixedSize(horizontal: false, vertical: true)
                } icon: {
                    Image(systemName: "exclamationmark.circle")
                }
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.clayDark)
                .padding(.top, 10)
            }

            HStack(spacing: 8) {
                SetupTextButton("Search again") { model.startScan() }
                Spacer()
                SetupTextButton("Not now") { model.onClose() }
                Button {
                    model.connect()
                } label: {
                    HStack(spacing: 6) {
                        if model.isConnecting {
                            ProgressView().controlSize(.mini).tint(MiaraPalette.onPrimaryDark)
                        }
                        Text(model.isConnecting ? "Connecting" : "Connect")
                    }
                }
                .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                .disabled(model.isConnecting || model.address.trimmingCharacters(in: .whitespaces).isEmpty)
                .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 16)
        }
    }

    private var localNetworkBlockedView: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Local Network access is off")
                .font(MiaraFonts.serif(20))
                .foregroundStyle(MiaraPalette.charcoalInk)
            Text("Turn on Nanit Notch in Privacy & Security › Local Network to find a bridge on home Wi-Fi.")
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 6)
            HStack(spacing: 8) {
                SetupTextButton("Enter an address") { model.enterAddressInstead() }
                Spacer()
                Button("Search again") { model.startScan() }
                    .buttonStyle(MiaraMutedButtonStyle())
                Button("Open Settings") {
                    if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork") {
                        NSWorkspace.shared.open(url)
                    }
                }
                .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
            }
            .padding(.top, 16)
        }
    }

    // MARK: - Picker

    private func pickerView(_ bridges: [DiscoveredBridge]) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Choose a nursery")
                .font(MiaraFonts.serif(20))
                .foregroundStyle(MiaraPalette.charcoalInk)
            VStack(spacing: 0) {
                ForEach(bridges) { bridge in
                    let selected = model.selectedBridgeID == bridge.id
                    Button {
                        model.selectedBridgeID = bridge.id
                    } label: {
                        HStack(spacing: 10) {
                            Image(systemName: selected ? "largecircle.fill.circle" : "circle")
                                .font(.system(size: 13))
                                .foregroundStyle(selected ? MiaraPalette.paleOlive : MiaraPalette.charcoalInkMuted)
                            VStack(alignment: .leading, spacing: 1) {
                                Text(bridge.primaryChildName)
                                    .font(MiaraFonts.sans(13, weight: .medium))
                                    .foregroundStyle(MiaraPalette.charcoalInk)
                                Text(bridge.isLocalMac ? "This Mac" : bridge.hostName)
                                    .font(MiaraFonts.sans(11.5))
                                    .foregroundStyle(MiaraPalette.charcoalInkMuted)
                            }
                            Spacer()
                        }
                        .padding(.vertical, 8)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(selected ? .isSelected : [])
                    if bridge.id != bridges.last?.id {
                        Rectangle().fill(MiaraPalette.charcoalHairline.opacity(0.6)).frame(height: 0.5)
                    }
                }
            }
            .padding(.top, 10)
            HStack {
                SetupTextButton("Enter an address") { model.enterAddressInstead() }
                Spacer()
                Button("Continue") {
                    if let chosen = bridges.first(where: { $0.id == model.selectedBridgeID }) {
                        model.choose(chosen)
                    }
                }
                .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 14)
        }
    }

    // MARK: - Preferences (defaults preselected, parent confirms)

    private func preferencesView(_ bridge: DiscoveredBridge) -> some View {
        let name = bridge.primaryChildName
        let remote = !SetupIslandModel.isHomeLAN(bridge)
        let host = bridge.endpoint.baseHTTPURL.host ?? ""
        let viaTailscale = host.hasSuffix(".ts.net") || HomeNetwork.parseIPv4(host).map { ($0 >> 22) == (100 << 2 | 1) } == true
        let detail = [
            bridge.isLocalMac ? "This Mac" : (viaTailscale ? "\(bridge.hostName) · Tailscale" : bridge.hostName),
            bridge.roomSummary,
        ].compactMap { $0 }.joined(separator: " · ")

        return VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .center, spacing: 12) {
                SnapshotThumb(image: model.snapshot)
                    .frame(width: 64, height: 40)
                VStack(alignment: .leading, spacing: 2) {
                    Text(name)
                        .font(MiaraFonts.serif(20))
                        .foregroundStyle(MiaraPalette.charcoalInk)
                        .lineLimit(1)
                    Text(detail)
                        .font(MiaraFonts.sans(12))
                        .monospacedDigit()
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        .lineLimit(2)
                        .truncationMode(.middle)
                }
                Spacer(minLength: 8)
                HStack(spacing: 5) {
                    Circle().fill(MiaraPalette.careDark).frame(width: 6, height: 6)
                    Text("Connected")
                        .font(MiaraFonts.sans(12, weight: .medium))
                        .foregroundStyle(MiaraPalette.careDark)
                }
                .fixedSize()
            }

            SetupDivider().padding(.vertical, 14)

            VStack(alignment: .leading, spacing: 8) {
                Text("When \(name) cries")
                    .font(MiaraFonts.sans(13, weight: .medium))
                    .foregroundStyle(MiaraPalette.charcoalInk)
                    .lineLimit(1)
                SetupSegmented(
                    selection: $model.cryBehavior,
                    options: [(.autoUnmute, "Unmute after 5s"), (.stayMuted, "Stay muted")]
                )
                Text(
                    model.cryBehavior == .autoUnmute
                        ? "Sound comes on after 5 seconds of crying."
                        : "Sound stays off until you tap Listen."
                )
                .font(MiaraFonts.sans(12))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
            }

            SetupDivider().padding(.vertical, 14)

            SetupToggleRow(
                title: "Only on home Wi-Fi",
                detail: "Away from home, the monitor stays closed during naps.",
                isOn: $model.onlyOnHomeWiFi
            )

            if model.onlyOnHomeWiFi && remote {
                SetupToggleRow(
                    title: "I’m on home Wi-Fi right now",
                    detail: nil,
                    isOn: $model.onHomeWiFiNow,
                    compact: true
                )
                .padding(.leading, 12)
                .overlay(alignment: .leading) {
                    Rectangle().fill(MiaraPalette.charcoalHairline).frame(width: 1.5)
                }
                .padding(.top, 10)
            }

            SetupDivider().padding(.vertical, 14)

            SetupToggleRow(title: "Start at login", detail: nil, isOn: $model.startAtLogin)

            Button(model.showsTour ? "Start monitoring" : "Save") {
                model.confirmPreferences(bridge: bridge)
            }
            .buttonStyle(SetupPrimaryButtonStyle(fullWidth: true))
            .keyboardShortcut(.defaultAction)
            .padding(.top, 18)
        }
    }

    // MARK: - Tour

    private func tourView(page: Int, bridge: DiscoveredBridge) -> some View {
        let name = bridge.primaryChildName
        let title: String
        let detail: String
        switch page {
        case 0:
            title = "During naps, it waits by the notch"
            detail = "Nap time on the right. Hover to see the camera."
        case 1:
            title = "It opens when \(name) stirs"
            detail = model.cryBehavior == .autoUnmute
                ? "If \(name) cries, sound comes on after 5 seconds. Tap Stay muted to keep it quiet."
                : "If \(name) cries, sound stays off until you tap Listen."
        default:
            title = "Look in anytime with ⌥⌘N"
            detail = model.onlyOnHomeWiFi
                ? "Away from home, naps stay closed. Pause alerts from the moon in the menu bar."
                : "Pause alerts from the moon in the menu bar."
        }

        return VStack(alignment: .leading, spacing: 0) {
            TourPreview(page: page, snapshot: model.snapshot, cryBehavior: model.cryBehavior)
                .frame(height: 104)
                .frame(maxWidth: .infinity)
                .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                .background(MiaraPalette.charcoalGreen, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .strokeBorder(MiaraPalette.charcoalHairline.opacity(0.7), lineWidth: 0.5)
                )

            Text(title)
                .font(MiaraFonts.serif(19))
                .foregroundStyle(MiaraPalette.charcoalInk)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 16)
            Text(detail)
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 5)

            HStack(spacing: 0) {
                HStack(spacing: 5) {
                    ForEach(0..<3, id: \.self) { i in
                        Capsule()
                            .fill(i == page ? MiaraPalette.paleOlive : MiaraPalette.charcoalHairline)
                            .frame(width: i == page ? 14 : 5, height: 5)
                    }
                }
                .accessibilityLabel("Step \(page + 1) of 3")
                Spacer()
                if page < 2 {
                    SetupTextButton("Skip") { model.finish(bridge: bridge) }
                        .padding(.trailing, 12)
                }
                Button(page < 2 ? "Next" : "Done") { model.nextTourPage() }
                    .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                    .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 18)
        }
    }
}

// MARK: - Tour previews (drawn from the real island's parts)

private struct TourPreview: View {
    let page: Int
    let snapshot: NSImage?
    let cryBehavior: CryBehavior

    var body: some View {
        switch page {
        case 0: calmWings
        case 1: stirringCard
        default: shortcut
        }
    }

    /// The resting island: wings on both sides of a notch.
    private var calmWings: some View {
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                HStack(spacing: 6) {
                    Circle().fill(MiaraPalette.healthDark).frame(width: 6, height: 6)
                    SnapshotThumb(image: snapshot, cornerRadius: 4)
                        .frame(width: 26, height: 17)
                }
                Spacer(minLength: 96)
                HStack(spacing: 6) {
                    Text("42m")
                        .font(MiaraFonts.serif(13))
                        .monospacedDigit()
                        .foregroundStyle(MiaraPalette.charcoalInk)
                    AudioWaveformView(bands: [0.3, 0.55, 0.35], tint: MiaraPalette.charcoalInkMuted.opacity(0.7), maxHeight: 11)
                }
            }
            .padding(.horizontal, 11)
            .frame(width: 236, height: 30)
            .background(
                UnevenRoundedRectangle(topLeadingRadius: 0, bottomLeadingRadius: 11, bottomTrailingRadius: 11, topTrailingRadius: 0, style: .continuous)
                    .fill(MiaraPalette.bezelBlack)
            )
            Spacer(minLength: 0)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .accessibilityHidden(true)
    }

    /// The grown island when the baby stirs.
    private var stirringCard: some View {
        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 7) {
                SnapshotThumb(image: snapshot, cornerRadius: 7)
                    .frame(height: 40)
                    .overlay(
                        RoundedRectangle(cornerRadius: 7, style: .continuous)
                            .strokeBorder(MiaraPalette.daylightDark.opacity(0.5), lineWidth: 0.75)
                    )
                HStack(spacing: 6) {
                    AudioWaveformView(bands: [0.5, 0.9, 0.6, 0.4], tint: MiaraPalette.daylightDark, maxHeight: 11)
                    Text("Stirring")
                        .font(MiaraFonts.sans(12, weight: .semibold))
                        .foregroundStyle(MiaraPalette.daylightDark)
                    Spacer()
                    Text("Listen")
                        .font(MiaraFonts.sans(11.5, weight: .semibold))
                        .foregroundStyle(MiaraPalette.onPrimaryDark)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(MiaraPalette.paleOlive, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                }
            }
            .padding(.top, 16)
            .padding(.horizontal, 10)
            .padding(.bottom, 10)
            .frame(width: 236)
            .background(
                UnevenRoundedRectangle(topLeadingRadius: 0, bottomLeadingRadius: 14, bottomTrailingRadius: 14, topTrailingRadius: 0, style: .continuous)
                    .fill(MiaraPalette.standGround)
                    .overlay(
                        UnevenRoundedRectangle(topLeadingRadius: 0, bottomLeadingRadius: 14, bottomTrailingRadius: 14, topTrailingRadius: 0, style: .continuous)
                            .strokeBorder(MiaraPalette.daylightDark.opacity(0.4), lineWidth: 0.75)
                    )
            )
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .accessibilityHidden(true)
    }

    private var shortcut: some View {
        HStack(spacing: 8) {
            KeyCap("⌥")
            KeyCap("⌘")
            KeyCap("N")
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .accessibilityHidden(true)
    }
}

private struct KeyCap: View {
    let label: String
    init(_ label: String) { self.label = label }

    var body: some View {
        Text(label)
            .font(MiaraFonts.sans(18, weight: .medium))
            .foregroundStyle(MiaraPalette.charcoalInk)
            .frame(width: 44, height: 40)
            .background(MiaraPalette.charcoalMuted, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 9, style: .continuous)
                    .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.75)
            )
    }
}

// MARK: - Shared controls

/// A shell command shown in monospace with a one-click Copy.
struct CommandBox: View {
    let command: String
    var wraps = false
    @State private var copied = false

    var body: some View {
        HStack(spacing: 10) {
            Text(command)
                .font(.system(size: 12, design: .monospaced))
                .foregroundStyle(MiaraPalette.charcoalInk)
                .textSelection(.enabled)
                .lineLimit(wraps ? nil : 1)
                .fixedSize(horizontal: false, vertical: wraps)
                .truncationMode(.middle)
            Spacer(minLength: 8)
            Button(copied ? "Copied" : "Copy") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(command, forType: .string)
                copied = true
                Task { try? await Task.sleep(for: .seconds(2)); copied = false }
            }
            .buttonStyle(.plain)
            .font(MiaraFonts.sans(12, weight: .semibold))
            .foregroundStyle(MiaraPalette.paleOlive)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, wraps ? 8 : 0)
        .frame(minHeight: 32)
        .background(MiaraPalette.charcoalGreen, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.75)
        )
    }
}

struct SnapshotThumb: View {
    let image: NSImage?
    var cornerRadius: CGFloat = 8

    var body: some View {
        ZStack {
            MiaraPalette.charcoalSurface
            if let image {
                Image(nsImage: image)
                    .resizable()
                    .aspectRatio(contentMode: .fill)
            } else {
                Image(systemName: "moon.fill")
                    .font(.system(size: 10))
                    .foregroundStyle(MiaraPalette.charcoalInkMuted.opacity(0.5))
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: cornerRadius, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                .strokeBorder(MiaraPalette.paleOlive.opacity(0.22), lineWidth: 0.5)
        )
    }
}

private struct SetupDivider: View {
    var body: some View {
        Rectangle()
            .fill(MiaraPalette.charcoalHairline.opacity(0.65))
            .frame(height: 0.5)
    }
}

private struct SetupSegmented: View {
    @Binding var selection: CryBehavior
    let options: [(CryBehavior, String)]

    var body: some View {
        HStack(spacing: 2) {
            ForEach(options, id: \.0) { value, label in
                let selected = selection == value
                Button {
                    selection = value
                } label: {
                    Text(label)
                        .font(MiaraFonts.sans(12.5, weight: selected ? .semibold : .medium))
                        .foregroundStyle(selected ? MiaraPalette.charcoalInk : MiaraPalette.charcoalInkMuted)
                        .frame(maxWidth: .infinity)
                        .frame(height: 28)
                        .background(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .fill(selected ? MiaraPalette.paleOlive.opacity(0.2) : Color.clear)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .strokeBorder(selected ? MiaraPalette.paleOlive.opacity(0.45) : Color.clear, lineWidth: 0.5)
                        )
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(selected ? .isSelected : [])
            }
        }
        .padding(2)
        .background(MiaraPalette.charcoalGreen, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 9, style: .continuous)
                .strokeBorder(MiaraPalette.charcoalHairline.opacity(0.6), lineWidth: 0.5)
        )
        .animation(.easeOut(duration: 0.15), value: selection)
    }
}

struct SetupToggleRow: View {
    let title: String
    let detail: String?
    @Binding var isOn: Bool
    var compact: Bool = false

    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(MiaraFonts.sans(compact ? 12 : 13, weight: compact ? .regular : .medium))
                    .foregroundStyle(compact ? MiaraPalette.charcoalInkMuted : MiaraPalette.charcoalInk)
                if let detail {
                    Text(detail)
                        .font(MiaraFonts.sans(12))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 8)
            Toggle(title, isOn: $isOn)
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.small)
                .tint(MiaraPalette.paleOlive)
        }
    }
}

struct SetupField: View {
    let placeholder: String
    @Binding var text: String
    var secure: Bool = false

    var body: some View {
        Group {
            if secure {
                SecureField(placeholder, text: $text)
            } else {
                TextField(placeholder, text: $text)
            }
        }
        .textFieldStyle(.plain)
        .font(MiaraFonts.sans(12.5))
        .foregroundStyle(MiaraPalette.charcoalInk)
        .padding(.horizontal, 10)
        .frame(height: 32)
        .background(MiaraPalette.charcoalGreen, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.75)
        )
    }
}

struct SetupTextButton: View {
    let title: String
    let action: () -> Void
    init(_ title: String, action: @escaping () -> Void) {
        self.title = title
        self.action = action
    }

    var body: some View {
        Button(title, action: action)
            .buttonStyle(.plain)
            .font(MiaraFonts.sans(12.5, weight: .medium))
            .foregroundStyle(MiaraPalette.charcoalInkMuted)
    }
}

struct SetupPrimaryButtonStyle: ButtonStyle {
    let fullWidth: Bool
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(MiaraFonts.sans(13, weight: .semibold))
            .foregroundStyle(MiaraPalette.onPrimaryDark)
            .frame(maxWidth: fullWidth ? .infinity : nil)
            .frame(height: 32)
            .padding(.horizontal, 14)
            .background(MiaraPalette.paleOlive, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
            .opacity(isEnabled ? (configuration.isPressed ? 0.85 : 1.0) : 0.45)
            .scaleEffect(configuration.isPressed ? 0.98 : 1.0)
            .animation(.easeOut(duration: 0.12), value: configuration.isPressed)
    }
}


extension SetupStep {
    var isOnThisMac: Bool {
        switch self {
        case .macSignIn, .macCode, .macMiaraOffer, .macMiaraApprove, .macChooseChild, .macStarting, .macRunning, .macDownloadFailed: return true
        default: return false
        }
    }

    /// Steps that keep looking for a bridge and carry on when one answers.
    var isWatching: Bool {
        switch self {
        case .otherComputer, .codingAgent: return true
        default: return false
        }
    }
}

/// Shown after setup when macOS holds the login item for approval. Closes by itself once it's on.
private struct LoginItemApprovalView: View {
    let onDone: () -> Void
    @State private var approved = LoginItemController.isEnabled
    private let poll = Timer.publish(every: 1, on: .main, in: .common).autoconnect()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(approved ? "Nanit Notch opens at login" : "Let Nanit Notch open at login")
                .font(MiaraFonts.serif(20))
                .foregroundStyle(MiaraPalette.charcoalInk)
            Text(
                approved
                    ? "It will be in your menu bar every time this Mac starts."
                    : "macOS asks first. In Login Items, turn on Nanit Notch."
            )
            .font(MiaraFonts.sans(12.5))
            .foregroundStyle(MiaraPalette.charcoalInkMuted)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.top, 6)
            HStack {
                if !approved {
                    Button("Not now", action: onDone)
                        .buttonStyle(.plain)
                        .font(MiaraFonts.sans(12.5, weight: .medium))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                }
                Spacer()
                Button(approved ? "Done" : "Open Login Items") {
                    if approved { onDone() } else { LoginItemController.openSystemSettings() }
                }
                .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 18)
        }
        .onReceive(poll) { _ in
            let now = LoginItemController.isEnabled
            if now && !approved {
                approved = true
                Task { try? await Task.sleep(for: .seconds(1.5)); onDone() }
            }
        }
    }
}
