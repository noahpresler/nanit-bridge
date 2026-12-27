import NanitMacCore
import SwiftUI

/// What the update step is showing for a bridge older than this app.
enum BridgeUpdatePhase: Equatable {
    /// The one question: update now and keep it updated.
    case offer
    case updating(BridgeUpdateProgress)
    /// Said yes during a nap, or while someone is watching the camera.
    case waiting(asleep: String?)
    case done
    /// The bridge went back to the version it had.
    case failed(String)
    /// An older bridge on another computer can't be updated from here the first time.
    case otherComputer
}

enum BridgeUpdateProgress: Equatable {
    case downloading(Double)
    case preparing
    case restarting
}

extension SetupIslandView {
    @ViewBuilder
    func bridgeUpdateView(_ phase: BridgeUpdatePhase, bridge: DiscoveredBridge) -> some View {
        let sleeper = bridge.status?.babies.first { $0.asleep || $0.napActive || $0.settling }
        let asleep = sleeper != nil
        let baby = sleeper?.name ?? bridge.status?.babies.first?.name ?? "your baby"
        let place = bridge.isLocalMac ? "this Mac" : Self.shortHost(bridge.hostName)
        switch phase {
        case .offer:
            updateStep(
                title: "Update the bridge on \(place)?",
                detail: "The bridge connects this app to the camera, and a newer version is ready. The camera goes off for about a minute while it restarts.",
                note: asleep
                    ? "\(baby) is asleep. This update starts when \(baby) wakes. Later ones install on their own."
                    : "Later updates install on their own while \(baby) is awake.",
                noteTint: asleep ? MiaraPalette.healthDark : MiaraPalette.charcoalInkMuted,
                secondary: ("Not now", { model.skipBridgeUpdate(bridge) }),
                primary: (asleep ? "Update after sleep" : "Update bridge", { model.updateBridge(bridge) })
            )
        case .updating(let progress):
            VStack(alignment: .leading, spacing: 0) {
                updateTitle("Updating the bridge")
                updateDetail("The camera is off while the bridge restarts, about a minute.")
                switch progress {
                case .downloading(let fraction):
                    UpdateProgressBar(fraction: fraction).padding(.top, 14)
                    Text("Downloading")
                        .font(MiaraFonts.sans(12))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        .padding(.top, 8)
                case .preparing, .restarting:
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small).tint(MiaraPalette.paleOlive)
                        Text(progress == .restarting ? "Restarting" : "Installing")
                            .font(MiaraFonts.sans(12.5))
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    }
                    .padding(.top, 14)
                }
            }
        case .waiting(let sleeper):
            updateStep(
                title: sleeper.map { "It will update when \($0) is awake" } ?? "It will update when nobody is watching",
                detail: sleeper == nil
                    ? "The camera is open somewhere. The bridge on \(place) restarts once it’s closed. Later updates install on their own too."
                    : "The bridge on \(place) keeps watching until then. Later updates install on their own too.",
                primary: ("Continue", { model.continueAfterUpdate(bridge) })
            )
        case .done:
            updateStep(
                title: "The bridge is up to date",
                detail: "The camera is back on. Later updates install on their own. To stop them, click the moon in the menu bar and turn off Keep bridge updated.",
                primary: ("Continue", { model.continueAfterUpdate(bridge) })
            )
        case .failed(let message):
            updateStep(
                title: "The bridge didn’t update",
                detail: message,
                secondary: ("Not now", { model.skipBridgeUpdate(bridge) }),
                primary: ("Try again", { model.updateBridge(bridge) })
            )
        case .otherComputer:
            VStack(alignment: .leading, spacing: 0) {
                updateTitle("Update the bridge on \(place)")
                updateDetail("A newer version is ready. In Terminal on \(place), open the nanit-bridge folder and run this. The camera goes off for about a minute. Later updates install on their own.")
                CommandBox(command: "git pull && .venv/bin/python bridge.py update --keep-updated", wraps: true)
                    .padding(.top, 12)
                HStack(spacing: 8) {
                    ProgressView().controlSize(.mini).tint(MiaraPalette.paleOlive)
                    Text("Waiting for the new version")
                        .font(MiaraFonts.sans(12))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    Spacer()
                    SetupTextButton("Not now") { model.skipBridgeUpdate(bridge) }
                }
                .padding(.top, 16)
            }
        }
    }

    /// Keeps a long computer name from pushing the title past two lines.
    private static func shortHost(_ name: String) -> String {
        let n = name.hasSuffix(".local") ? String(name.dropLast(6)) : name
        return n.count > 20 ? n.prefix(19).trimmingCharacters(in: .whitespaces) + "…" : n
    }

    private func updateTitle(_ text: String) -> some View {
        Text(text)
            .font(MiaraFonts.serif(20))
            .foregroundStyle(MiaraPalette.charcoalInk)
            .fixedSize(horizontal: false, vertical: true)
    }

    private func updateDetail(_ text: String) -> some View {
        Text(text)
            .font(MiaraFonts.sans(12.5))
            .foregroundStyle(MiaraPalette.charcoalInkMuted)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.top, 6)
    }

    private func updateStep(
        title: String, detail: String, note: String? = nil, noteTint: Color = MiaraPalette.charcoalInk,
        secondary: (String, () -> Void)? = nil, primary: (String, () -> Void)
    ) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            updateTitle(title)
            updateDetail(detail)
            if let note {
                Text(note)
                    .font(MiaraFonts.sans(12.5))
                    .foregroundStyle(noteTint)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.top, 10)
            }
            HStack {
                if let secondary { SetupTextButton(secondary.0, action: secondary.1) }
                Spacer()
                Button(primary.0, action: primary.1)
                    .buttonStyle(SetupPrimaryButtonStyle(fullWidth: false))
                    .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 18)
        }
    }
}

private struct UpdateProgressBar: View {
    let fraction: Double

    var body: some View {
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                Capsule().fill(MiaraPalette.charcoalMuted)
                Capsule().fill(MiaraPalette.paleOlive)
                    .frame(width: geo.size.width * min(1, max(0, fraction)))
            }
        }
        .frame(height: 4)
    }
}
