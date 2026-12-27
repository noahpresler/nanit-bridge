import Foundation

public struct ParsedPairingLink: Equatable, Sendable {
    public let endpoint: BridgeEndpointConfig
    public let displayName: String?
    public let isDeepLink: Bool

    public init(endpoint: BridgeEndpointConfig, displayName: String?, isDeepLink: Bool) {
        self.endpoint = endpoint
        self.displayName = displayName
        self.isDeepLink = isDeepLink
    }
}

/// Parses both `nanitmac://connect?url=...&fallbacks=...&token=...&name=...` deep links
/// and raw user-entered bridge addresses (`https://mac-mini.ts.net:8443`, `192.168.1.5:18492`).
public enum PairingLinkParser {
    public static func parse(_ rawInput: String, fallbackToken: String? = nil) -> ParsedPairingLink? {
        let trimmed = rawInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }

        if trimmed.lowercased().hasPrefix("nanitmac://"),
           let url = URL(string: trimmed) {
            return parseDeepLink(url)
        }

        // Plain URL or host[:port]
        var normalized = trimmed
        if !normalized.contains("://") {
            normalized = "http://\(normalized)"
        }
        guard var comps = URLComponents(string: normalized),
              let host = comps.host, !host.isEmpty else {
            return nil
        }
        if comps.port == nil && comps.scheme == "http" {
            comps.port = 18492
        }
        var extractedToken = fallbackToken
        if let queryToken = comps.queryItems?.first(where: { $0.name == "token" })?.value,
           !queryToken.isEmpty {
            extractedToken = queryToken
            comps.queryItems = nil
        }
        comps.path = ""
        guard let cleanURL = comps.url?.absoluteString else { return nil }
        let endpoint = BridgeEndpointConfig(baseURLString: cleanURL, token: extractedToken)
        return ParsedPairingLink(endpoint: endpoint, displayName: host, isDeepLink: false)
    }

    public static func parseDeepLink(_ url: URL) -> ParsedPairingLink? {
        guard url.scheme?.lowercased() == "nanitmac",
              let comps = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return nil
        }
        let items = comps.queryItems ?? []
        guard let rawPrimary = items.first(where: { $0.name == "url" })?.value,
              !rawPrimary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return nil
        }
        let token = items.first(where: { $0.name == "token" })?.value
        let fallbacksRaw = items.first(where: { $0.name == "fallbacks" })?.value ?? ""
        let fallbacks = fallbacksRaw
            .split(separator: ",")
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        let name = items.first(where: { $0.name == "name" })?.value?
            .replacingOccurrences(of: "+", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)

        let endpoint = BridgeEndpointConfig(
            baseURLString: rawPrimary,
            fallbackURLStrings: fallbacks,
            token: token
        )
        return ParsedPairingLink(
            endpoint: endpoint,
            displayName: (name?.isEmpty == false) ? name : endpoint.baseHTTPURL.host,
            isDeepLink: true
        )
    }
}
