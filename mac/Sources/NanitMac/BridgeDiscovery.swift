import Foundation
import NanitMacCore

public struct DiscoveredBridge: Identifiable, Equatable {
    public var id: String { endpoint.baseURLString }
    public let endpoint: BridgeEndpointConfig
    public let hostName: String
    public let isLocalMac: Bool
    public let status: BridgeStatusResponse?
    public let requiresToken: Bool

    public var primaryChildName: String {
        status?.babies.first?.name ?? hostName
    }

    public var roomSummary: String? {
        guard let b = status?.babies.first else { return nil }
        let fahrenheit = TemperaturePreference.useFahrenheit(
            choice: TemperaturePreference.storedChoice(),
            bridgeUnit: status?.units?.temperature
        )
        return MonitorFormatters.roomSummary(tempC: b.roomTempC, humidity: b.humidity, useFahrenheit: fahrenheit)
    }
}

/// Discovers running `nanit-bridge` instances on this Mac (127.0.0.1:18492) and on home Wi-Fi
/// via Bonjour (`_nanit-bridge._tcp.`).
@MainActor
public final class BridgeDiscovery: NSObject, ObservableObject, NetServiceBrowserDelegate, NetServiceDelegate {
    @Published public private(set) var isScanning: Bool = false
    @Published public private(set) var bridges: [DiscoveredBridge] = []
    @Published public private(set) var localNetworkBlocked: Bool = false

    private var browser: NetServiceBrowser?
    private var resolvingServices: [NetService] = []
    private var scanTask: Task<Void, Never>?

    public func startScan() {
        stopScan()
        bridges = []
        localNetworkBlocked = false
        isScanning = true

        // 1. Start Bonjour browse on home Wi-Fi
        let b = NetServiceBrowser()
        b.delegate = self
        browser = b
        b.searchForServices(ofType: "_nanit-bridge._tcp.", inDomain: "local.")

        // 2. Simultaneously probe localhost (127.0.0.1:18492) and stop spinner cleanly after 3.5s
        // 3. Probe online Tailscale peers on the bridge port (Bonjour doesn't cross Tailscale).
        scanTask = Task { [weak self] in
            guard let self else { return }
            let started = Date()
            await self.probeCandidate(
                endpoint: BridgeEndpointConfig(host: "127.0.0.1", port: 18492),
                fallbackHostName: "This Mac",
                isLocalMac: true
            )
            let peers = await Task.detached { TailscalePeers.online() }.value
            // Wait for every peer to answer, but never longer than 6s: a first Tailscale connection
            // can take a few seconds to find a route.
            await withTaskGroup(of: Bool.self) { group in
                for peer in peers.prefix(32) {
                    group.addTask { @MainActor in
                        await self.probeCandidate(
                            endpoint: BridgeEndpointConfig(baseURLString: "http://\(peer.ipv4):18492"),
                            fallbackHostName: peer.name,
                            isLocalMac: false
                        )
                        return false
                    }
                }
                group.addTask {
                    try? await Task.sleep(for: .milliseconds(6000))
                    return true
                }
                var remaining = min(peers.count, 32)
                while remaining > 0, let isTimer = await group.next() {
                    if isTimer { break }
                    remaining -= 1
                }
                group.cancelAll()
            }
            let waited = Date().timeIntervalSince(started)
            if waited < 2.6 {
                try? await Task.sleep(for: .milliseconds(Int((2.6 - waited) * 1000)))
            }
            guard !Task.isCancelled else { return }
            self.isScanning = false
            self.browser?.stop()
        }
    }

    public func stopScan() {
        scanTask?.cancel()
        scanTask = nil
        browser?.stop()
        browser = nil
        resolvingServices.forEach { $0.stop() }
        resolvingServices.removeAll()
        isScanning = false
    }

    public func probeEndpoint(_ endpoint: BridgeEndpointConfig, hostHint: String? = nil) async -> Result<DiscoveredBridge, BridgeClientError> {
        let client = BridgeClient(config: endpoint)
        do {
            let (status, resolved) = try await client.fetchStatus()
            let host = status.hostName ?? hostHint ?? resolved.baseHTTPURL.host ?? "Bridge"
            let found = DiscoveredBridge(
                endpoint: resolved,
                hostName: host,
                isLocalMac: resolved.baseHTTPURL.host == "127.0.0.1",
                status: status,
                requiresToken: false
            )
            return .success(found)
        } catch let err as BridgeClientError {
            if case .network(let msg) = err, msg.localizedCaseInsensitiveContains("Local Network") {
                localNetworkBlocked = true
            }
            return .failure(err)
        } catch {
            return .failure(.network(error.localizedDescription))
        }
    }

    private func probeCandidate(endpoint: BridgeEndpointConfig, fallbackHostName: String, isLocalMac: Bool) async {
        let result = await probeEndpoint(endpoint, hostHint: fallbackHostName)
        switch result {
        case .success(let discovered):
            upsert(discovered)
        case .failure(.unauthorized):
            upsert(
                DiscoveredBridge(
                    endpoint: endpoint,
                    hostName: fallbackHostName,
                    isLocalMac: isLocalMac,
                    status: nil,
                    requiresToken: true
                )
            )
        case .failure:
            break
        }
    }

    private func upsert(_ incoming: DiscoveredBridge) {
        var item = incoming
        // The same computer found twice: this Mac by its own name, or one bridge on both
        // home Wi-Fi and Tailscale. Keep one entry: home address first, the other as fallback.
        if !item.isLocalMac,
           let localName = Host.current().localizedName,
           Self.sameComputer(item.hostName, localName),
           bridges.contains(where: { $0.isLocalMac }) {
            return
        }
        if let idx = bridges.firstIndex(where: { $0.id != item.id && !$0.isLocalMac && !item.isLocalMac && Self.sameComputer($0.hostName, item.hostName) }) {
            let existing = bridges[idx]
            let itemIsHome = item.endpoint.baseHTTPURL.host.map(HomeNetwork.isHomeLANHost) ?? false
            let (primary, secondary) = itemIsHome ? (item, existing) : (existing, item)
            var fallbacks = primary.endpoint.fallbackURLStrings
            for url in [secondary.endpoint.baseURLString] + secondary.endpoint.fallbackURLStrings
            where url != primary.endpoint.baseURLString && !fallbacks.contains(url) {
                fallbacks.append(url)
            }
            item = DiscoveredBridge(
                endpoint: BridgeEndpointConfig(
                    baseURLString: primary.endpoint.baseURLString,
                    fallbackURLStrings: fallbacks,
                    token: primary.endpoint.token ?? secondary.endpoint.token
                ),
                hostName: primary.status?.hostName ?? existing.hostName,
                isLocalMac: false,
                status: primary.status ?? secondary.status,
                requiresToken: primary.status == nil && secondary.status == nil && (primary.requiresToken || secondary.requiresToken)
            )
            bridges.remove(at: idx)
        }
        if let idx = bridges.firstIndex(where: { $0.id == item.id }) {
            bridges[idx] = item
        } else {
            bridges.append(item)
            // Keep "This Mac" first, then alphabetical by child/host name.
            bridges.sort { a, b in
                if a.isLocalMac != b.isLocalMac { return a.isLocalMac }
                return a.primaryChildName.localizedCaseInsensitiveCompare(b.primaryChildName) == .orderedAscending
            }
        }
    }

    /// "Noah’s Mac Mini", "noahs-mac-mini" and "Noahs-Mac-Mini.local" are the same computer.
    static func sameComputer(_ a: String, _ b: String) -> Bool {
        func key(_ s: String) -> String {
            let base = s.lowercased().replacingOccurrences(of: ".local", with: "")
            return String(base.unicodeScalars.filter { CharacterSet.alphanumerics.contains($0) })
        }
        return !key(a).isEmpty && key(a) == key(b)
    }

    // MARK: - NetServiceBrowserDelegate

    public nonisolated func netServiceBrowser(_ browser: NetServiceBrowser, didFind service: NetService, moreComing: Bool) {
        Task { @MainActor in
            service.delegate = self
            resolvingServices.append(service)
            service.resolve(withTimeout: 4.0)
        }
    }

    public nonisolated func netServiceBrowser(_ browser: NetServiceBrowser, didNotSearch errorDict: [String: NSNumber]) {
        Task { @MainActor in
            if let code = errorDict[NetService.errorCode]?.intValue, code == -72008 {
                localNetworkBlocked = true
            }
        }
    }

    // MARK: - NetServiceDelegate

    public nonisolated func netServiceDidResolveAddress(_ sender: NetService) {
        let hostName = sender.hostName?.trimmingCharacters(in: CharacterSet(charactersIn: ".")) ?? ""
        let serviceName = sender.name
        let port = sender.port
        guard !hostName.isEmpty, port > 0 else { return }
        let endpoint = BridgeEndpointConfig(baseURLString: "http://\(hostName):\(port)")
        Task { @MainActor in
            await self.probeCandidate(endpoint: endpoint, fallbackHostName: serviceName, isLocalMac: false)
        }
    }
}

/// Online peers from the Tailscale CLI (`tailscale status --json`), if Tailscale is installed.
enum TailscalePeers {
    struct Peer: Sendable {
        let name: String
        let ipv4: String
    }

    static func online() -> [Peer] {
        let candidates = [
            "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
            "/opt/homebrew/bin/tailscale",
            "/usr/local/bin/tailscale",
        ]
        guard let bin = candidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) else { return [] }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: bin)
        proc.arguments = ["status", "--json"]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do { try proc.run() } catch { return [] }
        let killer = DispatchWorkItem { if proc.isRunning { proc.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + 3, execute: killer)
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        killer.cancel()
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let peers = json["Peer"] as? [String: [String: Any]] else { return [] }
        return peers.values.compactMap { p in
            guard (p["Online"] as? Bool) == true,
                  let ips = p["TailscaleIPs"] as? [String],
                  let v4 = ips.first(where: { $0.contains(".") }) else { return nil }
            let os = (p["OS"] as? String ?? "").lowercased()
            if ["ios", "android", "tvos"].contains(os) { return nil }
            let raw = (p["HostName"] as? String) ?? (p["DNSName"] as? String) ?? v4
            return Peer(name: prettyName(raw), ipv4: v4)
        }
        .sorted { $0.name < $1.name }
    }

    /// "noahs-mac-mini" → "Noahs Mac Mini"-ish; keeps names people recognize.
    private static func prettyName(_ raw: String) -> String {
        let base = raw.split(separator: ".").first.map(String.init) ?? raw
        return base.replacingOccurrences(of: "-", with: " ")
    }
}
