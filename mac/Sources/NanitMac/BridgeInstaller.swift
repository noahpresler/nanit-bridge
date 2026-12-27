import Foundation
import NanitMacCore

enum BridgeInstallProgress: Equatable, Sendable {
    case downloading(done: Int64, total: Int64)
    case installing(String)
    case ready
}

struct BridgeInstallError: LocalizedError, Sendable {
    let message: String
    /// True when the likely cause is this Mac's internet connection.
    let isNetwork: Bool
    var errorDescription: String? { message }
}

/// Puts the bridge under `~/Library/Application Support/Miara nap monitor/bridge`: the tagged source
/// for this app version, a downloaded `uv`, and a Python 3.13 venv with the requirements.
/// Every step checks what is already there, so running it again after a failure carries on
/// (a half-downloaded file resumes) and running it when finished does nothing.
enum BridgeInstaller {
    static var appVersion: String {
        testSetting("NANITMAC_TEST_APP_VERSION") ?? (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? BridgeInstallLayout.fallbackVersion
    }

    static var folder: URL {
        if let dir = testSetting("NANITMAC_TEST_FOLDER") { return URL(fileURLWithPath: dir, isDirectory: true) }
        return BridgeInstallLayout.installFolder()
    }
    private static var label: String { testSetting("NANITMAC_TEST_LABEL") ?? "local.nanit-bridge" }

    /// Debug builds only: point the updater at a throwaway bridge and a locally signed release.
    private static func testSetting(_ name: String) -> String? {
        #if DEBUG
        return ProcessInfo.processInfo.environment[name]
        #else
        return nil
        #endif
    }
    static var python: URL { folder.appendingPathComponent(".venv/bin/python") }
    private static var uv: URL { folder.appendingPathComponent("tools/uv") }

    /// The version in the app's own bridge folder. The bridge updates itself, so its version.py wins
    /// over the marker this installer left.
    static var installedVersion: String? {
        guard FileManager.default.fileExists(atPath: folder.appendingPathComponent("bridge.py").path) else { return nil }
        if let text = try? String(contentsOf: folder.appendingPathComponent("version.py"), encoding: .utf8),
           let v = BridgeVersion.inVersionFile(text) { return v }
        return (try? String(contentsOf: folder.appendingPathComponent(".source-version"), encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Set up completely at some point, whatever its version.
    static var isPresent: Bool {
        let fm = FileManager.default
        return installedVersion != nil
            && fm.fileExists(atPath: folder.appendingPathComponent(".installed").path)
            && fm.isExecutableFile(atPath: python.path)
    }

    /// Set up, and at least as new as this app. Never puts an older bridge over a newer one.
    static var isInstalled: Bool {
        isPresent && !BridgeVersion.isOlder(installedVersion, than: appVersion)
    }

    /// Whether the login item runs the bridge from this app's folder, not from someone's own copy.
    static var isRunningFromAppFolder: Bool {
        let plist = testSetting("NANITMAC_TEST_PLIST").map { URL(fileURLWithPath: $0) }
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents/\(label).plist")
        guard isPresent, let dict = NSDictionary(contentsOf: plist),
              let dir = dict["WorkingDirectory"] as? String else { return false }
        return URL(fileURLWithPath: dir).resolvingSymlinksInPath().path == folder.resolvingSymlinksInPath().path
    }

    static func install(progress report: @escaping @Sendable (BridgeInstallProgress) -> Void) async throws {
        let fm = FileManager.default
        let version = appVersion
        try fm.createDirectory(at: folder.appendingPathComponent("tools"), withIntermediateDirectories: true)
        if isInstalled { report(.ready); return }

        let arm64: Bool = {
            #if arch(arm64)
            true
            #else
            false
            #endif
        }()

        let needSource = installedVersion == nil || BridgeVersion.isOlder(installedVersion, than: version)
        let needUV = !fm.isExecutableFile(atPath: uv.path)

        var finished: Int64 = 0
        var knownTotal: Int64 = 0
        @Sendable func track(_ done: Int64, _ total: Int64, base: Int64, baseTotal: Int64) {
            report(.downloading(done: base + done, total: max(baseTotal + total, base + done)))
        }

        if needSource {
            let file = folder.appendingPathComponent("source.tar.gz")
            let b = finished, bt = knownTotal
            let size = try await download(BridgeInstallLayout.sourceURL(appVersion: version), to: file) { d, t in
                track(d, t, base: b, baseTotal: bt)
            }
            finished += size; knownTotal += size
            report(.installing("Unpacking the bridge"))
            try await run("/usr/bin/tar", ["-xzf", file.path, "-C", folder.path, "--strip-components=1"],
                          failure: "The bridge download was damaged. Try again.", network: true)
            try version.write(to: folder.appendingPathComponent(".source-version"), atomically: true, encoding: .utf8)
            try? fm.removeItem(at: file)
        }
        guard fm.fileExists(atPath: folder.appendingPathComponent("requirements.txt").path) else {
            throw BridgeInstallError(message: "The bridge download didn’t have what it needs. Try again in a few minutes.", isNetwork: false)
        }
        if needUV {
            let file = folder.appendingPathComponent("tools/uv.tar.gz")
            let b = finished, bt = knownTotal
            _ = try await download(BridgeInstallLayout.uvURL(arm64: arm64), to: file) { d, t in
                track(d, t, base: b, baseTotal: bt)
            }
            try await run("/usr/bin/tar", ["-xzf", file.path, "-C", folder.appendingPathComponent("tools").path, "--strip-components=1"],
                          failure: "The download was damaged. Try again.", network: true)
            try? fm.removeItem(at: file)
            try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: uv.path)
        }

        if !fm.isExecutableFile(atPath: python.path) {
            report(.installing("Setting up Python"))
            try await run(uv.path, ["venv", "-p", "3.13", "--managed-python", ".venv"],
                          failure: "Python couldn’t be set up. Check this Mac’s internet connection and try again.", network: true)
        }
        report(.installing("Installing the bridge"))
        try await run(uv.path, ["pip", "install", "-p", ".venv/bin/python", "-r", "requirements.txt", "-r", "requirements-video.txt"],
                      failure: "The bridge’s parts couldn’t be installed. Check this Mac’s internet connection and try again.", network: true)
        try version.write(to: folder.appendingPathComponent(".installed"), atomically: true, encoding: .utf8)
        report(.ready)
    }

    // MARK: Updating the bridge this app installed

    /// Moves a running bridge that has no updater of its own to the newest signed release, turns its
    /// own updates on and restarts it. The new release's `updater.py` does the swap, so the old version
    /// comes back if the new one doesn't start. Returns the version installed.
    static func updateRunningBridge(
        progress: @escaping @Sendable (Double) -> Void,
        willInstall: @MainActor () -> Void,
        willRestart: @MainActor () -> Void
    ) async throws -> String {
        let fm = FileManager.default
        let work = fm.temporaryDirectory.appendingPathComponent("nanit-bridge-\(UUID().uuidString)", isDirectory: true)
        let source = work.appendingPathComponent("source", isDirectory: true)
        try fm.createDirectory(at: source, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: work) }

        func fetch(_ name: String, _ report: @escaping @Sendable (Int64, Int64) -> Void = { _, _ in }) async throws -> URL {
            let file = work.appendingPathComponent(name)
            do {
                _ = try await download(testSetting("NANITMAC_TEST_RELEASE").flatMap { URL(string: "\($0)/\(name)") } ?? SignedBridgeRelease.assetURL(name), to: file, progress: report)
            } catch let e as BridgeInstallError where e.isNetwork {
                throw BridgeInstallError(message: "The update couldn’t be downloaded. Check this Mac’s internet connection. The bridge is still running.", isNetwork: true)
            }
            return file
        }
        let manifest = try Data(contentsOf: await fetch("bridge.json"))
        let signature = try Data(contentsOf: await fetch("bridge.json.sig"))
        guard let release = SignedBridgeRelease.verify(
            manifest: manifest, signature: signature, publicKey: testSetting("NANITMAC_TEST_KEY") ?? SignedBridgeRelease.publicKey
        ) else {
            throw BridgeInstallError(message: "The update’s signature didn’t match, so nothing was installed. The bridge is still running.", isNetwork: false)
        }
        let tarball = try await fetch("nanit-bridge.tar.gz") { done, total in
            progress(total > 0 ? Double(done) / Double(total) : 0)
        }
        guard release.matches(tarball: try Data(contentsOf: tarball)) else {
            throw BridgeInstallError(message: "The download was damaged, so nothing was installed. The bridge is still running.", isNetwork: true)
        }
        await willInstall()
        try await run("/usr/bin/tar", ["-xzf", tarball.path, "-C", source.path, "--strip-components=1"],
                      failure: "The download was damaged, so nothing was installed. The bridge is still running.", network: false)

        let lines = await output(python.path, ["updater.py", "apply", "--folder", folder.path, "--source", source.path], in: source)
        let last = lines.compactMap(AppSetupMessage.parse(line:)).last
        guard last?.status == "updated" else {
            throw BridgeInstallError(message: last?.message ?? "The update couldn’t be installed. The bridge is still on the old version.", isNetwork: false)
        }

        let env = folder.appendingPathComponent(".env")
        let text = (try? String(contentsOf: env, encoding: .utf8)) ?? ""
        try EnvFile.setting("NANIT_AUTO_UPDATE", to: "1", in: text).write(to: env, atomically: true, encoding: .utf8)
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: env.path)

        await willRestart()
        try await run("/bin/launchctl", ["kickstart", "-k", "gui/\(getuid())/\(label)"],
                      failure: "The update is installed, but the bridge didn’t restart. Restart this Mac to finish.", network: false)
        return release.version
    }

    /// Everything a short command prints, line by line. Empty if it couldn't run.
    private static func output(_ tool: String, _ args: [String], in directory: URL) async -> [String] {
        await withCheckedContinuation { cont in
            DispatchQueue.global().async {
                let p = Process(), pipe = Pipe()
                p.executableURL = URL(fileURLWithPath: tool)
                p.arguments = args
                p.currentDirectoryURL = directory
                p.standardOutput = pipe
                p.standardError = FileHandle.nullDevice
                do { try p.run() } catch { cont.resume(returning: []); return }
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                cont.resume(returning: String(decoding: data, as: UTF8.self).split(separator: "\n").map(String.init))
            }
        }
    }

    // MARK: Downloading

    /// Streams `url` to `file`, picking up a partial file from an earlier try. Returns the file size.
    private static func download(
        _ url: URL, to file: URL, progress: @escaping @Sendable (Int64, Int64) -> Void
    ) async throws -> Int64 {
        let fm = FileManager.default
        let part = file.appendingPathExtension("part")
        var have: Int64 = (try? fm.attributesOfItem(atPath: part.path)[.size] as? Int64) ?? 0
        var request = URLRequest(url: url, timeoutInterval: 30)
        if have > 0 { request.setValue("bytes=\(have)-", forHTTPHeaderField: "Range") }
        do {
            let (bytes, response) = try await URLSession.shared.bytes(for: request)
            guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
            if http.statusCode == 416 {
                // The partial file is already the whole thing.
                try? fm.removeItem(at: file)
                try fm.moveItem(at: part, to: file)
                return have
            }
            guard (200..<300).contains(http.statusCode) else {
                throw BridgeInstallError(message: "GitHub didn’t send the bridge (error \(http.statusCode)). Try again in a few minutes.", isNetwork: false)
            }
            if http.statusCode == 200 { have = 0; try? fm.removeItem(at: part) }
            let total = have + max(http.expectedContentLength, 0)
            if !fm.fileExists(atPath: part.path) { fm.createFile(atPath: part.path, contents: nil) }
            let handle = try FileHandle(forWritingTo: part)
            defer { try? handle.close() }
            try handle.seekToEnd()
            var done = have
            var buffer = Data()
            buffer.reserveCapacity(1 << 17)
            for try await byte in bytes {
                buffer.append(byte)
                if buffer.count >= 1 << 17 {
                    try handle.write(contentsOf: buffer)
                    done += Int64(buffer.count)
                    buffer.removeAll(keepingCapacity: true)
                    progress(done, total)
                }
            }
            if !buffer.isEmpty { try handle.write(contentsOf: buffer); done += Int64(buffer.count) }
            progress(done, max(total, done))
            try? handle.close()
            try? fm.removeItem(at: file)
            try fm.moveItem(at: part, to: file)
            return done
        } catch let e as BridgeInstallError {
            throw e
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            throw BridgeInstallError(
                message: "Check this Mac’s internet connection. Nothing was saved, and you won’t need a new Nanit code if you try again in the next few minutes.",
                isNetwork: true
            )
        }
    }

    // MARK: Running tools

    private static func run(_ tool: String, _ args: [String], failure: String, network: Bool) async throws {
        let status: Int32 = await withCheckedContinuation { cont in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: tool)
            p.arguments = args
            p.currentDirectoryURL = folder
            var env = ProcessInfo.processInfo.environment
            env["UV_NO_PROGRESS"] = "1"
            p.environment = env
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
            p.terminationHandler = { cont.resume(returning: $0.terminationStatus) }
            do { try p.run() } catch { cont.resume(returning: -1) }
        }
        if status != 0 { throw BridgeInstallError(message: failure, isNetwork: network) }
    }
}
