import CryptoKit
import Foundation

/// The `update` block in `/local/status` (nanit-bridge issue #44). Missing from bridges older than 1.5.
public struct BridgeUpdateInfo: Codable, Equatable, Sendable {
    public let auto: Bool
    /// "on", "off" or "unset" (nobody has said yes or no yet).
    public let choice: String
    public let latest: String?
    /// "idle", "waiting", "installing", "failed" or "unsupported".
    public let state: String
    public let message: String?

    public init(auto: Bool, choice: String, latest: String? = nil, state: String = "idle", message: String? = nil) {
        self.auto = auto
        self.choice = choice
        self.latest = latest
        self.state = state
        self.message = message
    }
}

public enum BridgeVersion {
    /// "1.10.0" is newer than "1.9". Anything that isn't a plain version is older than everything.
    public static func isOlder(_ a: String?, than b: String) -> Bool {
        func parts(_ s: String?) -> [Int] {
            let p = (s ?? "").trimmingCharacters(in: .whitespacesAndNewlines).split(separator: ".", omittingEmptySubsequences: false)
            let n = p.compactMap { Int($0) }
            return n.count == p.count ? n : []
        }
        let x = parts(a), y = parts(b)
        for i in 0..<max(x.count, y.count) {
            let l = i < x.count ? x[i] : 0, r = i < y.count ? y[i] : 0
            if l != r { return l < r }
        }
        return false
    }

    /// The VERSION in the text of a bridge's version.py.
    public static func inVersionFile(_ text: String) -> String? {
        for line in text.split(separator: "\n") where line.hasPrefix("VERSION") {
            let quoted = line.split(separator: "\"", omittingEmptySubsequences: false)
            if quoted.count >= 3 { return String(quoted[1]) }
        }
        return nil
    }
}

/// What to do about the bridge that answered.
public enum BridgeUpdatePlan: Equatable, Sendable {
    case none
    /// It has an updater: ask it to update itself.
    case askBridge
    /// Too old to update itself, but this app installed it on this Mac, so this app can update it.
    case installHere
    /// Too old to update itself, and not ours to change: show the command to run once.
    case showCommand

    /// - Parameter installedByApp: the bridge running on this Mac runs from this app's own folder.
    public static func decide(status: BridgeStatusResponse, appVersion: String, isLocalMac: Bool, installedByApp: Bool) -> BridgeUpdatePlan {
        guard BridgeVersion.isOlder(status.version, than: appVersion) else { return .none }
        guard let update = status.update else {
            return isLocalMac && installedByApp ? .installHere : .showCommand
        }
        // On: it's already taking care of it. Off: someone said no. Unsupported: it can't.
        return update.choice == "unset" && update.state != "unsupported" ? .askBridge : .none
    }
}

public extension BridgeStatusResponse {
    /// The baby a restart would interrupt, if any.
    var sleepingBaby: BabyMonitorStatus? {
        babies.first { $0.asleep || $0.napActive || $0.settling }
    }
}

/// A bridge release, trusted only once its `bridge.json` matches the release signing key.
public struct SignedBridgeRelease: Equatable, Sendable {
    public let version: String
    public let sha256: String
    public let size: Int

    /// The same key Sparkle checks app updates with (mac/scripts/build-app.sh).
    public static let publicKey = "Sg8+s04U1aHR5qqyqaNVTAR4Hs7Q5Gp9r9BDsPgRpDc="
    public static let maxTarball = 200 * 1024 * 1024

    public static func assetURL(_ name: String) -> URL {
        URL(string: "https://github.com/noahpresler/nanit-bridge/releases/latest/download/\(name)")!
    }

    public static func verify(manifest: Data, signature: Data, publicKey: String = publicKey) -> SignedBridgeRelease? {
        let sigText = String(decoding: signature, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        guard let sig = Data(base64Encoded: sigText),
              let keyData = Data(base64Encoded: publicKey),
              let key = try? Curve25519.Signing.PublicKey(rawRepresentation: keyData),
              key.isValidSignature(sig, for: manifest),
              let obj = try? JSONSerialization.jsonObject(with: manifest) as? [String: Any],
              let version = obj["version"] as? String, BridgeVersion.isOlder("0", than: version),
              let sha = obj["sha256"] as? String, sha.count == 64,
              let size = obj["size"] as? Int, size > 0, size <= maxTarball
        else { return nil }
        return SignedBridgeRelease(version: version, sha256: sha, size: size)
    }

    public func matches(tarball: Data) -> Bool {
        tarball.count == size
            && SHA256.hash(data: tarball).map { String(format: "%02x", $0) }.joined() == sha256
    }
}

public enum EnvFile {
    /// `text` with `key=value` set, replacing the line if it's already there and leaving the rest alone.
    public static func setting(_ key: String, to value: String, in text: String) -> String {
        var lines = text.isEmpty ? [] : text.components(separatedBy: "\n")
        if lines.last == "" { lines.removeLast() }
        if let i = lines.firstIndex(where: { $0.hasPrefix(key + "=") }) {
            lines[i] = "\(key)=\(value)"
        } else {
            lines.append("\(key)=\(value)")
        }
        return lines.joined(separator: "\n") + "\n"
    }
}
