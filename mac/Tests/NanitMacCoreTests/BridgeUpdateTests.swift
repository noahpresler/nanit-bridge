import CryptoKit
import XCTest
@testable import NanitMacCore

final class BridgeUpdateTests: XCTestCase {
    private func status(version: String?, choice: String? = nil, state: String = "idle") -> BridgeStatusResponse {
        BridgeStatusResponse(ok: true, babies: [], version: version,
                             update: choice.map { BridgeUpdateInfo(auto: $0 == "on", choice: $0, state: state) })
    }

    private func plan(_ s: BridgeStatusResponse, local: Bool = false, ours: Bool = false) -> BridgeUpdatePlan {
        BridgeUpdatePlan.decide(status: s, appVersion: "1.5.0", isLocalMac: local, installedByApp: ours)
    }

    func testVersionOrder() {
        XCTAssertTrue(BridgeVersion.isOlder("1.9.0", than: "1.10"))
        XCTAssertFalse(BridgeVersion.isOlder("1.5", than: "1.5.0"))
        XCTAssertTrue(BridgeVersion.isOlder(nil, than: "1.5.0"))
        XCTAssertTrue(BridgeVersion.isOlder("junk", than: "1.0"))
        XCTAssertFalse(BridgeVersion.isOlder("2.0", than: "1.9.9"))
    }

    func testReadsVersionFile() {
        XCTAssertEqual(BridgeVersion.inVersionFile("\"\"\"The VERSION.\"\"\"\nVERSION = \"1.5.0\"\n"), "1.5.0")
        XCTAssertNil(BridgeVersion.inVersionFile("nothing"))
    }

    func testBridgeWithoutAnUpdater() {
        XCTAssertEqual(plan(status(version: nil)), .showCommand)
        XCTAssertEqual(plan(status(version: nil), local: true, ours: true), .installHere)
        // Someone's own copy on this Mac is never changed by the app.
        XCTAssertEqual(plan(status(version: nil), local: true, ours: false), .showCommand)
    }

    func testBridgeWithAnUpdaterIsAskedOnlyWhenNobodyChose() {
        XCTAssertEqual(plan(status(version: "1.4.0", choice: "unset")), .askBridge)
        XCTAssertEqual(plan(status(version: "1.4.0", choice: "on")), .none)
        XCTAssertEqual(plan(status(version: "1.4.0", choice: "off")), .none)
        XCTAssertEqual(plan(status(version: "1.4.0", choice: "unset", state: "unsupported")), .none)
        XCTAssertEqual(plan(status(version: "1.5.0", choice: "unset")), .none)
        XCTAssertEqual(plan(status(version: "1.6.0", choice: "unset")), .none)
    }

    func testDecodesStatusWithAndWithoutUpdateBlock() throws {
        let new = #"{"ok":true,"babies":[],"version":"1.5.0","update":{"auto":true,"choice":"on","latest":"1.6.0","state":"waiting","message":null}}"#
        let s = try BridgeJSONDecoder.make().decode(BridgeStatusResponse.self, from: Data(new.utf8))
        XCTAssertEqual(s.update, BridgeUpdateInfo(auto: true, choice: "on", latest: "1.6.0", state: "waiting"))
        let old = try BridgeJSONDecoder.make().decode(BridgeStatusResponse.self, from: Data(#"{"ok":true,"babies":[]}"#.utf8))
        XCTAssertNil(old.version)
        XCTAssertNil(old.update)
    }

    func testReleaseNeedsTheRightSignatureAndHash() throws {
        let key = Curve25519.Signing.PrivateKey()
        let pub = key.publicKey.rawRepresentation.base64EncodedString()
        let tarball = Data("release".utf8)
        let sha = SHA256.hash(data: tarball).map { String(format: "%02x", $0) }.joined()
        let manifest = Data("{\"version\":\"1.5.0\",\"commit\":\"c\",\"sha256\":\"\(sha)\",\"size\":\(tarball.count)}".utf8)
        let sig = Data(try key.signature(for: manifest).base64EncodedString().utf8)

        let release = try XCTUnwrap(SignedBridgeRelease.verify(manifest: manifest, signature: sig, publicKey: pub))
        XCTAssertEqual(release.version, "1.5.0")
        XCTAssertTrue(release.matches(tarball: tarball))
        XCTAssertFalse(release.matches(tarball: Data("release!".utf8)))
        XCTAssertNil(SignedBridgeRelease.verify(manifest: manifest + Data(" ".utf8), signature: sig, publicKey: pub))
        XCTAssertNil(SignedBridgeRelease.verify(manifest: manifest, signature: sig))
        XCTAssertNil(SignedBridgeRelease.verify(manifest: manifest, signature: Data("no".utf8), publicKey: pub))
    }

    func testEnvSettingKeepsOtherLines() {
        XCTAssertEqual(EnvFile.setting("A", to: "1", in: ""), "A=1\n")
        XCTAssertEqual(EnvFile.setting("A", to: "1", in: "T=x\n# A=0\nA=0\nB=2\n"), "T=x\n# A=0\nA=1\nB=2\n")
    }
}
