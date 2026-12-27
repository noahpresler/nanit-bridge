import AppKit
import Foundation

/// Moves the app into /Applications when it was opened straight from the disk image
/// (or from a translocated quarantine copy), then reopens it from there.
@MainActor
enum AppMover {
    static let ejectArgument = "--eject-volume"

    /// True when running from a mounted disk image or macOS App Translocation.
    static var needsMove: Bool {
        let path = Bundle.main.bundlePath
        if path.hasPrefix("/Applications/") { return false }
        if path.hasPrefix(NSHomeDirectory() + "/Applications/") { return false }
        return path.hasPrefix("/Volumes/") || path.contains("/AppTranslocation/")
    }

    enum MoveError: LocalizedError {
        case cancelled
        case failed(String)
        var errorDescription: String? {
            switch self {
            case .cancelled: return "Move cancelled. Nothing was changed."
            case .failed(let why): return "Couldn’t move it: \(why)"
            }
        }
    }

    /// Copies this app over /Applications/<name>.app (quitting a running copy there first),
    /// opens the new copy and quits this one. The new copy ejects the disk image.
    static func moveAndRelaunch() throws {
        let source = URL(fileURLWithPath: Bundle.main.bundlePath)
        let destination = URL(fileURLWithPath: "/Applications").appendingPathComponent(source.lastPathComponent)
        let volume = source.path.hasPrefix("/Volumes/")
            ? "/Volumes/" + source.path.dropFirst("/Volumes/".count).split(separator: "/").first.map(String.init)!
            : nil

        // Quit a copy that's already running from Applications.
        let me = ProcessInfo.processInfo.processIdentifier
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
        where app.processIdentifier != me {
            app.terminate()
        }
        Thread.sleep(forTimeInterval: 0.6)

        do {
            if FileManager.default.fileExists(atPath: destination.path) {
                try FileManager.default.trashItem(at: destination, resultingItemURL: nil)
            }
            try FileManager.default.copyItem(at: source, to: destination)
        } catch {
            try copyWithAdministratorPrivileges(from: source, to: destination)
        }
        // The copy came from a downloaded disk image; it's notarized, so clear quarantine
        // to skip a second "downloaded from the internet" prompt.
        _ = try? runProcess("/usr/bin/xattr", ["-dr", "com.apple.quarantine", destination.path])

        let config = NSWorkspace.OpenConfiguration()
        config.createsNewApplicationInstance = true
        if let volume {
            config.arguments = [ejectArgument, volume]
        }
        NSWorkspace.shared.openApplication(at: destination, configuration: config) { _, _ in
            Task { @MainActor in NSApp.terminate(nil) }
        }
    }

    /// Called at launch in the moved copy: ejects the disk image it came from.
    static func ejectVolumeIfAsked() {
        let args = ProcessInfo.processInfo.arguments
        guard let i = args.firstIndex(of: ejectArgument), i + 1 < args.count else { return }
        let volume = args[i + 1]
        guard volume.hasPrefix("/Volumes/") else { return }
        DispatchQueue.global().asyncAfter(deadline: .now() + 2) {
            _ = try? runProcess("/usr/bin/hdiutil", ["detach", volume, "-quiet"])
        }
    }

    private static func copyWithAdministratorPrivileges(from source: URL, to destination: URL) throws {
        func quoted(_ s: String) -> String { "'" + s.replacingOccurrences(of: "'", with: "'\\''") + "'" }
        let shell = "rm -rf \(quoted(destination.path)) && /usr/bin/ditto \(quoted(source.path)) \(quoted(destination.path))"
        let script = "do shell script \"\(shell.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\""))\" with administrator privileges"
        var error: NSDictionary?
        NSAppleScript(source: script)?.executeAndReturnError(&error)
        if let error {
            if (error[NSAppleScript.errorNumber] as? Int) == -128 { throw MoveError.cancelled }
            throw MoveError.failed(error[NSAppleScript.errorMessage] as? String ?? "permission denied")
        }
    }

    @discardableResult
    nonisolated private static func runProcess(_ path: String, _ args: [String]) throws -> Int32 {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: path)
        p.arguments = args
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try p.run()
        p.waitUntilExit()
        return p.terminationStatus
    }
}
