import Foundation
import XCTest
@testable import NanitMacCore

final class AppSetupProtocolTests: XCTestCase {
    func testParsesCodeSent() {
        let m = AppSetupMessage.parse(line: #"{"status":"code_sent","mfa_token":"abc","sent_to":"•••• 4471"}"#)
        XCTAssertEqual(m?.status, "code_sent")
        XCTAssertEqual(m?.mfaToken, "abc")
        XCTAssertEqual(m?.sentTo, "•••• 4471")
    }

    func testParsesSignedInBabies() {
        let m = AppSetupMessage.parse(line: #"{"status":"signed_in","babies":[{"uid":"u1","name":"Maya","camera_name":"Nursery"},{"uid":"u2","name":"Theo"}]}"#)
        XCTAssertEqual(m?.babies.map(\.name), ["Maya", "Theo"])
        XCTAssertEqual(m?.babies.first?.cameraName, "Nursery")
        XCTAssertNil(m?.babies.last?.cameraName)
    }

    func testParsesRunningWithNullToken() {
        let m = AppSetupMessage.parse(line: #"{"status":"running","local_url":"http://127.0.0.1:18492","token":null,"miara":false}"#)
        XCTAssertEqual(m?.localURL, "http://127.0.0.1:18492")
        XCTAssertNil(m?.token)
        XCTAssertEqual(m?.miara, false)
    }

    func testParsesApprovedChildren() {
        let m = AppSetupMessage.parse(line: #"{"status":"approved","children":[{"id":"c1","name":"Maya"},{"id":"c2","name":"Theo"}]}"#)
        XCTAssertEqual(m?.children.map(\.id), ["c1", "c2"])
        XCTAssertEqual(m?.children.last?.name, "Theo")
    }

    func testIgnoresNonJSON() {
        XCTAssertNil(AppSetupMessage.parse(line: "Downloading…"))
    }

    func testLineBufferKeepsPartialLines() {
        var b = AppSetupLineBuffer()
        XCTAssertEqual(b.append(Data(#"{"status":"op"#.utf8)), [])
        XCTAssertEqual(b.append(Data("en\"}\n{\"status\":\"approved\"}\n".utf8)), [#"{"status":"open"}"#, #"{"status":"approved"}"#])
        XCTAssertEqual(b.flush(), [])
    }

    func testURLs() {
        XCTAssertEqual(BridgeInstallLayout.sourceURL(appVersion: "1.4.0").absoluteString,
                       "https://github.com/noahpresler/nanit-bridge/archive/refs/tags/mac-v1.4.0.tar.gz")
        XCTAssertTrue(BridgeInstallLayout.uvURL(arm64: true).absoluteString.hasSuffix("uv-aarch64-apple-darwin.tar.gz"))
        XCTAssertTrue(BridgeInstallLayout.uvURL(arm64: false).absoluteString.hasSuffix("uv-x86_64-apple-darwin.tar.gz"))
    }
}
