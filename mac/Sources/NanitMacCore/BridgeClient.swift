import Foundation

public struct BridgeEndpointConfig: Equatable, Sendable {
    public let baseURLString: String
    public let fallbackURLStrings: [String]
    public let token: String?

    public init(
        host: String = "127.0.0.1",
        port: Int = 18492,
        fallbackURLStrings: [String] = [],
        token: String? = nil
    ) {
        let primary = "http://\(host):\(port)"
        self.baseURLString = primary
        self.fallbackURLStrings = fallbackURLStrings.map(Self.normalizeURL).filter { $0 != primary }
        self.token = Self.normalizeToken(token)
    }

    public init(
        baseURLString: String,
        fallbackURLStrings: [String] = [],
        token: String? = nil
    ) {
        let primary = Self.normalizeURL(baseURLString)
        self.baseURLString = primary
        var seen = Set([primary])
        var extras: [String] = []
        for raw in fallbackURLStrings {
            let norm = Self.normalizeURL(raw)
            if !norm.isEmpty && seen.insert(norm).inserted {
                extras.append(norm)
            }
        }
        self.fallbackURLStrings = extras
        self.token = Self.normalizeToken(token)
    }

    /// All candidate endpoints to try in priority order (primary first, then fallbacks).
    public var candidateEndpoints: [BridgeEndpointConfig] {
        var list = [BridgeEndpointConfig(baseURLString: baseURLString, token: token)]
        for fb in fallbackURLStrings {
            list.append(BridgeEndpointConfig(baseURLString: fb, token: token))
        }
        return list
    }

    public var baseHTTPURL: URL {
        URL(string: baseURLString) ?? URL(string: "http://127.0.0.1:18492")!
    }

    public var statusURL: URL {
        baseHTTPURL.appendingPathComponent("local/status")
    }

    public var eventsWebSocketURL: URL {
        var comps = URLComponents(url: baseHTTPURL.appendingPathComponent("local/events"), resolvingAgainstBaseURL: false)!
        comps.scheme = (comps.scheme == "https") ? "wss" : "ws"
        if let token {
            comps.queryItems = [URLQueryItem(name: "token", value: token)]
        }
        return comps.url!
    }

    public var refreshURL: URL {
        baseHTTPURL.appendingPathComponent("local/refresh")
    }

    public var webrtcOfferURL: URL {
        baseHTTPURL.appendingPathComponent("local/webrtc/offer")
    }

    public func webrtcSessionURL(sessionID: String) -> URL {
        baseHTTPURL.appendingPathComponent("local/webrtc/\(sessionID)")
    }

    public var updateURL: URL {
        baseHTTPURL.appendingPathComponent("local/update")
    }

    public func snapshotURL(babyUID: String) -> URL {
        baseHTTPURL.appendingPathComponent("local/snapshot/\(babyUID)")
    }

    public func authorizedRequest(url: URL, method: String = "GET") -> URLRequest {
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.cachePolicy = .reloadIgnoringLocalCacheData
        if let token {
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        return req
    }

    private static func normalizeURL(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        if trimmed.hasPrefix("http://") || trimmed.hasPrefix("https://") {
            return trimmed
        }
        if !trimmed.isEmpty {
            return "http://\(trimmed)"
        }
        return "http://127.0.0.1:18492"
    }

    private static func normalizeToken(_ raw: String?) -> String? {
        let cleaned = raw?.trimmingCharacters(in: .whitespacesAndNewlines)
        return (cleaned?.isEmpty == false) ? cleaned : nil
    }
}

public enum BridgeClientError: LocalizedError, Sendable {
    case unauthorized
    case httpStatus(Int)
    case decodingFailed
    case network(String)

    public var errorDescription: String? {
        switch self {
        case .unauthorized:
            return "Invalid bridge token (401)"
        case .httpStatus(let code):
            return "Bridge returned HTTP \(code)"
        case .decodingFailed:
            return "Unexpected response from bridge"
        case .network(let detail):
            return detail
        }
    }
}

/// Async client for nanit-bridge's HTTP + WebSocket API.
/// Uses separate URLSessions for short HTTP requests and long-lived WebSockets (so
/// timeoutIntervalForResource never kills the idle WebSocket), supports automatic
/// primary + fallback URL failover (e.g. Tailscale + home LAN), and surfaces real error details.
public final class BridgeClient: @unchecked Sendable {
    public let config: BridgeEndpointConfig
    private let httpSession: URLSession
    private let wsSession: URLSession
    private var activeEndpoint: BridgeEndpointConfig
    private var listenTask: Task<Void, Never>?
    private var wsTask: URLSessionWebSocketTask?

    public init(config: BridgeEndpointConfig = BridgeEndpointConfig()) {
        self.config = config
        self.activeEndpoint = config.candidateEndpoints.first ?? config

        let httpCfg = URLSessionConfiguration.ephemeral
        httpCfg.timeoutIntervalForRequest = 12
        httpCfg.timeoutIntervalForResource = 20
        httpCfg.connectionProxyDictionary = [:]
        self.httpSession = URLSession(configuration: httpCfg)

        let wsCfg = URLSessionConfiguration.ephemeral
        wsCfg.timeoutIntervalForRequest = .infinity
        wsCfg.timeoutIntervalForResource = .infinity
        wsCfg.waitsForConnectivity = false
        wsCfg.connectionProxyDictionary = [:]
        self.wsSession = URLSession(configuration: wsCfg)
    }

    public func currentEndpoint() -> BridgeEndpointConfig {
        activeEndpoint
    }

    public func fetchStatus() async throws -> (BridgeStatusResponse, BridgeEndpointConfig) {
        var candidates = config.candidateEndpoints
        // Prefer whichever endpoint worked most recently.
        if let idx = candidates.firstIndex(where: { $0.baseURLString == activeEndpoint.baseURLString }), idx > 0 {
            let preferred = candidates.remove(at: idx)
            candidates.insert(preferred, at: 0)
        }

        var primaryError: Error?
        var lastError: Error = BridgeClientError.network("No bridge URL configured")
        for (index, candidate) in candidates.enumerated() {
            do {
                let status = try await fetchStatus(from: candidate)
                activeEndpoint = candidate
                return (status, candidate)
            } catch {
                if index == 0 {
                    primaryError = error
                }
                lastError = error
            }
        }
        throw primaryError ?? lastError
    }

    private func fetchStatus(from endpoint: BridgeEndpointConfig) async throws -> BridgeStatusResponse {
        let req = endpoint.authorizedRequest(url: endpoint.statusURL)
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await httpSession.data(for: req)
        } catch let urlErr as URLError {
            throw BridgeClientError.network(Self.friendlyURLError(urlErr))
        } catch {
            throw BridgeClientError.network(error.localizedDescription)
        }
        guard let http = response as? HTTPURLResponse else {
            throw BridgeClientError.network("Invalid response")
        }
        if http.statusCode == 401 || http.statusCode == 403 {
            throw BridgeClientError.unauthorized
        }
        guard (200..<300).contains(http.statusCode) else {
            throw BridgeClientError.httpStatus(http.statusCode)
        }
        do {
            return try BridgeJSONDecoder.make().decode(BridgeStatusResponse.self, from: data)
        } catch {
            throw BridgeClientError.decodingFailed
        }
    }

    public func triggerRefresh() async {
        let req = activeEndpoint.authorizedRequest(url: activeEndpoint.refreshURL, method: "POST")
        _ = try? await httpSession.data(for: req)
    }

    /// `POST /local/update`: save whether the bridge keeps itself updated, or ask for an update now.
    public func setUpdate(_ body: [String: Bool]) async throws -> BridgeUpdateInfo {
        var req = activeEndpoint.authorizedRequest(url: activeEndpoint.updateURL, method: "POST")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("1", forHTTPHeaderField: "X-Nanit-Notch")
        req.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, response) = try await httpSession.data(for: req)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            throw BridgeClientError.httpStatus((response as? HTTPURLResponse)?.statusCode ?? 0)
        }
        return try JSONDecoder().decode(BridgeUpdateInfo.self, from: data)
    }

    public func startListening(
        onEvent: @escaping @Sendable (BridgeEvent) -> Void,
        onEndpointResolved: @escaping @Sendable (BridgeEndpointConfig) -> Void = { _ in },
        onOffline: @escaping @Sendable (Int, String?) -> Void
    ) {
        stopListening()
        listenTask = Task { [weak self] in
            guard let self else { return }
            var backoff = 2
            while !Task.isCancelled {
                do {
                    let (initial, resolved) = try await self.fetchStatus()
                    backoff = 2
                    onEndpointResolved(resolved)
                    onEvent(.status(initial))

                    // Keep the WebSocket open; if the WS drops, re-verify HTTP before declaring offline.
                    do {
                        try await self.runWebSocketLoop(endpoint: resolved, onEvent: onEvent)
                    } catch is CancellationError {
                        break
                    } catch {
                        // Brief pause before retrying WS via the next loop iteration (HTTP re-check).
                        try? await Task.sleep(for: .seconds(2))
                    }
                } catch is CancellationError {
                    break
                } catch {
                    onOffline(backoff, error.localizedDescription)
                    try? await Task.sleep(for: .seconds(backoff))
                    backoff = min(backoff * 2, 15)
                }
            }
        }
    }

    public func stopListening() {
        listenTask?.cancel()
        listenTask = nil
        wsTask?.cancel(with: .goingAway, reason: nil)
        wsTask = nil
    }

    private func runWebSocketLoop(
        endpoint: BridgeEndpointConfig,
        onEvent: @escaping @Sendable (BridgeEvent) -> Void
    ) async throws {
        let task = wsSession.webSocketTask(with: endpoint.eventsWebSocketURL)
        wsTask = task
        task.resume()

        let pingTask = Task {
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(20))
                guard !Task.isCancelled else { break }
                try? await task.send(.string("ping"))
            }
        }

        defer {
            pingTask.cancel()
            task.cancel(with: .goingAway, reason: nil)
            if wsTask === task { wsTask = nil }
        }

        while !Task.isCancelled {
            let msg = try await task.receive()
            let data: Data?
            switch msg {
            case .string(let text):
                data = text.data(using: .utf8)
            case .data(let raw):
                data = raw
            @unknown default:
                data = nil
            }
            if let data, let event = BridgeJSONDecoder.decodeEvent(from: data) {
                onEvent(event)
            }
        }
    }

    private static func friendlyURLError(_ err: URLError) -> String {
        switch err.code {
        case .cannotConnectToHost:
            return "Connection refused or blocked"
        case .timedOut:
            return "Timed out (check Tailscale or Wi-Fi)"
        case .notConnectedToInternet, .networkConnectionLost:
            return "Network unavailable"
        case .cannotFindHost:
            return "Host not found"
        case .appTransportSecurityRequiresSecureConnection:
            return "Blocked by macOS ATS"
        default:
            if (err.errorUserInfo[NSUnderlyingErrorKey] as? NSError)?.code == 65 {
                return "Allow Local Network in System Settings"
            }
            return err.localizedDescription
        }
    }
}
