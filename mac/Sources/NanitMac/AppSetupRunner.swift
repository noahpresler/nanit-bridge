import Foundation
import NanitMacCore

/// One `bridge.py app-setup <command>` run inside the install folder. Secrets go in on stdin as
/// one JSON object, never argv; every JSON line the bridge prints arrives in `messages` as it is flushed.
final class AppSetupProcess: @unchecked Sendable {
    let messages: AsyncStream<AppSetupMessage>
    private let process = Process()
    private let continuation: AsyncStream<AppSetupMessage>.Continuation
    private let stdin = Pipe()
    private let stdout = Pipe()
    private let lock = NSLock()
    private var buffer = AppSetupLineBuffer()
    private var sawAny = false

    init(command: String, input: [String: String]?) {
        var cont: AsyncStream<AppSetupMessage>.Continuation!
        messages = AsyncStream { cont = $0 }
        continuation = cont

        process.executableURL = BridgeInstaller.python
        process.arguments = ["bridge.py", "app-setup", command]
        process.currentDirectoryURL = BridgeInstaller.folder
        var env = ProcessInfo.processInfo.environment
        env["PYTHONUNBUFFERED"] = "1"
        process.environment = env
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = FileHandle.nullDevice

        stdout.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard let self, !data.isEmpty else { return }
            self.lock.lock()
            let lines = self.buffer.append(data)
            self.lock.unlock()
            self.emit(lines)
        }
        process.terminationHandler = { [weak self] _ in
            guard let self else { return }
            self.stdout.fileHandleForReading.readabilityHandler = nil
            if let rest = try? self.stdout.fileHandleForReading.readToEnd(), !rest.isEmpty {
                self.lock.lock(); let lines = self.buffer.append(rest); self.lock.unlock()
                self.emit(lines)
            }
            self.lock.lock(); let tail = self.buffer.flush(); let any = self.sawAny; self.lock.unlock()
            self.emit(tail)
            if !any && tail.isEmpty {
                var m = AppSetupMessage(status: "error")
                m.message = "The bridge stopped before it could answer. Try again."
                self.continuation.yield(m)
            }
            self.continuation.finish()
        }
        continuation.onTermination = { [weak self] _ in self?.terminate() }

        do {
            try process.run()
            if let input, let data = try? JSONSerialization.data(withJSONObject: input) {
                stdin.fileHandleForWriting.write(data)
                stdin.fileHandleForWriting.write(Data("\n".utf8))
            }
            try? stdin.fileHandleForWriting.close()
        } catch {
            var m = AppSetupMessage(status: "error")
            m.message = "The bridge couldn’t start on this Mac. Try again."
            continuation.yield(m)
            continuation.finish()
        }
    }

    private func emit(_ lines: [String]) {
        for line in lines {
            if let m = AppSetupMessage.parse(line: line) {
                lock.lock(); sawAny = true; lock.unlock()
                continuation.yield(m)
            }
        }
    }

    func terminate() {
        if process.isRunning { process.terminate() }
    }

    /// Runs to the first message that is not a streamed intermediate one.
    static func first(_ command: String, input: [String: String]? = nil) async -> AppSetupMessage {
        let p = AppSetupProcess(command: command, input: input)
        for await m in p.messages { return m }
        var m = AppSetupMessage(status: "error")
        m.message = "The bridge stopped before it could answer. Try again."
        return m
    }
}
