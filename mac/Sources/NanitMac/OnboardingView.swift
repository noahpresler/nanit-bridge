import AppKit
import NanitMacCore
import SwiftUI

public enum OnboardingStep: Equatable {
    case scanning
    case ready(DiscoveredBridge)
    case picker([DiscoveredBridge])
    case empty
    case manualEntry(prefillAddress: String, errorMessage: String?, requiresToken: Bool)
    case localNetworkBlocked
    case pairingConfirm(ParsedPairingLink, DiscoveredBridge?)
}

/// Option 1 (Auto-detect compact sheet) onboarding flow matching the critic-approved
/// Quiet Wonder Light/Dark design across all 6 edge states.
struct OnboardingView: View {
    @ObservedObject var discovery: BridgeDiscovery
    let initialPairingLink: ParsedPairingLink?
    let onComplete: (BridgeEndpointConfig, Bool) -> Void
    let onCancel: () -> Void

    @State private var step: OnboardingStep = .scanning
    @State private var startAtLogin: Bool = LoginItemController.isEnabled
    @State private var selectedBridgeID: String?
    @State private var manualInput: String = ""
    @State private var manualToken: String = ""
    @State private var isConnecting: Bool = false
    @State private var copiedInstallCommand: Bool = false
    @State private var snapshotImage: NSImage?

    private let installCommand = "git clone https://github.com/noahpresler/nanit-bridge.git"

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            content
        }
        .padding(24)
        .frame(width: 448)
        .background(MiaraPalette.background)
        .onAppear {
            if let link = initialPairingLink {
                enterPairingConfirm(link)
            } else {
                startScan()
            }
        }
        .onChange(of: discovery.isScanning) { _, scanning in
            if !scanning, case .scanning = step {
                resolveScanOutcome()
            }
        }
        .onChange(of: discovery.bridges) { _, found in
            if case .scanning = step, let first = found.first, !first.requiresToken {
                // Fast-path: as soon as an open local bridge responds, land immediately!
                discovery.stopScan()
                enterReady(first)
            }
        }
        .onChange(of: discovery.localNetworkBlocked) { _, blocked in
            if blocked, case .scanning = step, discovery.bridges.isEmpty {
                step = .localNetworkBlocked
            }
        }
    }

    @ViewBuilder
    private var content: some View {
        switch step {
        case .scanning:
            scanningView
        case .ready(let bridge):
            readyView(bridge: bridge)
        case .picker(let bridges):
            pickerView(bridges: bridges)
        case .empty:
            emptyView
        case .manualEntry(let address, let errorMsg, let requiresToken):
            manualEntryView(prefillAddress: address, errorMessage: errorMsg, requiresToken: requiresToken)
        case .localNetworkBlocked:
            localNetworkBlockedView
        case .pairingConfirm(let link, let probe):
            pairingConfirmView(link: link, probe: probe)
        }
    }

    // MARK: - 1. Scanning (Loading)

    private var scanningView: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Looking for your bridge")
                .font(MiaraFonts.serif(24))
                .foregroundStyle(MiaraPalette.text)

            HStack(spacing: 10) {
                ProgressView()
                    .controlSize(.small)
                    .tint(MiaraPalette.primary)
                Text("Checking this Mac and home Wi-Fi")
                    .font(MiaraFonts.sans(13))
                    .foregroundStyle(MiaraPalette.textMuted)
                Spacer()
            }
            .padding(14)
            .background(MiaraPalette.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .strokeBorder(MiaraPalette.hairline, lineWidth: 1)
            )

            HStack {
                Spacer()
                Button("Enter address or pairing link instead") {
                    discovery.stopScan()
                    step = .manualEntry(prefillAddress: "", errorMessage: nil, requiresToken: false)
                }
                .buttonStyle(.plain)
                .font(MiaraFonts.sans(12.5, weight: .medium))
                .foregroundStyle(MiaraPalette.primary)
                Spacer()
            }
            .padding(.top, 2)
        }
    }

    // MARK: - 2. Ready (1-Click Auto-Found)

    private func readyView(bridge: DiscoveredBridge) -> some View {
        let childName = bridge.primaryChildName
        let subtitleParts = [
            "Found on \(bridge.hostName)",
            bridge.roomSummary.map { "Room \($0)" },
        ].compactMap { $0 }

        return VStack(alignment: .leading, spacing: 0) {
            Text("Connect to your nursery")
                .font(MiaraFonts.serif(26))
                .foregroundStyle(MiaraPalette.text)

            Text("Appears during naps and stays hidden while \(childName) is awake.")
                .font(MiaraFonts.sans(13))
                .foregroundStyle(MiaraPalette.textMuted)
                .padding(.top, 5)

            VStack(alignment: .leading, spacing: 12) {
                cribPreviewFrame(height: 156)

                HStack(alignment: .center, spacing: 10) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(childName)
                            .font(MiaraFonts.serif(17))
                            .foregroundStyle(MiaraPalette.text)
                            .lineLimit(1)
                        Text(subtitleParts.joined(separator: " · "))
                            .font(MiaraFonts.sans(12))
                            .monospacedDigit()
                            .foregroundStyle(MiaraPalette.textMuted)
                            .lineLimit(1)
                    }
                    Spacer(minLength: 8)
                    Text("Connected")
                        .font(MiaraFonts.sans(12, weight: .medium))
                        .foregroundStyle(MiaraPalette.care)
                }

                Rectangle()
                    .fill(MiaraPalette.hairline)
                    .frame(height: 1)

                HStack {
                    VStack(alignment: .leading, spacing: 1) {
                        Text("Start at login")
                            .font(MiaraFonts.sans(13.5, weight: .medium))
                            .foregroundStyle(MiaraPalette.text)
                        Text("Runs quietly in your menu bar")
                            .font(MiaraFonts.sans(12))
                            .foregroundStyle(MiaraPalette.textMuted)
                    }
                    Spacer()
                    Toggle("", isOn: $startAtLogin)
                        .labelsHidden()
                        .toggleStyle(.switch)
                        .tint(MiaraPalette.primary)
                }
            }
            .padding(14)
            .background(MiaraPalette.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .strokeBorder(MiaraPalette.hairline, lineWidth: 1)
            )
            .padding(.top, 16)

            Button {
                onComplete(bridge.endpoint, startAtLogin)
            } label: {
                Text("Open monitor")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(OnboardingPrimaryButtonStyle())
            .padding(.top, 16)

            HStack {
                Spacer()
                Button("Connect to another Mac or Tailscale") {
                    manualInput = ""
                    manualToken = ""
                    step = .manualEntry(prefillAddress: "", errorMessage: nil, requiresToken: false)
                }
                .buttonStyle(.plain)
                .font(MiaraFonts.sans(12.5, weight: .medium))
                .foregroundStyle(MiaraPalette.primary)
                Spacer()
            }
            .padding(.top, 12)
        }
    }

    // MARK: - 3. Multiple Bridges Picker

    private func pickerView(bridges: [DiscoveredBridge]) -> some View {
        let activeID = selectedBridgeID ?? bridges.first?.id
        return VStack(alignment: .leading, spacing: 12) {
            Text("Choose a nursery")
                .font(MiaraFonts.serif(24))
                .foregroundStyle(MiaraPalette.text)

            VStack(spacing: 8) {
                ForEach(bridges) { b in
                    let isSelected = (b.id == activeID)
                    Button {
                        selectedBridgeID = b.id
                    } label: {
                        HStack(spacing: 10) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(b.primaryChildName)
                                    .font(MiaraFonts.sans(13.5, weight: .medium))
                                    .foregroundStyle(MiaraPalette.text)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                HStack(spacing: 4) {
                                    Text(b.hostName)
                                        .lineLimit(1)
                                        .truncationMode(.tail)
                                    Text(b.requiresToken ? "· Token needed" : "· Ready")
                                        .fixedSize()
                                }
                                .font(MiaraFonts.sans(12))
                                .foregroundStyle(MiaraPalette.textMuted)
                            }
                            .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)

                            Circle()
                                .strokeBorder(
                                    isSelected ? MiaraPalette.primary : MiaraPalette.controlRing,
                                    lineWidth: isSelected ? 5 : 1.5
                                )
                                .frame(width: 16, height: 16)
                        }
                        .padding(.horizontal, 12)
                        .padding(.vertical, 10)
                        .background(
                            isSelected ? MiaraPalette.selectedWash : MiaraPalette.surface,
                            in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 12, style: .continuous)
                                .strokeBorder(
                                    isSelected ? MiaraPalette.primary : MiaraPalette.hairline,
                                    lineWidth: 1
                                )
                        )
                    }
                    .buttonStyle(.plain)
                }
            }

            Button {
                guard let chosen = bridges.first(where: { $0.id == activeID }) ?? bridges.first else { return }
                if chosen.requiresToken {
                    manualInput = chosen.endpoint.baseURLString
                    manualToken = ""
                    step = .manualEntry(prefillAddress: chosen.endpoint.baseURLString, errorMessage: nil, requiresToken: true)
                } else {
                    enterReady(chosen)
                }
            } label: {
                Text("Connect")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(OnboardingPrimaryButtonStyle())
            .padding(.top, 4)

            HStack {
                Spacer()
                Button("Enter address or pairing link instead") {
                    manualInput = ""
                    manualToken = ""
                    step = .manualEntry(prefillAddress: "", errorMessage: nil, requiresToken: false)
                }
                .buttonStyle(.plain)
                .font(MiaraFonts.sans(12.5, weight: .medium))
                .foregroundStyle(MiaraPalette.primary)
                Spacer()
            }
        }
    }

    // MARK: - 4. Empty / No Bridge Found

    private var emptyView: some View {
        let canConnect = !manualInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !isConnecting
        return VStack(alignment: .leading, spacing: 12) {
            Text("No bridge found")
                .font(MiaraFonts.serif(24))
                .foregroundStyle(MiaraPalette.text)

            Text("Paste a pairing link from another Mac, or set up nanit-bridge here.")
                .font(MiaraFonts.sans(13))
                .foregroundStyle(MiaraPalette.textMuted)

            VStack(alignment: .leading, spacing: 5) {
                Text("Pairing link or address")
                    .font(MiaraFonts.sans(11.5, weight: .medium))
                    .foregroundStyle(MiaraPalette.textMuted)
                TextField("nanitmac://connect?…", text: $manualInput)
                    .textFieldStyle(.roundedBorder)
                    .font(MiaraFonts.sans(12.5))
            }

            HStack(alignment: .center, spacing: 8) {
                Text(installCommand)
                    .font(.system(size: 11, design: .monospaced))
                    .foregroundStyle(MiaraPalette.text)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)

                Button(copiedInstallCommand ? "Copied" : "Copy") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(installCommand, forType: .string)
                    copiedInstallCommand = true
                }
                .buttonStyle(.plain)
                .font(MiaraFonts.sans(11.5, weight: .semibold))
                .foregroundStyle(MiaraPalette.primary)
                .padding(.horizontal, 9)
                .padding(.vertical, 5)
                .background(MiaraPalette.surface, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .strokeBorder(MiaraPalette.hairline, lineWidth: 1)
                )
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)
            .background(MiaraPalette.surfaceMuted, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(MiaraPalette.hairline, lineWidth: 1)
            )

            HStack {
                Button("Scan again") {
                    startScan()
                }
                .buttonStyle(OnboardingSecondaryButtonStyle())

                Spacer()

                Button(isConnecting ? "Connecting…" : "Connect") {
                    connectFromManualInput()
                }
                .buttonStyle(OnboardingPrimaryButtonStyle())
                .disabled(!canConnect)
                .opacity(canConnect ? 1.0 : 0.4)
            }
            .padding(.top, 4)
        }
    }

    // MARK: - 5. Manual / Token Error State

    private func manualEntryView(prefillAddress: String, errorMessage: String?, requiresToken: Bool) -> some View {
        let canSubmit = !manualInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !isConnecting
        return VStack(alignment: .leading, spacing: 12) {
            Text(requiresToken ? "Bridge token needed" : "Connect to a bridge")
                .font(MiaraFonts.serif(24))
                .foregroundStyle(MiaraPalette.text)

            VStack(alignment: .leading, spacing: 5) {
                Text("Bridge address or pairing link")
                    .font(MiaraFonts.sans(11.5, weight: .medium))
                    .foregroundStyle(MiaraPalette.textMuted)
                TextField("https://mac-mini.tailnet.ts.net:8443", text: $manualInput)
                    .textFieldStyle(.roundedBorder)
                    .font(MiaraFonts.sans(12.5))
            }

            VStack(alignment: .leading, spacing: 5) {
                Text("Token (optional for same Mac)")
                    .font(MiaraFonts.sans(11.5, weight: .medium))
                    .foregroundStyle(MiaraPalette.textMuted)
                SecureField("Paste token or run bridge.py pair", text: $manualToken)
                    .textFieldStyle(.roundedBorder)
                    .font(MiaraFonts.sans(12.5))
                if let errorMessage, !errorMessage.isEmpty {
                    Text(errorMessage)
                        .font(MiaraFonts.sans(11.5))
                        .foregroundStyle(MiaraPalette.danger)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.top, 2)
                }
            }

            HStack {
                Button("Back") {
                    startScan()
                }
                .buttonStyle(OnboardingSecondaryButtonStyle())

                Spacer()

                Button(isConnecting ? "Connecting…" : (errorMessage != nil ? "Retry" : "Connect")) {
                    connectFromManualInput()
                }
                .buttonStyle(OnboardingPrimaryButtonStyle())
                .disabled(!canSubmit)
                .opacity(canSubmit ? 1.0 : 0.4)
            }
            .padding(.top, 4)
        }
        .onAppear {
            if manualInput.isEmpty && !prefillAddress.isEmpty {
                manualInput = prefillAddress
            }
        }
    }

    // MARK: - 6. Local Network Permission Blocked

    private var localNetworkBlockedView: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Allow Local Network")
                .font(MiaraFonts.serif(24))
                .foregroundStyle(MiaraPalette.text)

            Text("macOS blocked access to your home bridge. Turn on Miara nap monitor in Privacy & Security, then try again.")
                .font(MiaraFonts.sans(13))
                .foregroundStyle(MiaraPalette.textMuted)
                .fixedSize(horizontal: false, vertical: true)

            HStack(spacing: 10) {
                Button {
                    if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork") {
                        NSWorkspace.shared.open(url)
                    }
                } label: {
                    Text("Open System Settings")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(OnboardingPrimaryButtonStyle())

                Button("Retry") {
                    startScan()
                }
                .buttonStyle(OnboardingSecondaryButtonStyle())
            }
            .padding(.top, 4)

            HStack {
                Spacer()
                Button("Use pairing link instead") {
                    step = .manualEntry(prefillAddress: "", errorMessage: nil, requiresToken: false)
                }
                .buttonStyle(.plain)
                .font(MiaraFonts.sans(12.5, weight: .medium))
                .foregroundStyle(MiaraPalette.primary)
                Spacer()
            }
            .padding(.top, 2)
        }
    }

    // MARK: - 7. Pairing Link Confirmation

    private func pairingConfirmView(link: ParsedPairingLink, probe: DiscoveredBridge?) -> some View {
        let hostTitle = probe?.hostName ?? link.displayName ?? link.endpoint.baseHTTPURL.host ?? "Bridge"
        let childName = probe?.primaryChildName ?? "your"
        let hostSub = link.endpoint.baseHTTPURL.host ?? link.endpoint.baseURLString

        return VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                Text("Pair with \(hostTitle)")
                    .font(MiaraFonts.serif(24))
                    .foregroundStyle(MiaraPalette.text)
                Text(probe != nil ? "Ready to connect to \(childName)’s nursery." : "Checking connection to \(hostTitle)…")
                    .font(MiaraFonts.sans(13))
                    .foregroundStyle(MiaraPalette.textMuted)
            }

            VStack(alignment: .leading, spacing: 10) {
                cribPreviewFrame(height: 118)

                HStack {
                    VStack(alignment: .leading, spacing: 1) {
                        Text(probe?.primaryChildName ?? hostTitle)
                            .font(MiaraFonts.serif(16.5))
                            .foregroundStyle(MiaraPalette.text)
                            .lineLimit(1)
                        Text(hostSub)
                            .font(MiaraFonts.sans(12))
                            .foregroundStyle(MiaraPalette.textMuted)
                            .lineLimit(1)
                            .truncationMode(.tail)
                    }
                    Spacer()
                    Text(probe != nil ? "Ready" : "Checking…")
                        .font(MiaraFonts.sans(12, weight: .medium))
                        .foregroundStyle(MiaraPalette.care)
                }

                Rectangle()
                    .fill(MiaraPalette.hairline)
                    .frame(height: 1)

                HStack {
                    Text("Start at login")
                        .font(MiaraFonts.sans(13, weight: .medium))
                        .foregroundStyle(MiaraPalette.text)
                    Spacer()
                    Toggle("", isOn: $startAtLogin)
                        .labelsHidden()
                        .toggleStyle(.switch)
                        .tint(MiaraPalette.primary)
                }
            }
            .padding(12)
            .background(MiaraPalette.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .strokeBorder(MiaraPalette.hairline, lineWidth: 1)
            )

            HStack(spacing: 10) {
                Button("Cancel") {
                    onCancel()
                }
                .buttonStyle(OnboardingSecondaryButtonStyle())

                Button {
                    onComplete(probe?.endpoint ?? link.endpoint, startAtLogin)
                } label: {
                    Text("Connect")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(OnboardingPrimaryButtonStyle())
                .disabled(isConnecting)
            }
            .padding(.top, 2)
        }
    }

    // MARK: - Shared Preview Frame

    private func cribPreviewFrame(height: CGFloat) -> some View {
        ZStack(alignment: .topLeading) {
            if let snapshotImage {
                Image(nsImage: snapshotImage)
                    .resizable()
                    .scaledToFill()
                    .frame(maxWidth: .infinity)
                    .frame(height: height)
                    .clipped()
            } else {
                ZStack {
                    MiaraPalette.standGround
                    Text("Live preview ready once monitor opens")
                        .font(MiaraFonts.sans(12))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                }
                .frame(maxWidth: .infinity)
                .frame(height: height)
            }

            HStack(spacing: 5) {
                Circle()
                    .fill(MiaraPalette.healthDark)
                    .frame(width: 6, height: 6)
                Text("Live preview")
                    .font(MiaraFonts.sans(11, weight: .medium))
                    .foregroundStyle(MiaraPalette.charcoalInk)
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(MiaraPalette.standGround.opacity(0.82), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
            .padding(8)
        }
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(MiaraPalette.hairline, lineWidth: 0.5)
        )
    }

    // MARK: - Actions & Probing

    private func startScan() {
        snapshotImage = nil
        step = .scanning
        discovery.startScan()
    }

    private func resolveScanOutcome() {
        let found = discovery.bridges
        if found.isEmpty {
            if discovery.localNetworkBlocked {
                step = .localNetworkBlocked
            } else {
                step = .empty
            }
        } else if found.count == 1 {
            let one = found[0]
            if one.requiresToken {
                manualInput = one.endpoint.baseURLString
                manualToken = ""
                step = .manualEntry(prefillAddress: one.endpoint.baseURLString, errorMessage: nil, requiresToken: true)
            } else {
                enterReady(one)
            }
        } else {
            selectedBridgeID = found.first?.id
            step = .picker(found)
        }
    }

    private func enterReady(_ bridge: DiscoveredBridge) {
        step = .ready(bridge)
        loadSnapshot(for: bridge)
    }

    private func enterPairingConfirm(_ link: ParsedPairingLink) {
        step = .pairingConfirm(link, nil)
        isConnecting = true
        Task {
            let res = await discovery.probeEndpoint(link.endpoint, hostHint: link.displayName)
            isConnecting = false
            switch res {
            case .success(let discovered):
                step = .pairingConfirm(link, discovered)
                loadSnapshot(for: discovered)
            case .failure(.unauthorized):
                manualInput = link.endpoint.baseURLString
                manualToken = link.endpoint.token ?? ""
                let host = link.displayName ?? link.endpoint.baseHTTPURL.host ?? "your bridge"
                step = .manualEntry(
                    prefillAddress: link.endpoint.baseURLString,
                    errorMessage: "Token not accepted. Run bridge.py pair on \(host).",
                    requiresToken: true
                )
            case .failure(.network(let msg)) where msg.localizedCaseInsensitiveContains("Local Network"):
                step = .localNetworkBlocked
            case .failure(let err):
                manualInput = link.endpoint.baseURLString
                manualToken = link.endpoint.token ?? ""
                step = .manualEntry(
                    prefillAddress: link.endpoint.baseURLString,
                    errorMessage: err.localizedDescription,
                    requiresToken: false
                )
            }
        }
    }

    private func connectFromManualInput() {
        guard let parsed = PairingLinkParser.parse(manualInput, fallbackToken: manualToken.isEmpty ? nil : manualToken) else {
            step = .manualEntry(
                prefillAddress: manualInput,
                errorMessage: "Enter a bridge URL or a nanitmac:// pairing link.",
                requiresToken: false
            )
            return
        }
        if parsed.isDeepLink {
            enterPairingConfirm(parsed)
            return
        }
        isConnecting = true
        Task {
            let res = await discovery.probeEndpoint(parsed.endpoint, hostHint: parsed.displayName)
            isConnecting = false
            switch res {
            case .success(let discovered):
                enterReady(discovered)
            case .failure(.unauthorized):
                let host = parsed.displayName ?? "your bridge"
                step = .manualEntry(
                    prefillAddress: parsed.endpoint.baseURLString,
                    errorMessage: "Token not accepted. Run bridge.py pair on \(host).",
                    requiresToken: true
                )
            case .failure(.network(let msg)) where msg.localizedCaseInsensitiveContains("Local Network"):
                step = .localNetworkBlocked
            case .failure(let err):
                step = .manualEntry(
                    prefillAddress: parsed.endpoint.baseURLString,
                    errorMessage: err.localizedDescription,
                    requiresToken: false
                )
            }
        }
    }

    private func loadSnapshot(for bridge: DiscoveredBridge) {
        guard let uid = bridge.status?.babies.first?.babyUID else { return }
        let req = bridge.endpoint.authorizedRequest(url: bridge.endpoint.snapshotURL(babyUID: uid))
        Task {
            let cfg = URLSessionConfiguration.ephemeral
            cfg.timeoutIntervalForRequest = 6
            cfg.connectionProxyDictionary = [:]
            let session = URLSession(configuration: cfg)
            if let (data, resp) = try? await session.data(for: req),
               let http = resp as? HTTPURLResponse, (200..<300).contains(http.statusCode),
               let img = NSImage(data: data) {
                snapshotImage = img
            }
        }
    }
}

private struct OnboardingPrimaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(MiaraFonts.sans(13, weight: .semibold))
            .foregroundStyle(MiaraPalette.onPrimary)
            .frame(height: 38)
            .padding(.horizontal, 15)
            .background(MiaraPalette.primary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .opacity(configuration.isPressed ? 0.85 : 1.0)
            .scaleEffect(configuration.isPressed ? 0.98 : 1.0)
            .animation(.easeOut(duration: 0.12), value: configuration.isPressed)
    }
}

private struct OnboardingSecondaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(MiaraFonts.sans(13, weight: .medium))
            .foregroundStyle(MiaraPalette.text)
            .frame(height: 38)
            .padding(.horizontal, 14)
            .background(MiaraPalette.surfaceMuted, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .strokeBorder(MiaraPalette.hairline, lineWidth: 1)
            )
            .opacity(configuration.isPressed ? 0.82 : 1.0)
            .scaleEffect(configuration.isPressed ? 0.98 : 1.0)
            .animation(.easeOut(duration: 0.12), value: configuration.isPressed)
    }
}
