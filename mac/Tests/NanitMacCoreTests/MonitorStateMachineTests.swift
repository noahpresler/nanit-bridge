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
        sm.recordAudioSample(loud, at: t0)
        XCTAssertEqual(sm.presentationMode, .alert(.crying))
        XCTAssertNil(sm.autoUnmuteDeadline)

        // Sustained crying past 2.5s triggers 3s countdown
        sm.recordAudioSample(loud, at: t0.addingTimeInterval(2.6))
        XCTAssertEqual(sm.autoUnmuteSecondsRemaining(now: t0.addingTimeInterval(2.6)), 3)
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

        // After suppression expires, sustained crying auto-unmutes after 3s countdown
        let tLater = t0.addingTimeInterval(320.0)
        sm.recordAudioSample(loud, at: tLater)
        sm.recordAudioSample(loud, at: tLater.addingTimeInterval(2.6))
        XCTAssertNotNil(sm.autoUnmuteDeadline)
        sm.tick(now: tLater.addingTimeInterval(5.7))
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
}
