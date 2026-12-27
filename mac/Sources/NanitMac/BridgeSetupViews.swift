import AppKit
import NanitMacCore
import SwiftUI

/// The "no bridge answered" steps: choose where to run it, then each way through.
extension SetupIslandView {
    static let repoURL = URL(string: "https://github.com/noahpresler/nanit-bridge")!
    static let otherComputerCommand = "git clone https://github.com/noahpresler/nanit-bridge && nanit-bridge/install.sh"
    static let agentPrompt = "Set up nanit-bridge on this computer by following github.com/noahpresler/nanit-bridge/blob/main/skills/nanit-setup/SKILL.md. Ask me before connecting it to Miara."

    private var flow: BridgeSetupFlow { model.flow }

    private func flowBinding(_ key: ReferenceWritableKeyPath<BridgeSetupFlow, String>) -> Binding<String> {
        Binding(get: { model.flow[keyPath: key] }, set: { model.flow[keyPath: key] = $0 })
    }

    private func title(_ text: String) -> some View {
        Text(text)
            .font(MiaraFonts.serif(20))
            .foregroundStyle(MiaraPalette.charcoalInk)
            .fixedSize(horizontal: false, vertical: true)
    }

    private func body(_ text: String, topPadding: CGFloat = 6) -> some View {
        Text(text)
            .font(MiaraFonts.sans(12.5))
            .foregroundStyle(MiaraPalette.charcoalInkMuted)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.top, topPadding)
    }

    private func errorLine(_ text: String?) -> some View {
        Group {
            if let text {
                Label {
                    Text(text).fixedSize(horizontal: false, vertical: true)
                } icon: {
                    Image(systemName: "exclamationmark.circle")
                }
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.clayDark)
                .padding(.top, 10)
            }
        }
    }

    private func spinnerLine(_ text: String) -> some View {
        HStack(spacing: 8) {
            ProgressView().controlSize(.small).tint(MiaraPalette.paleOlive)
            Text(text)
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
        }
    }

    // MARK: Choice

    var chooseSetupView: some View {
        let laptop = HostHardware.isLaptop
        return VStack(alignment: .leading, spacing: 0) {
            title("Set up your bridge")
            body("The bridge connects to your Nanit so this Mac can show your baby’s naps. It runs on a computer at home.")

            VStack(spacing: 0) {
                SetupChoiceRow(
                    title: "On this Mac",
                    detail: laptop ? "About 2 minutes. Closing the lid pauses logging." : "About 2 minutes.",
                    emphasized: true
                ) { model.chooseThisMac() }
                SetupHairline()
                SetupChoiceRow(title: "On another computer", detail: "Best on one that stays on, like a Mac mini.") { model.chooseAnotherComputer() }
                SetupHairline()
                SetupChoiceRow(
                    title: "With a coding agent",
                    detail: "Claude Code, Codex, Antigravity or any agent that runs commands."
                ) { model.chooseCodingAgent() }
            }
            .padding(.top, 8)

            HStack {
                Button("I have a pairing link") { model.enterAddressInstead() }
                    .buttonStyle(.plain)
                    .font(MiaraFonts.sans(12.5, weight: .medium))
                    .foregroundStyle(MiaraPalette.paleOlive)
                Spacer()
                SetupTextButton("Not now") { model.closeSetup() }
            }
            .padding(.top, 14)
        }
    }

    // MARK: On this Mac

    private var downloadHeader: some View {
        VStack(alignment: .leading, spacing: 6) {
            switch flow.install {
            case .downloading(let done, let total):
                let a = BridgeInstallLayout.megabytes(done), b = BridgeInstallLayout.megabytes(total)
                Text("Downloading the bridge · \(a) of \(max(a, b)) MB")
                SetupProgressBar(fraction: total > 0 ? Double(done) / Double(total) : nil)
            case .installing(let step):
                Text("\(step) · this takes a minute")
                SetupProgressBar(fraction: nil)
            case .ready:
                Text("The bridge is ready")
                    .foregroundStyle(MiaraPalette.careDark)
            case .idle, .failed:
                Text("Starting the download")
                SetupProgressBar(fraction: nil)
            }
        }
        .font(MiaraFonts.sans(12))
        .monospacedDigit()
        .foregroundStyle(MiaraPalette.charcoalInkMuted)
        .padding(.bottom, 14)
    }

    func macSignInView(error: String?) -> some View {
        let waiting = flow.busy && flow.install != .ready
        return VStack(alignment: .leading, spacing: 0) {
            downloadHeader
            title("Sign in to Nanit")
            VStack(spacing: 8) {
                SetupField(placeholder: "Nanit email", text: flowBinding(\.email))
                SetupField(placeholder: "Password", text: flowBinding(\.password), secure: true)
                    .onSubmit { flow.signIn() }
            }
            .padding(.top, 10)
            Text("Sent only to Nanit; Miara never sees it. The bridge on this Mac keeps Nanit’s sign-in token, not your password.")
                .font(MiaraFonts.sans(12))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 10)
            Button("Source on GitHub ↗") { NSWorkspace.shared.open(Self.repoURL) }
                .buttonStyle(.plain)
                .font(MiaraFonts.sans(12, weight: .medium))
                .foregroundStyle(MiaraPalette.paleOlive)
                .padding(.top, 4)
            errorLine(error)
            HStack {
                SetupTextButton("Back") { model.backToChoices() }
                Spacer()
                Button {
                    flow.signIn()
                } label: {
                    HStack(spacing: 6) {
                        if flow.busy { ProgressView().controlSize(.mini).tint(MiaraPalette.onPrimaryDark) }
                        Text(waiting ? "Waiting for the download" : (flow.busy ? "Signing in" : "Sign in"))
                    }
                }
                .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                .disabled(!flow.canSignIn)
                .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 16)
        }
    }

    func macCodeView(error: String?) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            title("Enter the code Nanit sent")
            body(flow.sentTo.map { "Sent to \($0), on your Nanit account." } ?? "Texted to the phone on your Nanit account.")
            SetupCodeBoxes(code: flowBinding(\.code)) { flow.submitCode() }
                .padding(.top, 12)
            errorLine(error)
            HStack {
                SetupTextButton("Send a new code") { flow.resendCode() }
                    .disabled(flow.busy)
                Spacer()
                Button {
                    flow.submitCode()
                } label: {
                    HStack(spacing: 6) {
                        if flow.busy { ProgressView().controlSize(.mini).tint(MiaraPalette.onPrimaryDark) }
                        Text(flow.busy ? "Checking" : "Continue")
                    }
                }
                .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                .disabled(flow.code.count != 6 || flow.busy)
                .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 16)
        }
    }

    func macMiaraOfferView(error: String?) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            title("Keep a log in Miara too?")
            if flow.showWhatsMiara {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Miara is a free baby tracker for iPhone and Android: feeds, diapers and sleep in one log your whole household shares.")
                        .foregroundStyle(MiaraPalette.charcoalInk)
                    Text("No ads, no subscription. Connected, \(flow.babyName)’s Nanit naps show up in it on their own.")
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    Button("getmiara.com ↗") {
                        if let url = URL(string: "https://getmiara.com") { NSWorkspace.shared.open(url) }
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(MiaraPalette.paleOlive)
                    .font(MiaraFonts.sans(12.5, weight: .medium))
                }
                .font(MiaraFonts.sans(12.5))
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 6)
            } else {
                body("Miara saves every nap and night from your Nanit, so everyone who cares for \(flow.babyName) sees the same day. You can connect it later from the menu bar.")
                Button("What’s Miara?") { flow.showWhatsMiara = true }
                    .buttonStyle(.plain)
                    .font(MiaraFonts.sans(12.5, weight: .medium))
                    .foregroundStyle(MiaraPalette.paleOlive)
                    .padding(.top, 8)
            }
            errorLine(error)
            HStack {
                SetupTextButton("Not now") { flow.reconnectOnly ? model.closeSetup() : flow.skipMiara() }
                Spacer()
                Button {
                    flow.connectMiara()
                } label: {
                    HStack(spacing: 6) {
                        if flow.busy { ProgressView().controlSize(.mini).tint(MiaraPalette.onPrimaryDark) }
                        Text("Connect Miara")
                    }
                }
                .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                .disabled(flow.busy)
                .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 16)
        }
    }

    var macMiaraApproveView: some View {
        VStack(alignment: .leading, spacing: 0) {
            title("Approve it in Miara")
            body("Miara opened in your browser.\nSign in and check this code matches.\nChoose \(flow.babyName), then Approve.")
            Text("Code to match")
                .font(MiaraFonts.sans(12))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
                .padding(.top, 12)
            Text(flow.miaraCode)
                .font(MiaraFonts.sans(28, weight: .semibold))
                .monospacedDigit()
                .tracking(3)
                .foregroundStyle(MiaraPalette.charcoalInk)
                .textSelection(.enabled)
                .padding(.top, 2)
            spinnerLine("Waiting for approval").padding(.top, 10)
            HStack {
                SetupTextButton("Open the page again") { flow.openMiaraPage() }
                Spacer()
                if let end = flow.miaraExpiresAt {
                    TimelineView(.periodic(from: .now, by: 1)) { ctx in
                        let left = max(0, Int(end.timeIntervalSince(ctx.date)))
                        Text("Code expires in \(left / 60):\(String(format: "%02d", left % 60))")
                            .font(MiaraFonts.sans(12.5, weight: .medium))
                            .monospacedDigit()
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    }
                }
            }
            .padding(.top, 14)
        }
    }

    var macChooseChildView: some View {
        VStack(alignment: .leading, spacing: 0) {
            title("Which baby is this for?")
            body("Miara has more than one child. Choose the one this Nanit camera watches.")
            VStack(spacing: 0) {
                ForEach(Array(flow.children.enumerated()), id: \.element.id) { index, child in
                    if index > 0 { SetupHairline() }
                    SetupChoiceRow(title: child.name, detail: "Log this Nanit’s naps to \(child.name)") { flow.chooseChild(child) }
                }
            }
            .padding(.top, 8)
        }
    }

    var macStartingView: some View {
        VStack(alignment: .leading, spacing: 0) {
            spinnerLine("Starting the bridge")
            body("Finding the Nanit camera.")
        }
    }

    var macRunningView: some View {
        let miara = flow.miaraLinked
        return VStack(alignment: .leading, spacing: 0) {
            title("\(flow.babyName)’s bridge is running")
            VStack(alignment: .leading, spacing: 5) {
                SetupStatusLine(text: "Found \(flow.babyName)’s Nanit camera", done: true)
                if miara {
                    SetupStatusLine(text: "Logging \(flow.babyName)’s sleep to Miara", done: true)
                } else {
                    HStack(spacing: 0) {
                        SetupStatusLine(text: "Not logging to Miara · ", done: false)
                        Button("Connect") { flow.connectMiara() }
                            .buttonStyle(.plain)
                            .font(MiaraFonts.sans(12, weight: .medium))
                            .foregroundStyle(MiaraPalette.paleOlive)
                    }
                }
                SetupStatusLine(text: "Starts when this Mac starts", done: true)
                SetupStatusLine(text: "Last logged: nothing yet", done: false, plain: true)
            }
            .padding(.top, 10)
            HStack {
                HStack(spacing: 5) {
                    Circle().fill(MiaraPalette.careDark).frame(width: 6, height: 6)
                    Text("Connected")
                        .font(MiaraFonts.sans(12, weight: .medium))
                        .foregroundStyle(MiaraPalette.careDark)
                }
                Spacer()
                Button("Continue") { model.continueFromRunning() }
                    .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                    .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 16)
        }
    }

    var macDownloadFailedView: some View {
        var detail = "Check this Mac’s internet connection. Nothing was saved, and you won’t need a new Nanit code if you try again in the next few minutes."
        if case .failed(let message, _) = flow.install { detail = message }
        return VStack(alignment: .leading, spacing: 0) {
            title("Couldn’t download the bridge")
            Text(detail)
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.clayDark)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 6)
            HStack {
                SetupTextButton("Use another computer") { model.useAnotherComputerInstead() }
                Spacer()
                Button("Try again") { flow.retryDownload() }
                    .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                    .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 16)
        }
    }

    // MARK: Another computer, coding agent

    var otherComputerView: some View {
        watchingView(
            title: "Set it up on the other computer",
            detail: "In Terminal on that computer, run:",
            command: Self.otherComputerCommand
        )
    }

    var codingAgentView: some View {
        watchingView(
            title: "Set it up with a coding agent",
            detail: "Paste this into Claude Code, Codex, Antigravity or another agent on the computer that should run the bridge.",
            command: Self.agentPrompt
        )
    }

    private func watchingView(title text: String, detail: String, command: String) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            title(text)
            body(detail)
            CommandBox(command: command, wraps: true).padding(.top, 10)
            spinnerLine("Looking for it on Wi-Fi and Tailscale").padding(.top, 12)
            HStack {
                SetupTextButton("Back") { model.backToChoices() }
                Spacer()
                Text("Opens here when it’s found")
                    .font(MiaraFonts.sans(12.5, weight: .medium))
                    .foregroundStyle(MiaraPalette.charcoalInkMuted)
            }
            .padding(.top, 14)
        }
    }
}

// MARK: - Parts

private struct SetupChoiceRow: View {
    let title: String
    let detail: String
    var emphasized = false
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(alignment: .center, spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title)
                        .font(MiaraFonts.sans(13, weight: .medium))
                        .foregroundStyle(emphasized ? MiaraPalette.paleOlive : MiaraPalette.charcoalInk)
                    Text(detail)
                        .font(MiaraFonts.sans(11.5))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        .fixedSize(horizontal: false, vertical: true)
                        .multilineTextAlignment(.leading)
                }
                Spacer(minLength: 8)
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(MiaraPalette.charcoalInkMuted)
            }
            .padding(.vertical, 9)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

private struct SetupHairline: View {
    var body: some View {
        Rectangle().fill(MiaraPalette.charcoalHairline.opacity(0.6)).frame(height: 0.5)
    }
}

private struct SetupProgressBar: View {
    /// nil draws a quiet full-width track with no claim about how far along it is.
    let fraction: Double?

    var body: some View {
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                Capsule().fill(MiaraPalette.charcoalMuted)
                if let fraction {
                    Capsule().fill(MiaraPalette.paleOlive)
                        .frame(width: geo.size.width * min(1, max(0, fraction)))
                } else {
                    Capsule().fill(MiaraPalette.paleOlive.opacity(0.5))
                        .frame(width: geo.size.width * 0.25)
                }
            }
        }
        .frame(height: 4)
    }
}

private struct SetupStatusLine: View {
    let text: String
    let done: Bool
    var plain = false

    var body: some View {
        Text(text)
            .font(MiaraFonts.sans(12))
            .foregroundStyle(done ? MiaraPalette.careDark : MiaraPalette.charcoalInkMuted)
            .fixedSize(horizontal: false, vertical: true)
    }
}

/// Six boxes over one invisible field, so typing, pasting and the keyboard all behave.
private struct SetupCodeBoxes: View {
    @Binding var code: String
    let onComplete: () -> Void
    @FocusState private var focused: Bool

    var body: some View {
        ZStack {
            TextField("", text: $code)
                .textFieldStyle(.plain)
                .focused($focused)
                .opacity(0.01)
                .onChange(of: code) { _, new in
                    let digits = String(new.filter(\.isNumber).prefix(6))
                    if digits != new { code = digits }
                    if digits.count == 6 { onComplete() }
                }
            HStack(spacing: 6) {
                ForEach(0..<6, id: \.self) { i in
                    let chars = Array(code)
                    let on = i < chars.count
                    Text(on ? String(chars[i]) : "·")
                        .font(MiaraFonts.sans(17, weight: .medium))
                        .monospacedDigit()
                        .foregroundStyle(on ? MiaraPalette.charcoalInk : MiaraPalette.charcoalInkMuted)
                        .frame(width: 34, height: 38)
                        .background(MiaraPalette.charcoalGreen, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .strokeBorder(on || i == chars.count && focused ? MiaraPalette.paleOlive : MiaraPalette.charcoalHairline, lineWidth: 0.75)
                        )
                }
                Spacer(minLength: 0)
            }
            .allowsHitTesting(false)
        }
        .contentShape(Rectangle())
        .onTapGesture { focused = true }
        .onAppear { focused = true }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Nanit code, 6 digits")
    }
}
