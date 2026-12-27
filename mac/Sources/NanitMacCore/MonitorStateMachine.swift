import Foundation

public enum AlertKind: Equatable, Sendable {
    case motion
    case crying
}

public enum MonitorPresentation: Equatable, Sendable {
    case hidden
    case calm
    case alert(AlertKind)
    case expanded
    case pinned
    case bridgeOffline(retryInSeconds: Int)
    case cameraSleepMode
}

public struct AudioSample: Equatable, Sendable {
    public let rms: Double
    public let bands: [Double]

    public init(rms: Double, bands: [Double]) {
        self.rms = max(0, min(1, rms))
        self.bands = bands
    }

    public static let silent = AudioSample(rms: 0, bands: [0.08, 0.14, 0.10, 0.08, 0.06])
}

/// Pure, deterministic state machine governing Option 1 (Notch-fused quiet island)
/// plus moveable Pinned PiP mode and safe crying auto-unmute.
public struct MonitorStateMachine: Equatable, Sendable {
    public struct Config: Equatable, Sendable {
        public var alertSettleSeconds: TimeInterval
        public var cryingSustainedSeconds: TimeInterval
        public var autoUnmuteCountdownSeconds: TimeInterval
        public var stayMutedSuppressionSeconds: TimeInterval
        public var cryRMSThreshold: Double
        public var soundActivityRMSThreshold: Double
        public var motionThreshold: Double

        public init(
            alertSettleSeconds: TimeInterval = 12.0,
            cryingSustainedSeconds: TimeInterval = 2.5,
            autoUnmuteCountdownSeconds: TimeInterval = 5.0,
            stayMutedSuppressionSeconds: TimeInterval = 300.0,
            cryRMSThreshold: Double = 0.24,
            soundActivityRMSThreshold: Double = 0.11,
            motionThreshold: Double = 0.06
        ) {
            self.alertSettleSeconds = alertSettleSeconds
            self.cryingSustainedSeconds = cryingSustainedSeconds
            self.autoUnmuteCountdownSeconds = autoUnmuteCountdownSeconds
            self.stayMutedSuppressionSeconds = stayMutedSuppressionSeconds
            self.cryRMSThreshold = cryRMSThreshold
            self.soundActivityRMSThreshold = soundActivityRMSThreshold
            self.motionThreshold = motionThreshold
        }
    }

    public let config: Config

    public private(set) var bridgeConnected: Bool = false
    public private(set) var retryInSeconds: Int = 5
    public private(set) var lastBridgeError: String?
    public private(set) var baby: BabyMonitorStatus?
    public private(set) var manualWatch: Bool = false
    public private(set) var dismissedForSleepKey: String?
    public private(set) var isHovering: Bool = false
    public private(set) var isPinned: Bool = false
    public private(set) var isMuted: Bool = true
    public private(set) var volume: Double = 0.65

    public private(set) var activeAlert: AlertKind?
    public private(set) var lastAlertActivityAt: Date?
    public private(set) var cryingStartedAt: Date?
    public private(set) var autoUnmuteDeadline: Date?
    public private(set) var stayMutedUntil: Date?
    public private(set) var audio: AudioSample = .silent

    /// Steady room sound (white noise, a fan) the monitor learns and ignores.
    public private(set) var noiseFloor: Double?
    private var noiseSamples: Int = 0
    private var audioStartedAt: Date?
    private var soundActivityStartedAt: Date?
    private var recentMotionHits: [Date] = []

    public private(set) var cryBehavior: CryBehavior = .autoUnmute
    /// True when "Only on home Wi-Fi" is on and this Mac is away from home.
    public private(set) var awayFromHome: Bool = false
    public private(set) var snoozedUntil: Date?

    public init(config: Config = Config()) {
        self.config = config
    }

    public var currentSleepKey: String? {
        guard let baby, baby.napActive else { return nil }
        if let start = baby.sleepStartedAt {
            return "\(baby.babyUID):\(Int(start.timeIntervalSince1970))"
        }
        return "\(baby.babyUID):active"
    }

    public var isDismissedForCurrentNap: Bool {
        guard let key = currentSleepKey, let dismissed = dismissedForSleepKey else { return false }
        return key == dismissed
    }

    public var isSnoozed: Bool { snoozedUntil != nil }

    /// Naps don't open the monitor while snoozed or away from home; Watch live still works.
    public var autoOpenSuppressed: Bool { isSnoozed || awayFromHome }

    public var shouldShowMonitor: Bool {
        if manualWatch { return true }
        if autoOpenSuppressed { return false }
        guard let baby else { return false }
        return baby.napActive && !isDismissedForCurrentNap
    }

    public var shouldConnectStream: Bool {
        guard shouldShowMonitor, bridgeConnected else { return false }
        if baby?.cameraSleepMode == true { return false }
        return baby?.videoCapable ?? true
    }

    public func autoUnmuteSecondsRemaining(now: Date) -> Int? {
        guard let deadline = autoUnmuteDeadline, isMuted else { return nil }
        let rem = deadline.timeIntervalSince(now)
        guard rem > 0 else { return 0 }
        return Int(ceil(rem))
    }

    public func autoUnmuteProgress(now: Date) -> Double {
        guard let deadline = autoUnmuteDeadline, isMuted else { return 0 }
        let total = max(0.1, config.autoUnmuteCountdownSeconds)
        let rem = max(0, min(total, deadline.timeIntervalSince(now)))
        return 1.0 - (rem / total)
    }

    public var presentationMode: MonitorPresentation {
        guard shouldShowMonitor else {
            return .hidden
        }
        if !bridgeConnected {
            return .bridgeOffline(retryInSeconds: retryInSeconds)
        }
        if baby?.cameraSleepMode == true {
            return .cameraSleepMode
        }
        if isPinned {
            return .pinned
        }
        if isHovering {
            return .expanded
        }
        if let activeAlert {
            return .alert(activeAlert)
        }
        return .calm
    }

    // MARK: - Mutations

    public mutating func applyBridgeStatus(_ response: BridgeStatusResponse, now: Date) {
        bridgeConnected = true
        retryInSeconds = 5
        lastBridgeError = nil

        let previousKey = currentSleepKey
        let chosen = response.babies.first(where: { $0.napActive }) ?? response.babies.first
        baby = chosen

        // When a brand-new nap begins, clear any prior dismissal and auto-reset mute safety.
        let newKey = currentSleepKey
        if newKey != previousKey {
            if newKey != nil {
                dismissedForSleepKey = nil
            } else {
                // Nap ended — clear pinned/alert/manual-free state cleanly.
                if !manualWatch {
                    isPinned = false
                    isHovering = false
                    activeAlert = nil
                    autoUnmuteDeadline = nil
                    cryingStartedAt = nil
                    isMuted = true
                }
            }
        }

        if let chosen, chosen.motionActive {
            recordMotion(at: now)
        }
        if let chosen, chosen.soundActive {
            recordSoundHint(at: now)
        }
    }

    public mutating func markBridgeOffline(retryInSeconds: Int, reason: String? = nil) {
        bridgeConnected = false
        self.retryInSeconds = max(1, retryInSeconds)
        self.lastBridgeError = reason
        autoUnmuteDeadline = nil
        cryingStartedAt = nil
    }

    public mutating func setManualWatch(_ enabled: Bool) {
        manualWatch = enabled
        if enabled {
            dismissedForSleepKey = nil
        } else {
            isPinned = false
            isHovering = false
            activeAlert = nil
            autoUnmuteDeadline = nil
            cryingStartedAt = nil
            isMuted = true
        }
    }

    public mutating func toggleManualWatch() {
        if shouldShowMonitor {
            dismissMonitor()
        } else {
            setManualWatch(true)
        }
    }

    /// Dismiss hides the Mac monitor for the current nap only — never alters Miara's sleep log.
    public mutating func dismissMonitor() {
        if let key = currentSleepKey {
            dismissedForSleepKey = key
        }
        manualWatch = false
        isPinned = false
        isHovering = false
        activeAlert = nil
        autoUnmuteDeadline = nil
        cryingStartedAt = nil
        isMuted = true
    }

    public mutating func setHovering(_ hovering: Bool) {
        isHovering = hovering
    }

    public mutating func setPinned(_ pinned: Bool) {
        isPinned = pinned
        if !pinned {
            isHovering = false
        }
    }

    public mutating func togglePinned() {
        setPinned(!isPinned)
    }

    public mutating func listen() {
        isMuted = false
        autoUnmuteDeadline = nil
        cryingStartedAt = nil
        stayMutedUntil = nil
    }

    public mutating func mute() {
        isMuted = true
        autoUnmuteDeadline = nil
        cryingStartedAt = nil
    }

    /// Cancels an active auto-unmute countdown and keeps audio muted for the suppression window.
    public mutating func stayMuted(now: Date) {
        isMuted = true
        autoUnmuteDeadline = nil
        cryingStartedAt = nil
        stayMutedUntil = now.addingTimeInterval(config.stayMutedSuppressionSeconds)
    }

    public mutating func setCryBehavior(_ behavior: CryBehavior) {
        cryBehavior = behavior
        if behavior == .stayMuted {
            autoUnmuteDeadline = nil
        }
    }

    public mutating func setAwayFromHome(_ away: Bool) {
        guard away != awayFromHome else { return }
        awayFromHome = away
        if away && !manualWatch {
            resetQuietState()
        }
    }

    /// Keeps the monitor closed and silent until `until`, and closes it if it's open.
    public mutating func snooze(until: Date) {
        snoozedUntil = until
        manualWatch = false
        resetQuietState()
    }

    public mutating func resumeAlerts() {
        snoozedUntil = nil
    }

    private mutating func resetQuietState() {
        isPinned = false
        isHovering = false
        activeAlert = nil
        autoUnmuteDeadline = nil
        cryingStartedAt = nil
        isMuted = true
    }

    public mutating func setVolume(_ value: Double) {
        volume = max(0, min(1, value))
    }

    public mutating func recordMotion(at now: Date) {
        guard shouldShowMonitor else { return }
        lastAlertActivityAt = now
        if activeAlert != .crying {
            activeAlert = .motion
        }
    }

    /// Frame-difference motion from the live video. One noisy frame (night-vision grain,
    /// compression) isn't stirring: it takes 3 frames over the threshold within 2.5s.
    /// A frame where most pixels change is a lighting or night-vision switch, not the baby.
    public mutating func recordVideoMotionScore(_ score: Double, at now: Date) {
        guard score >= config.motionThreshold, score <= 0.5 else { return }
        recentMotionHits.append(now)
        recentMotionHits.removeAll { now.timeIntervalSince($0) > 2.5 }
        if recentMotionHits.count >= 3 {
            recordMotion(at: now)
        }
    }

    /// Nanit's own sound alert fires for any noise, white noise included: it counts as
    /// stirring, never as crying. Crying comes only from sustained loud live audio.
    public mutating func recordSoundHint(at now: Date) {
        recordMotion(at: now)
    }

    public mutating func recordSoundAlert(at now: Date) {
        guard shouldShowMonitor else { return }
        lastAlertActivityAt = now
        activeAlert = .crying
        maybeStartAutoUnmuteCountdown(now: now)
    }

    public mutating func recordAudioSample(_ sample: AudioSample, at now: Date) {
        audio = sample
        let floor = updateNoiseFloor(with: sample.rms)
        if audioStartedAt == nil { audioStartedAt = now }
        guard shouldShowMonitor else { return }
        // The first 3s of audio only teach the room's steady sound.
        if let started = audioStartedAt, now.timeIntervalSince(started) < 3 { return }
        let overFloor = sample.rms - floor

        if sample.rms >= config.cryRMSThreshold && overFloor >= 0.16 {
            soundActivityStartedAt = nil
            lastAlertActivityAt = now
            activeAlert = .crying
            if cryingStartedAt == nil {
                cryingStartedAt = now
            } else if let started = cryingStartedAt,
                      now.timeIntervalSince(started) >= config.cryingSustainedSeconds {
                maybeStartAutoUnmuteCountdown(now: now)
            }
        } else {
            // Sound clearly above the room's steady noise for 1.2s counts as stirring.
            if sample.rms >= config.soundActivityRMSThreshold && overFloor >= 0.10 {
                if soundActivityStartedAt == nil {
                    soundActivityStartedAt = now
                } else if let started = soundActivityStartedAt, now.timeIntervalSince(started) >= 1.2 {
                    lastAlertActivityAt = now
                    if activeAlert == nil {
                        activeAlert = .motion
                    }
                }
            } else {
                soundActivityStartedAt = nil
            }
            cryingStartedAt = nil
            // If crying stopped before countdown finished, cancel auto-unmute cleanly.
            if let deadline = autoUnmuteDeadline, now < deadline, overFloor < 0.10 {
                autoUnmuteDeadline = nil
            }
        }
    }

    public mutating func tick(now: Date) {
        if let until = snoozedUntil, now >= until {
            snoozedUntil = nil
        }

        if let deadline = autoUnmuteDeadline, isMuted, now >= deadline {
            isMuted = false
            autoUnmuteDeadline = nil
            cryingStartedAt = nil
        }

        if let last = lastAlertActivityAt,
           activeAlert != nil,
           now.timeIntervalSince(last) >= config.alertSettleSeconds {
            activeAlert = nil
            autoUnmuteDeadline = nil
            cryingStartedAt = nil
        }
    }

    /// Learns the room's steady sound. It follows quiet quickly, rises slowly, and never
    /// rises during sound well above it, so a long cry isn't learned as background.
    private mutating func updateNoiseFloor(with rms: Double) -> Double {
        guard let current = noiseFloor else {
            noiseFloor = min(rms, 0.08)
            noiseSamples = 1
            return noiseFloor!
        }
        noiseSamples += 1
        let warmingUp = noiseSamples < 60 // about 4s of audio
        let next: Double
        if rms < current {
            next = current * 0.9 + rms * 0.1
        } else if rms - current < 0.10 || warmingUp {
            next = current * (warmingUp ? 0.85 : 0.995) + rms * (warmingUp ? 0.15 : 0.005)
        } else {
            next = current
        }
        noiseFloor = next
        return next
    }

    private mutating func maybeStartAutoUnmuteCountdown(now: Date) {
        guard isMuted, cryBehavior == .autoUnmute else { return }
        if let suppressed = stayMutedUntil, now < suppressed {
            return
        }
        if autoUnmuteDeadline == nil {
            autoUnmuteDeadline = now.addingTimeInterval(config.autoUnmuteCountdownSeconds)
        }
    }
}
