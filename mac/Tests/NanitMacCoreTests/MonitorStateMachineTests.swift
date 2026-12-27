import Foundation
import XCTest
@testable import NanitMacCore

final class MonitorStateMachineTests: XCTestCase {
    private func makeBaby(
        napActive: Bool = true,
        asleep: Bool = true,
        startedAt: Date? = Date(timeIntervalSince1970: 1_700_000_000),
        cameraSleepMode: Bool? = false
    ) -> BabyMonitorStatus {
        BabyMonitorStatus(
            babyUID: "b1",
            childID: "c1",
            name: "Maya",
            asleep: asleep,
            settling: false,
            napActive: napActive,
            sleepStartedAt: startedAt,
            roomTempC: 21.4,
            humidity: 46,
            nightVision: true,
            cameraSleepMode: cameraSleepMode,
            breathingState: "monitoring",
            breathingBPM: 26,
            videoCapable: true,
            streamWarm: true
        )
    }

    /// Four seconds of a quiet room, so the monitor has learned its steady sound.
    private func warmQuiet(_ sm: inout MonitorStateMachine, endingAt t: Date) {
        for k in stride(from: 62, through: 1, by: -1) {
            sm.recordAudioSample(AudioSample(rms: 0.03, bands: [0.05]), at: t.addingTimeInterval(-Double(k) * 0.065))
        }
    }

    func testAutoOpensCalmOnActiveNapAndHidesWhenAwake() {
        var sm = MonitorStateMachine()
        let now = Date(timeIntervalSince1970: 1_700_003_600)

        XCTAssertEqual(sm.presentationMode, .hidden)

        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby(napActive: true)]), now: now)
        XCTAssertEqual(sm.presentationMode, .calm)
        XCTAssertTrue(sm.shouldConnectStream)

        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby(napActive: false, asleep: false)]), now: now)
        XCTAssertEqual(sm.presentationMode, .hidden)
        XCTAssertFalse(sm.shouldConnectStream)
    }

    func testGentleMotionGrowsAndSettlesAfterTwelveSecondsWithoutUnmuting() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)

        sm.recordMotion(at: t0)
        XCTAssertEqual(sm.presentationMode, .alert(.motion))
        XCTAssertTrue(sm.isMuted)
        XCTAssertNil(sm.autoUnmuteDeadline)

        sm.tick(now: t0.addingTimeInterval(11.0))
        XCTAssertEqual(sm.presentationMode, .alert(.motion))

        sm.tick(now: t0.addingTimeInterval(12.1))
        XCTAssertEqual(sm.presentationMode, .calm)
        XCTAssertTrue(sm.isMuted)
    }

    func testSustainedCryingStartsCountdownAndAutoUnmutesUnlessStayMutedClicked() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)

        let loud = AudioSample(rms: 0.42, bands: [0.6, 0.8, 0.7, 0.5, 0.4])
        warmQuiet(&sm, endingAt: t0)
        sm.recordAudioSample(loud, at: t0)
        XCTAssertEqual(sm.presentationMode, .alert(.crying))
        XCTAssertNil(sm.autoUnmuteDeadline)

        // Sustained crying past 2.5s triggers 5s countdown
        sm.recordAudioSample(loud, at: t0.addingTimeInterval(2.6))
        XCTAssertEqual(sm.autoUnmuteSecondsRemaining(now: t0.addingTimeInterval(2.6)), 5)
        XCTAssertTrue(sm.isMuted)

        // Clicking "Stay muted" cancels countdown and suppresses auto-unmute
        sm.stayMuted(now: t0.addingTimeInterval(3.5))
        XCTAssertNil(sm.autoUnmuteDeadline)
        XCTAssertTrue(sm.isMuted)

        // Further crying during suppression keeps video alert active without unmuting
        sm.recordAudioSample(loud, at: t0.addingTimeInterval(10.0))
        XCTAssertEqual(sm.presentationMode, .alert(.crying))
        XCTAssertNil(sm.autoUnmuteDeadline)
        XCTAssertTrue(sm.isMuted)

        // After suppression expires, sustained crying auto-unmutes after 5s countdown
        let tLater = t0.addingTimeInterval(320.0)
        sm.recordAudioSample(loud, at: tLater)
        sm.recordAudioSample(loud, at: tLater.addingTimeInterval(2.6))
        XCTAssertNotNil(sm.autoUnmuteDeadline)
        sm.tick(now: tLater.addingTimeInterval(7.7))
        XCTAssertFalse(sm.isMuted)
    }

    func testPinDetachesAndUnpinReturnsToCalm() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)

        sm.setHovering(true)
        XCTAssertEqual(sm.presentationMode, .expanded)

        sm.togglePinned()
        XCTAssertEqual(sm.presentationMode, .pinned)

        sm.setHovering(false)
        XCTAssertEqual(sm.presentationMode, .pinned)

        sm.togglePinned()
        XCTAssertEqual(sm.presentationMode, .calm)
    }

    func testDismissHidesCurrentNapOnlyAndResetsForNextNap() {
        var sm = MonitorStateMachine()
        let nap1 = Date(timeIntervalSince1970: 1_700_000_000)
        let nap2 = Date(timeIntervalSince1970: 1_700_020_000)

        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby(startedAt: nap1)]), now: nap1)
        XCTAssertEqual(sm.presentationMode, .calm)

        sm.dismissMonitor()
        XCTAssertEqual(sm.presentationMode, .hidden)

        // Same nap still running -> stays dismissed
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby(startedAt: nap1)]), now: nap1.addingTimeInterval(60))
        XCTAssertEqual(sm.presentationMode, .hidden)

        // New nap starts -> automatically re-opens
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby(startedAt: nap2)]), now: nap2)
        XCTAssertEqual(sm.presentationMode, .calm)
    }

    func testOfflineAndCameraSleepModeEdgeStates() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby(cameraSleepMode: true)]), now: t0)
        XCTAssertEqual(sm.presentationMode, .cameraSleepMode)
        XCTAssertFalse(sm.shouldConnectStream)

        sm.markBridgeOffline(retryInSeconds: 15)
        XCTAssertEqual(sm.presentationMode, .bridgeOffline(retryInSeconds: 15))
        XCTAssertFalse(sm.shouldConnectStream)
    }

    func testFormattersAndJSONDecoding() throws {
        let json = """
        {
          "type": "status",
          "ok": true,
          "server_time": "2026-12-26T17:18:00Z",
          "last_sync": "2026-12-26T17:17:58Z",
          "babies": [
            {
              "baby_uid": "5750737f",
              "child_id": "c1",
              "name": "Maya",
              "asleep": true,
              "settling": false,
              "nap_active": true,
              "sleep_started_at": "2026-12-26T15:48:21Z",
              "room_temp_c": 21.4,
              "humidity": 46,
              "breathing_state": "monitoring",
              "breathing_bpm": 26,
              "video_capable": true,
              "stream_warm": true
            }
          ]
        }
        """.data(using: .utf8)!

        let event = BridgeJSONDecoder.decodeEvent(from: json)
        guard case .status(let resp) = event else {
            return XCTFail("Expected status event")
        }
        XCTAssertEqual(resp.babies.first?.name, "Maya")
        XCTAssertEqual(MonitorFormatters.roomSummary(tempC: 21.4, humidity: 46), "21.4°C · 46%")
        XCTAssertEqual(MonitorFormatters.roomSummary(tempC: 20.8, humidity: nil), "20.8°C")
        XCTAssertEqual(MonitorFormatters.breathingSummary(state: "monitoring", bpm: 26), "26 bpm")
        XCTAssertNil(MonitorFormatters.breathingSummary(state: "off", bpm: nil))

        let start = Date(timeIntervalSince1970: 1_700_000_000)
        XCTAssertEqual(MonitorFormatters.napDuration(since: start, now: start.addingTimeInterval(68 * 60)), "1h 08m")
        XCTAssertEqual(MonitorFormatters.napDuration(since: start, now: start.addingTimeInterval(675 * 60)), "11h 15m")
        XCTAssertNil(MonitorFormatters.napDuration(since: nil), "no nap open: no words beside the notch")
    }

    func testPairingLinkParsingDeepLinkAndRawAddress() {
        let deep = PairingLinkParser.parse(
            "nanitmac://connect?url=https%3A%2F%2Fmac-mini.tailnet.ts.net%3A8443&fallbacks=http%3A%2F%2F192.168.1.5%3A18492&token=abc123&name=Mac+mini"
        )
        XCTAssertNotNil(deep)
        XCTAssertEqual(deep?.isDeepLink, true)
        XCTAssertEqual(deep?.displayName, "Mac mini")
        XCTAssertEqual(deep?.endpoint.baseURLString, "https://mac-mini.tailnet.ts.net:8443")
        XCTAssertEqual(deep?.endpoint.fallbackURLStrings, ["http://192.168.1.5:18492"])
        XCTAssertEqual(deep?.endpoint.token, "abc123")

        let raw = PairingLinkParser.parse("192.168.1.20", fallbackToken: "tok")
        XCTAssertEqual(raw?.isDeepLink, false)
        XCTAssertEqual(raw?.endpoint.baseURLString, "http://192.168.1.20:18492")
        XCTAssertEqual(raw?.endpoint.token, "tok")

        XCTAssertNil(PairingLinkParser.parse("   "))
    }

    // MARK: - Cry behavior, home Wi-Fi, snooze

    func testStayMutedPreferenceNeverStartsCountdown() {
        var sm = MonitorStateMachine()
        sm.setCryBehavior(.stayMuted)
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)

        let loud = AudioSample(rms: 0.42, bands: [0.6, 0.8, 0.7, 0.5, 0.4])
        warmQuiet(&sm, endingAt: t0)
        sm.recordAudioSample(loud, at: t0)
        sm.recordAudioSample(loud, at: t0.addingTimeInterval(3.0))
        sm.recordSoundAlert(at: t0.addingTimeInterval(3.1))
        XCTAssertEqual(sm.presentationMode, .alert(.crying))
        XCTAssertNil(sm.autoUnmuteDeadline)
        sm.tick(now: t0.addingTimeInterval(10))
        XCTAssertTrue(sm.isMuted)
    }

    func testAwayFromHomeKeepsNapsClosedAndHidesOfflineButWatchLiveWorks() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        XCTAssertEqual(sm.presentationMode, .calm)

        sm.setAwayFromHome(true)
        XCTAssertEqual(sm.presentationMode, .hidden)
        sm.recordMotion(at: t0)
        XCTAssertNil(sm.activeAlert)

        sm.markBridgeOffline(retryInSeconds: 5)
        XCTAssertEqual(sm.presentationMode, .hidden)

        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        sm.setManualWatch(true)
        XCTAssertEqual(sm.presentationMode, .calm)

        sm.setManualWatch(false)
        sm.setAwayFromHome(false)
        XCTAssertEqual(sm.presentationMode, .calm)
    }

    func testSnoozeClosesMonitorSilencesAlertsAndResumesWhenTimerEnds() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        sm.recordMotion(at: t0)
        XCTAssertEqual(sm.presentationMode, .alert(.motion))

        sm.snooze(until: t0.addingTimeInterval(1800))
        XCTAssertEqual(sm.presentationMode, .hidden)
        XCTAssertTrue(sm.isSnoozed)

        let loud = AudioSample(rms: 0.42, bands: [0.6, 0.8, 0.7, 0.5, 0.4])
        warmQuiet(&sm, endingAt: t0)
        sm.recordAudioSample(loud, at: t0.addingTimeInterval(60))
        sm.recordAudioSample(loud, at: t0.addingTimeInterval(64))
        XCTAssertNil(sm.activeAlert)
        XCTAssertNil(sm.autoUnmuteDeadline)

        sm.tick(now: t0.addingTimeInterval(1799))
        XCTAssertTrue(sm.isSnoozed)
        sm.tick(now: t0.addingTimeInterval(1800))
        XCTAssertFalse(sm.isSnoozed)
        XCTAssertEqual(sm.presentationMode, .calm)
    }

    func testResumeNowEndsSnoozeImmediately() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        sm.snooze(until: t0.addingTimeInterval(7200))
        sm.resumeAlerts()
        XCTAssertEqual(sm.presentationMode, .calm)
    }

    func testRestOfDayEndsAtNextMidnight() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "America/New_York")!
        let now = cal.date(from: DateComponents(year: 2026, month: 12, day: 27, hour: 15, minute: 10))!
        let end = SnoozePreset.restOfDay.endDate(from: now, calendar: cal)
        XCTAssertEqual(end, cal.date(from: DateComponents(year: 2026, month: 12, day: 28, hour: 0, minute: 0)))
        XCTAssertEqual(SnoozePreset.oneHour.endDate(from: now, calendar: cal), now.addingTimeInterval(3600))
    }

    func testHomeNetworkRules() {
        XCTAssertTrue(HomeNetwork.isHomeLANHost("192.168.1.20"))
        XCTAssertTrue(HomeNetwork.isHomeLANHost("10.0.0.5"))
        XCTAssertTrue(HomeNetwork.isHomeLANHost("172.20.1.1"))
        XCTAssertFalse(HomeNetwork.isHomeLANHost("172.32.1.1"))
        XCTAssertTrue(HomeNetwork.isHomeLANHost("mac-mini.local"))
        XCTAssertFalse(HomeNetwork.isHomeLANHost("100.101.102.103"))
        XCTAssertFalse(HomeNetwork.isHomeLANHost("bridge.example.com"))

        let home = IPv4Subnet("192.168.1.0/24")!
        XCTAssertEqual(home.description, "192.168.1.0/24")
        let atHomeAddr = HomeNetwork.parseIPv4("192.168.1.44")!
        let officeAddr = HomeNetwork.parseIPv4("10.20.0.9")!

        // Loopback bridge: always home.
        XCTAssertTrue(HomeNetwork.isAtHome(bridgeURL: "http://127.0.0.1:18492", bridgeConnected: false, interfaceAddresses: [officeAddr], homeSubnets: []))
        // LAN bridge counts only when it answers.
        XCTAssertTrue(HomeNetwork.isAtHome(bridgeURL: "http://192.168.1.10:18492", bridgeConnected: true, interfaceAddresses: [], homeSubnets: []))
        XCTAssertFalse(HomeNetwork.isAtHome(bridgeURL: "http://192.168.1.10:18492", bridgeConnected: false, interfaceAddresses: [officeAddr], homeSubnets: [home]))
        // Tailscale bridge: decided by saved subnet.
        XCTAssertTrue(HomeNetwork.isAtHome(bridgeURL: "http://100.90.1.2:18492", bridgeConnected: true, interfaceAddresses: [atHomeAddr], homeSubnets: [home]))
        XCTAssertFalse(HomeNetwork.isAtHome(bridgeURL: "http://100.90.1.2:18492", bridgeConnected: true, interfaceAddresses: [officeAddr], homeSubnets: [home]))
    }

    func testPreferencesDefaultToAutoUnmuteAndHomeWiFi() {
        let store = UserDefaults(suiteName: "prefs-test-\(UUID().uuidString)")!
        XCTAssertEqual(MonitorPreferences.load(from: store), MonitorPreferences(cryBehavior: .autoUnmute, onlyOnHomeWiFi: true))
        var p = MonitorPreferences.load(from: store)
        p.cryBehavior = .stayMuted
        p.homeSubnets = ["192.168.1.0/24"]
        p.save(to: store)
        XCTAssertEqual(MonitorPreferences.load(from: store), p)
    }

    // MARK: - Stirring false alarms

    func testSteadyWhiteNoiseIsLearnedAndNeverStirsOrCries() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        // White-noise machine: rms ~0.30, sampled every 65ms for a minute.
        for k in 0..<920 {
            let jitter = (k % 7 == 0) ? 0.04 : 0.0
            sm.recordAudioSample(AudioSample(rms: 0.30 + jitter, bands: [0.3, 0.3, 0.3, 0.3, 0.3]), at: t0.addingTimeInterval(Double(k) * 0.065))
        }
        XCTAssertNil(sm.activeAlert)
        XCTAssertNil(sm.autoUnmuteDeadline)
        XCTAssertEqual(sm.presentationMode, .calm)

        // A real cry on top of the white noise still gets through.
        let t1 = t0.addingTimeInterval(60)
        for k in 0..<45 {
            sm.recordAudioSample(AudioSample(rms: 0.62, bands: [0.8, 0.9, 0.8, 0.6, 0.5]), at: t1.addingTimeInterval(Double(k) * 0.065))
        }
        XCTAssertEqual(sm.presentationMode, .alert(.crying))
        XCTAssertNotNil(sm.autoUnmuteDeadline)
    }

    func testBriefSoundBlipDoesNotStir() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        for k in 0..<80 { sm.recordAudioSample(AudioSample(rms: 0.04, bands: [0.1]), at: t0.addingTimeInterval(Double(k) * 0.065)) }
        let t1 = t0.addingTimeInterval(6)
        // A cough or a door: 0.5s of sound.
        for k in 0..<8 { sm.recordAudioSample(AudioSample(rms: 0.2, bands: [0.4]), at: t1.addingTimeInterval(Double(k) * 0.065)) }
        sm.recordAudioSample(AudioSample(rms: 0.04, bands: [0.1]), at: t1.addingTimeInterval(0.6))
        XCTAssertNil(sm.activeAlert)
        // Sustained sound over 1.2s does.
        let t2 = t1.addingTimeInterval(5)
        for k in 0..<25 { sm.recordAudioSample(AudioSample(rms: 0.2, bands: [0.4]), at: t2.addingTimeInterval(Double(k) * 0.065)) }
        XCTAssertEqual(sm.activeAlert, .motion)
    }

    func testSingleNoisyFramesAndLightingChangesDoNotStir() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        // Grain: one frame over the threshold every few seconds.
        for k in 0..<10 { sm.recordVideoMotionScore(0.08, at: t0.addingTimeInterval(Double(k) * 3)) }
        XCTAssertNil(sm.activeAlert)
        // Night vision switching on: nearly every pixel changes.
        for k in 0..<4 { sm.recordVideoMotionScore(0.9, at: t0.addingTimeInterval(40 + Double(k) * 0.5)) }
        XCTAssertNil(sm.activeAlert)
        // Real movement: several frames in a row.
        for k in 0..<3 { sm.recordVideoMotionScore(0.12, at: t0.addingTimeInterval(60 + Double(k) * 0.5)) }
        XCTAssertEqual(sm.activeAlert, .motion)
    }

    func testNanitSoundAlertStirsButNeverCriesOrUnmutes() {
        var sm = MonitorStateMachine()
        let t0 = Date(timeIntervalSince1970: 1_700_003_600)
        sm.applyBridgeStatus(BridgeStatusResponse(ok: true, babies: [makeBaby()]), now: t0)
        sm.recordSoundHint(at: t0)
        XCTAssertEqual(sm.presentationMode, .alert(.motion))
        XCTAssertNil(sm.autoUnmuteDeadline)
    }

    func testTemperatureUnitDefaultsToFahrenheitAndFollowsMiaraUnlessChosen() {
        XCTAssertTrue(TemperaturePreference.useFahrenheit(choice: nil, bridgeUnit: nil))
        XCTAssertTrue(TemperaturePreference.useFahrenheit(choice: nil, bridgeUnit: "F"))
        XCTAssertFalse(TemperaturePreference.useFahrenheit(choice: nil, bridgeUnit: "C"))
        XCTAssertTrue(TemperaturePreference.useFahrenheit(choice: true, bridgeUnit: "C"))
        XCTAssertFalse(TemperaturePreference.useFahrenheit(choice: false, bridgeUnit: "F"))

        let json = #"{"ok":true,"babies":[],"units":{"temperature":"C"}}"#.data(using: .utf8)!
        let decoded = try? BridgeJSONDecoder.make().decode(BridgeStatusResponse.self, from: json)
        XCTAssertEqual(decoded?.units?.temperature, "C")
        let old = #"{"ok":true,"babies":[]}"#.data(using: .utf8)!
        XCTAssertNil((try? BridgeJSONDecoder.make().decode(BridgeStatusResponse.self, from: old))?.units)
    }
}
