import AppKit
import Combine
import Foundation
import NanitMacCore

@MainActor
public final class MonitorAppModel: ObservableObject {
    @Published public private(set) var state = MonitorStateMachine()
    @Published public private(set) var now = Date()
    @Published public private(set) var streamPhase: StreamPhase = .idle
    @Published public var useFahrenheit: Bool = false

    @Published public private(set) var endpoint: BridgeEndpointConfig
    @Published public private(set) var activeBaseURLString: String
    public let player: WebRTCPlayerController

    private var bridgeClient: BridgeClient
    private var tickTimer: Timer?
    private var hoverOutTask: Task<Void, Never>?
    private var cancellables: Set<AnyCancellable> = []

    public init(endpoint: BridgeEndpointConfig = BridgeEndpointConfig()) {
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
                }
            },
            onOffline: { [weak self] retryIn, reason in
                Task { @MainActor in
                    self?.state.markBridgeOffline(retryInSeconds: retryIn, reason: reason)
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
        state.tick(now: t)
        if state.isMuted != wasMuted {
            syncPlayerAudio()
        }
        syncPlayerConnection()
    }

    private func handleBridgeEvent(_ event: BridgeEvent) {
        let t = Date()
        now = t
        switch event {
        case .status(let response):
            state.applyBridgeStatus(response, now: t)
        case .motion(_, let at):
            state.recordMotion(at: max(at, t))
        case .sound(_, let at):
            state.recordSoundAlert(at: max(at, t))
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
        player.setAudio(muted: state.isMuted, volume: state.volume)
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
                state.applyBridgeStatus(response, now: Date())
                syncPlayerConnection()
                syncPlayerAudio()
            } catch {
                state.markBridgeOffline(retryInSeconds: 5, reason: error.localizedDescription)
            }
        }
    }
}
