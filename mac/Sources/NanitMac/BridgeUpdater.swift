import Foundation
import NanitMacCore

/// Updates an older bridge after the parent says yes, and keeps going if they close the island.
/// A bridge with its own updater is asked to do it; one this app installed before updaters existed
/// is updated from here, with the new release's own `updater.py`.
@MainActor
final class BridgeUpdater: ObservableObject {
    @Published private(set) var phase: BridgeUpdatePhase?
    private var task: Task<Void, Never>?

    private static let waitingKey = "NanitBridgeUpdateWaiting"
    private static let askedKey = "NanitBridgeUpdateAsked"

    /// They said yes during a nap and this app is the one that has to do it.
    static var isWaiting: Bool { UserDefaults.standard.bool(forKey: waitingKey) }
    /// "Not now" holds until the next app version.
    static var declined: Bool { UserDefaults.standard.string(forKey: askedKey) == BridgeInstaller.appVersion }
    static func decline() { UserDefaults.standard.set(BridgeInstaller.appVersion, forKey: askedKey) }

    var isBusy: Bool { task != nil }

    static func plan(for bridge: DiscoveredBridge) -> BridgeUpdatePlan {
        guard let status = bridge.status else { return .none }
        return BridgeUpdatePlan.decide(
            status: status, appVersion: BridgeInstaller.appVersion,
            isLocalMac: bridge.isLocalMac, installedByApp: BridgeInstaller.isRunningFromAppFolder
        )
    }

    func start(_ bridge: DiscoveredBridge) {
        guard task == nil else { return }
        let plan = Self.plan(for: bridge)
        task = Task { [weak self] in
            guard let self else { return }
            switch plan {
            case .askBridge: await self.askBridge(bridge)
            case .installHere: await self.installHere(bridge)
            case .showCommand: await self.watchForCommand(bridge)
            case .none: self.phase = .done
            }
            self.task = nil
        }
    }

    /// Stops watching for the pasted command. An update that has started is never cut short.
    func stopWatching() {
        guard phase == .otherComputer else { return }
        task?.cancel()
        task = nil
        phase = nil
    }

    // MARK: The bridge updates itself

    private func askBridge(_ bridge: DiscoveredBridge) async {
        let client = BridgeClient(config: bridge.endpoint)
        let before = bridge.status?.version
        phase = .updating(.preparing)
        // Finds the address that answers before anything is posted to it.
        _ = try? await client.fetchStatus()
        guard (try? await client.setUpdate(["auto": true, "now": true])) != nil else {
            phase = .failed("The bridge didn’t answer. Check that it’s running and try again.")
            return
        }
        var deadline = Date().addingTimeInterval(8 * 60)
        var misses = 0
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(3))
            if let status = try? await client.fetchStatus().0 {
                if BridgeVersion.isOlder(before, than: status.version ?? "") {
                    phase = .done
                    return
                }
                if misses >= 2 {  // it was down, and came back on the old version
                    phase = .failed(Self.wentBack)
                    return
                }
                misses = 0
                switch status.update?.state {
                case "waiting":
                    // The bridge has it from here, even if this app quits.
                    phase = .waiting(asleep: status.sleepingBaby?.name)
                    deadline = Date().addingTimeInterval(8 * 60)
                case "failed", "unsupported":
                    phase = .failed(status.update?.message ?? "The bridge is still on the old version. The camera is on.")
                    return
                case "installing":
                    phase = .updating(.preparing)
                default:
                    if let message = status.update?.message {  // a version it already gave up on
                        phase = .failed(message)
                        return
                    }
                }
            } else {
                misses += 1
                if misses >= 2 { phase = .updating(.restarting) }
            }
            if Date() > deadline {
                phase = .failed("The bridge is taking longer than expected. It may still finish on its own.")
                return
            }
        }
    }

    private static let wentBack = "The new version didn’t start, so the bridge went back to the old one. The camera is on."

    // MARK: This app updates it

    private func installHere(_ bridge: DiscoveredBridge) async {
        let client = BridgeClient(config: bridge.endpoint)
        UserDefaults.standard.set(true, forKey: Self.waitingKey)
        // No babies listed means the bridge has just started and doesn't know yet who is asleep.
        while let status = try? await client.fetchStatus().0, status.babies.isEmpty || status.sleepingBaby != nil {
            if let baby = status.sleepingBaby { phase = .waiting(asleep: baby.name) }
            try? await Task.sleep(for: .seconds(status.babies.isEmpty ? 3 : 30))
            if Task.isCancelled { return }
        }
        defer { UserDefaults.standard.removeObject(forKey: Self.waitingKey) }
        phase = .updating(.downloading(0))
        do {
            let version = try await BridgeInstaller.updateRunningBridge { [weak self] fraction in
                Task { @MainActor in
                    if case .updating(.downloading) = self?.phase { self?.phase = .updating(.downloading(fraction)) }
                }
            } willInstall: { [weak self] in
                self?.phase = .updating(.preparing)
            } willRestart: { [weak self] in
                self?.phase = .updating(.restarting)
            }
            // Three starts a minute apart is how long the bridge takes to give up on a bad version.
            let deadline = Date().addingTimeInterval(5 * 60)
            while Date() < deadline {
                try? await Task.sleep(for: .seconds(2))
                guard let status = try? await client.fetchStatus().0 else { continue }
                if status.version == version { phase = .done; return }
                if BridgeInstaller.installedVersion != version { phase = .failed(Self.wentBack); return }
            }
            phase = .failed("The bridge is taking longer than expected. It may still finish on its own.")
        } catch {
            phase = .failed((error as? BridgeInstallError)?.message ?? "The bridge is still on the old version. The camera is on.")
        }
    }

    // MARK: They run the command

    private func watchForCommand(_ bridge: DiscoveredBridge) async {
        let client = BridgeClient(config: bridge.endpoint)
        phase = .otherComputer
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(5))
            if Task.isCancelled { return }
            if let status = try? await client.fetchStatus().0, let version = status.version,
               !BridgeVersion.isOlder(version, than: BridgeInstaller.appVersion) {
                phase = .done
                return
            }
        }
    }
}
