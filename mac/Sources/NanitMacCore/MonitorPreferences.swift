import Foundation

/// What the monitor does with sound when sustained crying is heard.
public enum CryBehavior: String, Codable, CaseIterable, Sendable {
    /// Counts down, then turns sound on. Default.
    case autoUnmute
    /// Grows the monitor but keeps sound off until the parent taps Listen.
    case stayMuted
}

/// Parent-chosen behavior, confirmed during setup and editable from the menu bar.
public struct MonitorPreferences: Equatable, Codable, Sendable {
    public var cryBehavior: CryBehavior
    /// When true, naps only open the monitor (and offline errors only show) on home Wi-Fi.
    public var onlyOnHomeWiFi: Bool
    /// Saved IPv4 subnets (e.g. "192.168.1.0/24") that count as home.
    public var homeSubnets: [String]

    public init(
        cryBehavior: CryBehavior = .autoUnmute,
        onlyOnHomeWiFi: Bool = true,
        homeSubnets: [String] = []
    ) {
        self.cryBehavior = cryBehavior
        self.onlyOnHomeWiFi = onlyOnHomeWiFi
        self.homeSubnets = homeSubnets
    }

    public static let defaults = MonitorPreferences()

    private static let storageKey = "NanitMonitorPreferences"

    public static func load(from store: UserDefaults = .standard) -> MonitorPreferences {
        guard let data = store.data(forKey: storageKey),
              let prefs = try? JSONDecoder().decode(MonitorPreferences.self, from: data) else {
            return .defaults
        }
        return prefs
    }

    public func save(to store: UserDefaults = .standard) {
        if let data = try? JSONEncoder().encode(self) {
            store.set(data, forKey: Self.storageKey)
        }
    }
}

/// Timed snooze presets shown in the menu bar.
public enum SnoozePreset: String, CaseIterable, Identifiable, Sendable {
    case thirtyMinutes
    case oneHour
    case twoHours
    case restOfDay

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .thirtyMinutes: return "30 min"
        case .oneHour: return "1 hour"
        case .twoHours: return "2 hours"
        case .restOfDay: return "Rest of day"
        }
    }

    /// When the snooze ends. "Rest of day" ends at the next local midnight.
    public func endDate(from now: Date, calendar: Calendar = .current) -> Date {
        switch self {
        case .thirtyMinutes: return now.addingTimeInterval(30 * 60)
        case .oneHour: return now.addingTimeInterval(60 * 60)
        case .twoHours: return now.addingTimeInterval(2 * 60 * 60)
        case .restOfDay:
            let startOfToday = calendar.startOfDay(for: now)
            return calendar.date(byAdding: .day, value: 1, to: startOfToday) ?? now.addingTimeInterval(12 * 60 * 60)
        }
    }
}
