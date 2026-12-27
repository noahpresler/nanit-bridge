import Foundation
import XCTest
@testable import NanitMacCore

final class MonitorPreferencesTests: XCTestCase {
    func testSettingsSavedBeforeNoiseCleanupKeepTheirChoices() throws {
        let old = #"{"cryBehavior":"stayMuted","onlyOnHomeWiFi":false,"homeSubnets":["192.168.86.0/24"]}"#
        let prefs = try JSONDecoder().decode(MonitorPreferences.self, from: Data(old.utf8))
        XCTAssertEqual(prefs.cryBehavior, .stayMuted)
        XCTAssertFalse(prefs.onlyOnHomeWiFi)
        XCTAssertEqual(prefs.homeSubnets, ["192.168.86.0/24"])
        XCTAssertTrue(prefs.cleanUpNoise, "new setting starts on")
    }

    func testNoiseCleanupRoundTrips() throws {
        let prefs = MonitorPreferences(cleanUpNoise: false)
        let back = try JSONDecoder().decode(MonitorPreferences.self, from: JSONEncoder().encode(prefs))
        XCTAssertEqual(back, prefs)
    }
}
