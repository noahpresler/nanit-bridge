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
        return MonitorFormatters.roomSummary(tempC: b.roomTempC, humidity: b.humidity)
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
        scanTask = Task { [weak self] in
            guard let self else { return }
            await self.probeCandidate(
                endpoint: BridgeEndpointConfig(host: "127.0.0.1", port: 18492),
                fallbackHostName: "This Mac",
                isLocalMac: true
            )
            try? await Task.sleep(for: .milliseconds(2600))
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

    private func upsert(_ item: DiscoveredBridge) {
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
