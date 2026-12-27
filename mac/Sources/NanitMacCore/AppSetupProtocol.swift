import Foundation

/// One JSON line printed by `bridge.py app-setup <command>` (see nanit-bridge issue #39).
public struct AppSetupMessage: Equatable, Sendable {
    public struct Baby: Equatable, Sendable {
        public let uid: String
        public let name: String
        public let cameraName: String?
        public init(uid: String, name: String, cameraName: String? = nil) {
            self.uid = uid
            self.name = name
            self.cameraName = cameraName
        }
    }

    public var status: String
    public var message: String?
    public var mfaToken: String?
    public var sentTo: String?
    public var babies: [Baby] = []
    public var url: String?
    public var code: String?
    public var expiresIn: Int?
    public struct Child: Equatable, Sendable {
        public let id: String
        public let name: String
        public init(id: String, name: String) { self.id = id; self.name = name }
    }
    public var children: [Child] = []
    public var localURL: String?
    public var token: String?
    public var miara: Bool?

    public init(status: String) { self.status = status }

    public static func parse(line: String) -> AppSetupMessage? {
        guard let data = line.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let status = obj["status"] as? String else { return nil }
        func str(_ key: String) -> String? {
            guard let s = obj[key] as? String, !s.isEmpty else { return nil }
            return s
        }
        var m = AppSetupMessage(status: status)
        m.message = str("message")
        m.mfaToken = str("mfa_token")
        m.sentTo = str("sent_to")
        m.url = str("url")
        m.code = str("code")
        m.expiresIn = (obj["expires_in"] as? NSNumber)?.intValue
        m.localURL = str("local_url")
        m.token = str("token")
        m.miara = obj["miara"] as? Bool
        for b in (obj["babies"] as? [[String: Any]]) ?? [] {
            guard let uid = b["uid"] as? String else { continue }
            m.babies.append(Baby(uid: uid, name: (b["name"] as? String) ?? "Your baby", cameraName: b["camera_name"] as? String))
        }
        for ch in (obj["children"] as? [[String: Any]]) ?? [] {
            guard let id = (ch["id"] as? String) ?? (ch["id"] as? NSNumber)?.stringValue else { continue }
            m.children.append(Child(id: id, name: (ch["name"] as? String) ?? "Your baby"))
        }
        return m
    }
}

/// Splits streamed bytes into lines, keeping a partial line until its newline arrives.
public struct AppSetupLineBuffer: Sendable {
    private var pending = Data()
    public init() {}

    public mutating func append(_ data: Data) -> [String] {
        pending.append(data)
        var lines: [String] = []
        while let nl = pending.firstIndex(of: 0x0A) {
            let line = pending[pending.startIndex..<nl]
            pending = Data(pending[pending.index(after: nl)...])
            if let s = String(data: line, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty {
                lines.append(s)
            }
        }
        return lines
    }

    /// Whatever is left when the process ends without a final newline.
    public mutating func flush() -> [String] {
        defer { pending = Data() }
        guard let s = String(data: pending, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty else { return [] }
        return [s]
    }
}

/// Where the bridge is downloaded from and installed to.
public enum BridgeInstallLayout {
    public static let fallbackVersion = "1.3.0"

    public static func sourceURL(appVersion: String) -> URL {
        URL(string: "https://github.com/noahpresler/nanit-bridge/archive/refs/tags/mac-v\(appVersion).tar.gz")!
    }

    public static func uvURL(arm64: Bool) -> URL {
        let arch = arm64 ? "aarch64" : "x86_64"
        return URL(string: "https://github.com/astral-sh/uv/releases/latest/download/uv-\(arch)-apple-darwin.tar.gz")!
    }

    public static func installFolder(home: URL = FileManager.default.homeDirectoryForCurrentUser) -> URL {
        home.appendingPathComponent("Library/Application Support/Miara nap monitor/bridge", isDirectory: true)
    }

    public static func megabytes(_ bytes: Int64) -> Int { Int((Double(bytes) / 1_000_000).rounded()) }
}
