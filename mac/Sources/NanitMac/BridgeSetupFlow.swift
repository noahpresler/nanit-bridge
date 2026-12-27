import AppKit
import Foundation
import NanitMacCore

/// State and orchestration for "On this Mac": download the bridge, sign in to Nanit, optionally
/// link Miara, start it. The Nanit password lives here in memory only and is cleared once
/// sign-in completes (or the flow is left).
@MainActor
final class BridgeSetupFlow: ObservableObject {
    enum Install: Equatable {
        case idle
        case downloading(done: Int64, total: Int64)
        case installing(String)
        case ready
        case failed(String, network: Bool)
    }

    @Published var install: Install = .idle
    @Published var email = ""
    @Published var password = ""
    @Published var code = ""
    @Published var busy = false
    @Published var showWhatsMiara = false
    @Published var children: [AppSetupMessage.Child] = []
    @Published var babyName = "your baby"
    @Published var miaraCode = ""
    @Published var miaraExpiresAt: Date?
    @Published var miaraLinked = false
    @Published var sentTo: String?

    /// Wired by the island model.
    /// Off in the preview renderer, which draws steps without touching the network or disk.
    var autoStartsInstall = true
    /// Opened from the menu bar to link Miara on an installed bridge: no preferences afterwards.
    var reconnectOnly = false
    var go: (SetupStep) -> Void = { _ in }
    var isOnThisMacStep: () -> Bool = { false }
    var probe: (BridgeEndpointConfig) async -> DiscoveredBridge? = { _ in nil }

    private var babies: [AppSetupMessage.Baby] = []
    private var mfaToken = ""
    private var miaraURL: URL?
    private var installTask: Task<Void, Never>?
    private var commandTask: Task<Void, Never>?
    private var miaraProcess: AppSetupProcess?
    private var signInQueued = false

    var wantsMiaraLine: String { miaraLinked ? "Logging \(babyName)’s sleep to Miara" : "Not logging to Miara" }

    // MARK: Download

    func startInstall() {
        if case .ready = install { return }
        if installTask != nil { return }
        install = .idle
        let report: @Sendable (BridgeInstallProgress) -> Void = { [weak self] p in
            Task { @MainActor in self?.apply(p) }
        }
        installTask = Task { [weak self] in
            do {
                try await BridgeInstaller.install(progress: report)
                self?.install = .ready
                self?.installTask = nil
                if self?.signInQueued == true { self?.signInQueued = false; self?.runSignIn() }
            } catch is CancellationError {
                self?.installTask = nil
            } catch {
                let e = error as? BridgeInstallError
                self?.installTask = nil
                self?.install = .failed(e?.message ?? "The bridge couldn’t be installed. Try again.", network: e?.isNetwork ?? false)
                self?.busy = false
                self?.signInQueued = false
                if self?.isOnThisMacStep() == true { self?.go(.macDownloadFailed) }
            }
        }
    }

    private func apply(_ p: BridgeInstallProgress) {
        if case .failed = install { return }
        switch p {
        case .downloading(let d, let t): install = .downloading(done: d, total: t)
        case .installing(let s): install = .installing(s)
        case .ready: install = .ready
        }
    }

    func retryDownload() {
        installTask = nil
        startInstall()
        go(.macSignIn(error: nil))
    }

    // MARK: Nanit

    var canSignIn: Bool {
        !busy && email.trimmingCharacters(in: .whitespaces).contains("@") && !password.isEmpty
    }

    func signIn() {
        guard canSignIn else { return }
        busy = true
        guard install == .ready else { signInQueued = true; startInstall(); return }
        runSignIn()
    }

    /// Back from sign-in: stop waiting on the download, keep what they typed.
    func abandonSignIn() {
        signInQueued = false
        busy = false
    }

    private func runSignIn() {
        run("nanit-sign-in", input: credentials()) { [weak self] m in self?.handleNanit(m, fromCode: false) }
    }

    func resendCode() {
        busy = true
        run("nanit-sign-in", input: credentials()) { [weak self] m in self?.handleNanit(m, fromCode: true) }
    }

    func submitCode() {
        guard code.count == 6, !busy else { return }
        busy = true
        var input = credentials()
        input["mfa_token"] = mfaToken
        input["code"] = code
        run("nanit-code", input: input) { [weak self] m in self?.handleNanit(m, fromCode: true) }
    }

    private func credentials() -> [String: String] {
        ["email": email.trimmingCharacters(in: .whitespaces), "password": password]
    }

    private func handleNanit(_ m: AppSetupMessage, fromCode: Bool) {
        busy = false
        switch m.status {
        case "code_sent":
            mfaToken = m.mfaToken ?? ""
            sentTo = m.sentTo
            code = ""
            go(.macCode(error: nil))
        case "signed_in":
            babies = m.babies
            babyName = m.babies.first?.name ?? "your baby"
            clearSecrets()
            go(.macMiaraOffer(error: nil))
        default:
            let msg = m.message ?? "Nanit didn’t accept that. Check the details and try again."
            go(fromCode ? .macCode(error: msg) : .macSignIn(error: msg))
        }
    }

    func clearSecrets() {
        password = ""
        code = ""
        mfaToken = ""
    }

    // MARK: Miara

    func connectMiara() {
        busy = true
        showWhatsMiara = false
        miaraProcess?.terminate()
        let process = AppSetupProcess(command: "miara-link", input: ["name": Host.current().localizedName ?? "This Mac"])
        miaraProcess = process
        commandTask?.cancel()
        commandTask = Task { [weak self] in
            for await m in process.messages {
                guard let self, !Task.isCancelled else { return }
                switch m.status {
                case "open":
                    self.miaraURL = m.url.flatMap(URL.init(string:))
                    self.miaraCode = Self.spaced(m.code ?? "")
                    self.miaraExpiresAt = Date().addingTimeInterval(TimeInterval(m.expiresIn ?? 600))
                    self.openMiaraPage()
                    self.go(.macMiaraApprove)
                case "approved":
                    self.miaraLinked = true
                    self.miaraProcess = nil
                    self.busy = false
                    self.children = m.children
                    if m.children.count > 1 {
                        self.go(.macChooseChild)
                    } else {
                        self.startBridge()
                    }
                    return
                case "denied":
                    self.busy = false
                    self.go(.macMiaraOffer(error: "Miara wasn’t approved. Try again or skip it for now."))
                    return
                case "expired":
                    self.busy = false
                    self.go(.macMiaraOffer(error: "That code ran out. Try again or skip it for now."))
                    return
                default:
                    self.busy = false
                    self.go(.macMiaraOffer(error: m.message ?? "Miara couldn’t be reached. Try again or skip it for now."))
                    return
                }
            }
        }
    }

    func openMiaraPage() {
        if let miaraURL { NSWorkspace.shared.open(miaraURL) }
    }

    static func spaced(_ code: String) -> String {
        let c = code.trimmingCharacters(in: .whitespaces)
        guard !c.contains(" "), c.count == 6 else { return c }
        return String(c.prefix(3)) + " " + String(c.suffix(3))
    }

    func chooseChild(_ child: AppSetupMessage.Child) {
        babyName = child.name
        startBridge(childID: child.id)
    }

    func skipMiara() {
        miaraLinked = false
        startBridge()
    }

    // MARK: Start

    func startBridge(childID: String? = nil) {
        busy = true
        go(.macStarting)
        run("start", input: childID.map { ["child_id": $0] } ?? [:]) { [weak self] m in
            guard let self else { return }
            self.busy = false
            guard m.status == "running", let base = m.localURL else {
                self.go(.macMiaraOffer(error: m.message ?? "The bridge didn’t start. Try again."))
                return
            }
            self.miaraLinked = m.miara ?? self.miaraLinked
            Task {
                let cfg = BridgeEndpointConfig(baseURLString: base, token: m.token)
                var bridge: DiscoveredBridge?
                for _ in 0..<10 where bridge == nil {
                    bridge = await self.probe(cfg)
                    if bridge == nil { try? await Task.sleep(for: .seconds(1)) }
                }
                self.runningBridge = bridge ?? DiscoveredBridge(
                    endpoint: cfg, hostName: "This Mac", isLocalMac: true, status: nil, requiresToken: false
                )
                self.go(.macRunning)
            }
        }
    }

    /// The bridge to hand to preferences once the parent taps Continue.
    var runningBridge: DiscoveredBridge?

    // MARK: Plumbing

    private func run(_ command: String, input: [String: String]?, then handle: @escaping @MainActor (AppSetupMessage) -> Void) {
        let process = AppSetupProcess(command: command, input: input)
        commandTask?.cancel()
        commandTask = Task {
            for await m in process.messages {
                guard !Task.isCancelled else { return }
                handle(m)
                return
            }
        }
    }

    /// Leaving setup: stop anything running and forget the password.
    func cancel() {
        installTask?.cancel()
        commandTask?.cancel()
        miaraProcess?.terminate()
        clearSecrets()
    }
}
