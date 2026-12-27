import AppKit
import Combine
import Foundation
import NanitMacCore
import Network

@MainActor
public final class MonitorAppModel: ObservableObject {
    @Published public private(set) var state = MonitorStateMachine() {
        didSet { closeSettingsIfCardClosed() }
    }
    @Published public private(set) var now = Date()
    @Published public private(set) var streamPhase: StreamPhase = .idle
    /// °F unless the parent picked °C here or the family's Miara units are metric.
    @Published public private(set) var useFahrenheit: Bool =
        TemperaturePreference.useFahrenheit(choice: TemperaturePreference.storedChoice(), bridgeUnit: nil)
    private var bridgeTemperatureUnit: String?

    @Published public private(set) var endpoint: BridgeEndpointConfig
    @Published public private(set) var activeBaseURLString: String
    @Published public private(set) var preferences: MonitorPreferences
    /// The bridge's latest answer, and what it says about updating itself (nil on older bridges).
    @Published public private(set) var lastStatus: BridgeStatusResponse?
    @Published public private(set) var bridgeUpdate: BridgeUpdateInfo?
    /// True while the first-run setup island is on screen; the monitor island stays out of its way.
    @Published public var setupActive: Bool = false
    /// The open card is showing its settings instead of the camera. Closing the card closes them.
    @Published public var showingSettings: Bool = false
    private func closeSettingsIfCardClosed() {
        switch state.presentationMode {
        case .expanded, .pinned: break
        default: if showingSettings { showingSettings = false }
        }
    }
    public let player: WebRTCPlayerController

    private var bridgeClient: BridgeClient
    private var tickTimer: Timer?
    private var hoverOutTask: Task<Void, Never>?
    private var cancellables: Set<AnyCancellable> = []
    private let pathMonitor = NWPathMonitor()

    private static let snoozeKey = "NanitSnoozedUntil"

    public init(endpoint: BridgeEndpointConfig = BridgeEndpointConfig()) {
        self.preferences = MonitorPreferences.load()
        self.endpoint = endpoint
        self.activeBaseURLString = endpoint.baseURLString
        self.bridgeClient = BridgeClient(config: endpoint)
        self.player = WebRTCPlayerController()

        player.$streamPhase
            .receive(on: RunLoop.main)
            .sink { [weak self] phase in
                self?.streamPhase = phase
            }
            .store(in: &cancellables)

        player.onAudioSample = { [weak self] sample in
            guard let self else { return }
            let t = Date()
            let wasMuted = self.state.isMuted
            self.state.recordAudioSample(sample, at: t)
            if self.state.isMuted != wasMuted {
                self.syncPlayerAudio()
            }
        }

        player.onMotionScore = { [weak self] score in
            guard let self else { return }
            self.state.recordVideoMotionScore(score, at: Date())
        }

        state.setCryBehavior(preferences.cryBehavior)
        if let until = UserDefaults.standard.object(forKey: Self.snoozeKey) as? Date, until > Date() {
            state.snooze(until: until)
        }

        pathMonitor.pathUpdateHandler = { [weak self] _ in
            Task { @MainActor in
                self?.refreshHomeNetwork()
            }
        }
        pathMonitor.start(queue: DispatchQueue(label: "com.getmiara.nanitmac.path"))
    }

    public func start() {
        bridgeClient.startListening(
            onEvent: { [weak self] event in
                Task { @MainActor in
                    self?.handleBridgeEvent(event)
                }
            },
            onEndpointResolved: { [weak self] resolved in
                Task { @MainActor in
                    self?.activeBaseURLString = resolved.baseURLString
                    self?.refreshHomeNetwork()
                }
            },
            onOffline: { [weak self] retryIn, reason in
                Task { @MainActor in
                    self?.state.markBridgeOffline(retryInSeconds: retryIn, reason: reason)
                    self?.refreshHomeNetwork()
                    self?.syncPlayerConnection()
                }
            }
        )

        tickTimer?.invalidate()
        tickTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.onTick()
            }
        }
    }

    public func stop() {
        tickTimer?.invalidate()
        tickTimer = nil
        hoverOutTask?.cancel()
        hoverOutTask = nil
        bridgeClient.stopListening()
        player.disconnect()
        player.teardownHandler()
    }

    private func onTick() {
        let t = Date()
        now = t
        let wasMuted = state.isMuted
        let wasSnoozed = state.isSnoozed
        state.tick(now: t)
        if state.isMuted != wasMuted {
            syncPlayerAudio()
        }
        if wasSnoozed && !state.isSnoozed {
            UserDefaults.standard.removeObject(forKey: Self.snoozeKey)
        }
        syncPlayerConnection()
    }

    private func handleBridgeEvent(_ event: BridgeEvent) {
        let t = Date()
        now = t
        switch event {
        case .status(let response):
            applyUnits(response.units)
            let wasConnected = state.bridgeConnected
            state.applyBridgeStatus(response, now: t)
            bridgeUpdate = response.update
            lastStatus = response
            if !wasConnected { refreshHomeNetwork() }
        case .motion(_, let at):
            state.recordMotion(at: max(at, t))
        case .sound(_, let at):
            state.recordSoundHint(at: max(at, t))
        case .pong:
            break
        }
        syncPlayerConnection()
        syncPlayerAudio()
    }

    private func syncPlayerConnection() {
        if state.shouldConnectStream, let uid = state.baby?.babyUID {
            player.ensureConnected(
                baseURL: activeBaseURLString,
                babyUID: uid,
                token: endpoint.token
            )
        } else {
            player.disconnect()
        }
    }

    public func updateEndpoint(_ newConfig: BridgeEndpointConfig) {
        UserDefaults.standard.set(newConfig.baseURLString, forKey: "NanitBridgeURL")
        if newConfig.fallbackURLStrings.isEmpty {
            UserDefaults.standard.removeObject(forKey: "NanitBridgeFallbacks")
        } else {
            UserDefaults.standard.set(newConfig.fallbackURLStrings.joined(separator: ","), forKey: "NanitBridgeFallbacks")
        }
        if let tok = newConfig.token {
            UserDefaults.standard.set(tok, forKey: "NanitBridgeToken")
        } else {
            UserDefaults.standard.removeObject(forKey: "NanitBridgeToken")
        }
        bridgeClient.stopListening()
        player.disconnect()
        endpoint = newConfig
        activeBaseURLString = newConfig.baseURLString
        bridgeClient = BridgeClient(config: newConfig)
        start()
    }

    public func updateEndpoint(baseURLString: String, token: String?) {
        let newConfig = BridgeEndpointConfig(
            baseURLString: baseURLString,
            fallbackURLStrings: endpoint.fallbackURLStrings,
            token: token
        )
        updateEndpoint(newConfig)
    }

    private func syncPlayerAudio() {
        player.setNoiseCleanup(preferences.cleanUpNoise)
        player.setAudio(muted: state.isMuted, volume: state.volume)
    }

    // MARK: - Units

    /// The parent's own pick on this Mac; it wins over Miara's units from then on.
    public func setUseFahrenheit(_ on: Bool) {
        UserDefaults.standard.set(on, forKey: TemperaturePreference.choiceKey)
        useFahrenheit = on
    }

    private func applyUnits(_ units: BridgeUnits?) {
        guard let unit = units?.temperature, unit != bridgeTemperatureUnit else { return }
        bridgeTemperatureUnit = unit
        let next = TemperaturePreference.useFahrenheit(choice: TemperaturePreference.storedChoice(), bridgeUnit: unit)
        if next != useFahrenheit { useFahrenheit = next }
    }

    // MARK: - Preferences, home Wi-Fi, snooze

    public func updatePreferences(_ newPrefs: MonitorPreferences) {
        preferences = newPrefs
        newPrefs.save()
        state.setCryBehavior(newPrefs.cryBehavior)
        refreshHomeNetwork()
        syncPlayerAudio()
    }

    public func setKeepBridgeUpdated(_ on: Bool) {
        guard let before = bridgeUpdate else { return }
        bridgeUpdate = BridgeUpdateInfo(auto: on, choice: on ? "on" : "off", latest: before.latest, state: on ? before.state : "idle", message: nil)
        let client = bridgeClient
        Task {
            // If the bridge didn't take it, the switch goes back.
            bridgeUpdate = (try? await client.setUpdate(["auto": on])) ?? before
        }
    }

    public func setCryBehavior(_ behavior: CryBehavior) {
        var p = preferences
        p.cryBehavior = behavior
        updatePreferences(p)
    }

    /// Turning "Only on home Wi-Fi" on while at home also saves this network as home.
    public func setOnlyOnHomeWiFi(_ enabled: Bool) {
        var p = preferences
        p.onlyOnHomeWiFi = enabled
        if enabled && !state.awayFromHome {
            p.homeSubnets = Self.mergedSubnets(p.homeSubnets, HomeNetwork.currentInterfaces().map(\.subnet))
        }
        updatePreferences(p)
    }

    /// Saves the networks this Mac is on now as home.
    public func useCurrentNetworkAsHome() {
        var p = preferences
        p.homeSubnets = Self.mergedSubnets(p.homeSubnets, HomeNetwork.currentInterfaces().map(\.subnet))
        updatePreferences(p)
    }

    public var canSaveCurrentNetwork: Bool {
        !HomeNetwork.currentInterfaces().isEmpty
    }

    private static func mergedSubnets(_ saved: [String], _ current: [IPv4Subnet]) -> [String] {
        var out = saved
        for s in current.map(\.description) where !out.contains(s) {
            out.append(s)
        }
        // Keep the list short: the most recent eight networks.
        return Array(out.suffix(8))
    }

    private func refreshHomeNetwork() {
        let away: Bool
        if preferences.onlyOnHomeWiFi {
            away = !HomeNetwork.isAtHome(
                bridgeURL: activeBaseURLString,
                bridgeConnected: state.bridgeConnected,
                interfaceAddresses: HomeNetwork.currentInterfaces().map(\.address),
                homeSubnets: preferences.homeSubnets.compactMap(IPv4Subnet.init)
            )
        } else {
            away = false
        }
        if away != state.awayFromHome {
            state.setAwayFromHome(away)
            syncPlayerConnection()
            syncPlayerAudio()
        }
    }

    public func snooze(_ preset: SnoozePreset) {
        let until = preset.endDate(from: Date())
        UserDefaults.standard.set(until, forKey: Self.snoozeKey)
        state.snooze(until: until)
        syncPlayerConnection()
        syncPlayerAudio()
    }

    public func resumeAlerts() {
        UserDefaults.standard.removeObject(forKey: Self.snoozeKey)
        state.resumeAlerts()
        syncPlayerConnection()
        syncPlayerAudio()
    }

    // MARK: - User Actions

    public func setHovering(_ hovering: Bool) {
        hoverOutTask?.cancel()
        hoverOutTask = nil
        if hovering {
            state.setHovering(true)
        } else {
            // Brief grace period prevents accidental collapse when cursor grazes the edge.
            hoverOutTask = Task { [weak self] in
                try? await Task.sleep(for: .milliseconds(220))
                guard !Task.isCancelled else { return }
                self?.state.setHovering(false)
            }
        }
    }

    public func toggleManualWatch() {
        state.toggleManualWatch()
        syncPlayerConnection()
        syncPlayerAudio()
    }

    public func watchLiveNow() {
        state.setManualWatch(true)
        syncPlayerConnection()
        syncPlayerAudio()
    }

    public func watchLivePinned() {
        state.setManualWatch(true)
        state.setPinned(true)
        syncPlayerConnection()
        syncPlayerAudio()
    }

    public func dismissMonitor() {
        hoverOutTask?.cancel()
        state.dismissMonitor()
        syncPlayerConnection()
        syncPlayerAudio()
    }

    public func togglePinned() {
        hoverOutTask?.cancel()
        state.togglePinned()
    }

    public func listen() {
        state.listen()
        syncPlayerAudio()
    }

    public func mute() {
        state.mute()
        syncPlayerAudio()
    }

    public func stayMuted() {
        state.stayMuted(now: Date())
        syncPlayerAudio()
    }

    public func setVolume(_ vol: Double) {
        state.setVolume(vol)
        syncPlayerAudio()
    }

    public func retryConnection() {
        Task {
            await bridgeClient.triggerRefresh()
            do {
                let (response, resolved) = try await bridgeClient.fetchStatus()
                activeBaseURLString = resolved.baseURLString
                applyUnits(response.units)
                state.applyBridgeStatus(response, now: Date())
                syncPlayerConnection()
                syncPlayerAudio()
            } catch {
                state.markBridgeOffline(retryInSeconds: 5, reason: error.localizedDescription)
            }
        }
    }
}

#if DEBUG
extension MonitorAppModel {
    /// Preview renderer only: set the state machine directly.
    func debugSetState(_ newState: MonitorStateMachine) {
        state = newState
    }

    func debugSetBridgeUpdate(_ info: BridgeUpdateInfo?) {
        bridgeUpdate = info
    }
}
#endif
