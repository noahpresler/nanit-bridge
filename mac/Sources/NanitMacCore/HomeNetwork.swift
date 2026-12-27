import Darwin
import Foundation

/// An IPv4 network such as `192.168.1.0/24`.
public struct IPv4Subnet: Equatable, Hashable, Sendable, CustomStringConvertible {
    public let network: UInt32
    public let prefixLength: Int

    public init?(address: UInt32, prefixLength: Int) {
        guard (0...32).contains(prefixLength) else { return nil }
        self.prefixLength = prefixLength
        self.network = address & Self.mask(prefixLength)
    }

    public init?(_ text: String) {
        let parts = text.split(separator: "/")
        guard parts.count == 2,
              let addr = HomeNetwork.parseIPv4(String(parts[0])),
              let len = Int(parts[1]) else { return nil }
        self.init(address: addr, prefixLength: len)
    }

    public func contains(_ address: UInt32) -> Bool {
        (address & Self.mask(prefixLength)) == network
    }

    public var description: String {
        "\(HomeNetwork.formatIPv4(network))/\(prefixLength)"
    }

    static func mask(_ len: Int) -> UInt32 {
        len == 0 ? 0 : UInt32.max << UInt32(32 - len)
    }
}

/// Decides whether this Mac is on home Wi-Fi without Location Services:
/// a reachable LAN/loopback bridge, or a saved home subnet on an active interface.
public enum HomeNetwork {
    public static func parseIPv4(_ text: String) -> UInt32? {
        let octets = text.split(separator: ".", omittingEmptySubsequences: false)
        guard octets.count == 4 else { return nil }
        var value: UInt32 = 0
        for o in octets {
            guard let n = UInt32(o), n <= 255 else { return nil }
            value = (value << 8) | n
        }
        return value
    }

    public static func formatIPv4(_ value: UInt32) -> String {
        "\((value >> 24) & 0xFF).\((value >> 16) & 0xFF).\((value >> 8) & 0xFF).\(value & 0xFF)"
    }

    public static func isPrivateIPv4(_ value: UInt32) -> Bool {
        let a = (value >> 24) & 0xFF
        let b = (value >> 16) & 0xFF
        if a == 10 { return true }
        if a == 192 && b == 168 { return true }
        if a == 172 && (16...31).contains(b) { return true }
        return false
    }

    public static func isLoopbackHost(_ host: String) -> Bool {
        let h = host.lowercased()
        return h == "localhost" || h == "::1" || h == "[::1]" || h.hasPrefix("127.")
    }

    /// Loopback, RFC 1918 private addresses and `*.local` count as home LAN.
    /// Tailscale (100.64.0.0/10) and public hosts do not.
    public static func isHomeLANHost(_ host: String) -> Bool {
        let h = host.lowercased()
        if isLoopbackHost(h) { return true }
        if h.hasSuffix(".local") || h.hasSuffix(".local.") { return true }
        if let v4 = parseIPv4(h) { return isPrivateIPv4(v4) }
        return false
    }

    /// - Parameters:
    ///   - bridgeURL: the endpoint the bridge client is currently using.
    ///   - bridgeConnected: whether the last status request succeeded.
    ///   - interfaceAddresses: IPv4 addresses on this Mac's active interfaces.
    ///   - homeSubnets: saved home subnets.
    public static func isAtHome(
        bridgeURL: String,
        bridgeConnected: Bool,
        interfaceAddresses: [UInt32],
        homeSubnets: [IPv4Subnet]
    ) -> Bool {
        if let host = URL(string: bridgeURL)?.host {
            if isLoopbackHost(host) { return true }
            if bridgeConnected && isHomeLANHost(host) { return true }
        }
        return interfaceAddresses.contains { addr in homeSubnets.contains { $0.contains(addr) } }
    }

    /// Private IPv4 addresses and their subnets on this Mac's up, non-loopback interfaces
    /// (`getifaddrs`, no privacy prompt). Tailscale and other VPN ranges are left out.
    public static func currentInterfaces() -> [(address: UInt32, subnet: IPv4Subnet)] {
        var result: [(UInt32, IPv4Subnet)] = []
        var head: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&head) == 0, let first = head else { return [] }
        defer { freeifaddrs(head) }

        var cursor: UnsafeMutablePointer<ifaddrs>? = first
        while let ifa = cursor {
            defer { cursor = ifa.pointee.ifa_next }
            let flags = Int32(ifa.pointee.ifa_flags)
            guard (flags & IFF_UP) != 0, (flags & IFF_LOOPBACK) == 0,
                  let addrPtr = ifa.pointee.ifa_addr, addrPtr.pointee.sa_family == UInt8(AF_INET),
                  let maskPtr = ifa.pointee.ifa_netmask else { continue }

            let addr = addrPtr.withMemoryRebound(to: sockaddr_in.self, capacity: 1) {
                UInt32(bigEndian: $0.pointee.sin_addr.s_addr)
            }
            let mask = maskPtr.withMemoryRebound(to: sockaddr_in.self, capacity: 1) {
                UInt32(bigEndian: $0.pointee.sin_addr.s_addr)
            }
            guard isPrivateIPv4(addr) else { continue }
            let prefix = mask.nonzeroBitCount
            if let subnet = IPv4Subnet(address: addr, prefixLength: prefix) {
                result.append((addr, subnet))
            }
        }
        return result
    }
}
