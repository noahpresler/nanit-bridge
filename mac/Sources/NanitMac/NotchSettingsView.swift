import NanitMacCore
import SwiftUI

/// The open card's settings: the same choices as the menu bar, without leaving the notch.
/// Takes the card's place (same size) until Done, or until the card closes.
struct NotchSettingsView: View {
    @ObservedObject var model: MonitorAppModel
    let topPad: CGFloat

    @State private var openAtLogin = LoginItemController.isChosen

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .center) {
                Text("Settings")
                    .font(MiaraFonts.serif(18))
                    .foregroundStyle(MiaraPalette.charcoalInk)
                Spacer(minLength: 8)
                Button("Done") { model.showingSettings = false }
                    .buttonStyle(MiaraMutedButtonStyle(compact: true))
                    .keyboardShortcut(.cancelAction)
            }
            .padding(.bottom, 8)

            VStack(spacing: 0) {
                row("Unmute after 5s of crying", isOn: Binding(
                    get: { model.preferences.cryBehavior == .autoUnmute },
                    set: { on in update { $0.cryBehavior = on ? .autoUnmute : .stayMuted } }
                ))
                divider
                row("Cut background hum", isOn: Binding(
                    get: { model.preferences.cleanUpNoise },
                    set: { on in update { $0.cleanUpNoise = on } }
                ))
                divider
                row("Only on home Wi-Fi", isOn: Binding(
                    get: { model.preferences.onlyOnHomeWiFi },
                    set: { model.setOnlyOnHomeWiFi($0) }
                ))
                divider
                row("Open at login", isOn: Binding(
                    get: { openAtLogin },
                    set: { on in
                        LoginItemController.setEnabled(on)
                        openAtLogin = on
                    }
                ))
                if let update = model.bridgeUpdate, update.state != "unsupported" {
                    divider
                    row("Keep bridge updated", isOn: Binding(
                        get: { update.auto },
                        set: { model.setKeepBridgeUpdated($0) }
                    ))
                }
                divider
                HStack {
                    Text("Temperature")
                        .font(MiaraFonts.sans(12.5))
                        .foregroundStyle(MiaraPalette.charcoalInk)
                    Spacer(minLength: 8)
                    Picker("Temperature", selection: Binding(
                        get: { model.useFahrenheit },
                        set: { model.setUseFahrenheit($0) }
                    )) {
                        Text("°F").tag(true)
                        Text("°C").tag(false)
                    }
                    .labelsHidden()
                    .pickerStyle(.segmented)
                    .controlSize(.small)
                    .fixedSize()
                }
                .frame(minHeight: 36)
            }

            Spacer(minLength: 0)
        }
        .padding(.top, topPad)
        .padding(.horizontal, 14)
        .padding(.bottom, 14)
    }

    private var divider: some View {
        Rectangle()
            .fill(MiaraPalette.charcoalHairline.opacity(0.65))
            .frame(height: 1)
    }

    private func row(_ title: String, isOn: Binding<Bool>) -> some View {
        HStack {
            Text(title)
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.charcoalInk)
                .lineLimit(1)
            Spacer(minLength: 8)
            Toggle(title, isOn: isOn)
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.mini)
                .tint(MiaraPalette.paleOlive)
        }
        .frame(minHeight: 36)
    }

    private func update(_ change: (inout MonitorPreferences) -> Void) {
        var p = model.preferences
        change(&p)
        model.updatePreferences(p)
    }
}
