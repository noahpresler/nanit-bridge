import AppKit
import Carbon
import Combine
import NanitMacCore
import SwiftUI

/// Quiet moon menu bar icon, popover, and global ⌥⌘N shortcut.
@MainActor
public final class StatusBarController: NSObject {
    private let model: MonitorAppModel
    private let updater: UpdaterController
    private let onOpenSetup: () -> Void
    private let miaraConnect: MiaraConnectState
    private let onConnectMiara: () -> Void
    private let statusItem: NSStatusItem
    private let popover: NSPopover
    private var cancellables: Set<AnyCancellable> = []
    private var hotKeyRef: EventHotKeyRef?
    private var eventHandlerRef: EventHandlerRef?

    public init(
        model: MonitorAppModel,
        updater: UpdaterController,
        onOpenSetup: @escaping () -> Void,
        miaraConnect: MiaraConnectState,
        onConnectMiara: @escaping () -> Void
    ) {
        self.model = model
        self.updater = updater
        self.onOpenSetup = onOpenSetup
        self.miaraConnect = miaraConnect
        self.onConnectMiara = onConnectMiara
        self.statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        self.popover = NSPopover()

        super.init()

        popover.behavior = .transient
        popover.animates = true
        popover.contentSize = NSSize(width: 248, height: 224)
        popover.contentViewController = NSHostingController(
            rootView: MenuBarPopoverView(
                model: model,
                updater: updater,
                onOpenSetup: onOpenSetup,
                miaraConnect: miaraConnect,
                onConnectMiara: onConnectMiara
            ) { [weak self] in
                self?.popover.performClose(nil)
            }
        )

        if let button = statusItem.button {
            button.action = #selector(togglePopover(_:))
            button.target = self
            updateStatusIcon(napActive: false, snoozed: false)
        }

        model.$state
            .map { StatusIcon(napActive: $0.baby?.napActive ?? false, snoozed: $0.isSnoozed) }
            .removeDuplicates()
            .receive(on: RunLoop.main)
            .sink { [weak self] icon in
                self?.updateStatusIcon(napActive: icon.napActive, snoozed: icon.snoozed)
            }
            .store(in: &cancellables)

        registerGlobalHotKey()
    }

    deinit {
        if let hotKeyRef {
            UnregisterEventHotKey(hotKeyRef)
        }
        if let eventHandlerRef {
            RemoveEventHandler(eventHandlerRef)
        }
    }

    private struct StatusIcon: Equatable {
        let napActive: Bool
        let snoozed: Bool
    }

    private func updateStatusIcon(napActive: Bool, snoozed: Bool) {
        guard let button = statusItem.button else { return }
        let symbolName = snoozed ? "moon.zzz" : (napActive ? "moon.fill" : "moon")
        let img = NSImage(systemSymbolName: symbolName, accessibilityDescription: "Nanit Notch")
        img?.isTemplate = true
        button.image = img
    }

    @objc private func togglePopover(_ sender: AnyObject?) {
        guard let button = statusItem.button else { return }
        if popover.isShown {
            popover.performClose(sender)
        } else {
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            popover.contentViewController?.view.window?.makeKey()
        }
    }

    /// Registers ⌥⌘N globally via Carbon so manual live peek works without Accessibility prompts.
    private func registerGlobalHotKey() {
        var hotKeyID = EventHotKeyID()
        hotKeyID.signature = OSType(0x4E4D4143) // 'NMAC'
        hotKeyID.id = 1

        var eventType = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )

        let selfPtr = Unmanaged.passUnretained(self).toOpaque()
        let callback: EventHandlerUPP = { _, _, userData in
            guard let userData else { return noErr }
            let controller = Unmanaged<StatusBarController>.fromOpaque(userData).takeUnretainedValue()
            Task { @MainActor in
                controller.model.toggleManualWatch()
            }
            return noErr
        }

        InstallEventHandler(
            GetApplicationEventTarget(),
            callback,
            1,
            &eventType,
            selfPtr,
            &eventHandlerRef
        )

        // kVK_ANSI_N = 0x2D
        RegisterEventHotKey(
            UInt32(kVK_ANSI_N),
            UInt32(optionKey | cmdKey),
            hotKeyID,
            GetApplicationEventTarget(),
            0,
            &hotKeyRef
        )
    }
}

struct MenuBarPopoverView: View {
    @ObservedObject var model: MonitorAppModel
    @ObservedObject var updater: UpdaterController
    let onOpenSetup: () -> Void
    @ObservedObject var miaraConnect: MiaraConnectState
    let onConnectMiara: () -> Void
    let closePopover: () -> Void

    @State private var editingBridge = false
    @State private var choosingSnooze = false
    @State private var openAtLogin = LoginItemController.isChosen
    @State private var loginNeedsApproval = LoginItemController.isChosen && LoginItemController.needsApproval
    @State private var draftURL = ""
    @State private var draftToken = ""

    private var babyName: String {
        model.state.baby?.name ?? "Baby"
    }

    private var isNapActive: Bool {
        model.state.baby?.napActive ?? false
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text(isNapActive ? "\(babyName) is asleep" : "\(babyName) is awake")
                    .font(MiaraFonts.serif(17))
                    .foregroundStyle(MiaraPalette.charcoalInk)
                    .lineLimit(1)

                Text(headerDetail)
                    .font(MiaraFonts.sans(11.5))
                    .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    .fixedSize(horizontal: false, vertical: true)

            }

            Rectangle()
                .fill(MiaraPalette.charcoalHairline)
                .frame(height: 0.5)

            VStack(spacing: 4) {
                popoverButton(
                    title: model.state.shouldShowMonitor ? "Dismiss monitor" : "Watch live",
                    shortcut: "⌥⌘N"
                ) {
                    model.toggleManualWatch()
                    closePopover()
                }

                popoverButton(
                    title: model.state.isPinned ? "Snap back to notch" : "Pin moveable window",
                    shortcut: nil
                ) {
                    if model.state.shouldShowMonitor {
                        model.togglePinned()
                    } else {
                        model.watchLivePinned()
                    }
                    closePopover()
                }

                if model.state.isSnoozed {
                    popoverButton(title: "Resume now", shortcut: nil, emphasized: true) {
                        model.resumeAlerts()
                    }
                } else {
                    popoverButton(title: "Pause alerts", shortcut: choosingSnooze ? nil : "›") {
                        choosingSnooze.toggle()
                    }
                    if choosingSnooze {
                        LazyVGrid(columns: [GridItem(.flexible(), spacing: 4), GridItem(.flexible(), spacing: 4)], spacing: 4) {
                            ForEach(SnoozePreset.allCases) { preset in
                                Button(preset.title) {
                                    model.snooze(preset)
                                    choosingSnooze = false
                                }
                                .buttonStyle(SnoozeChipStyle())
                            }
                        }
                        .padding(.horizontal, 4)
                        .padding(.bottom, 4)
                    }
                }
            }

            Rectangle()
                .fill(MiaraPalette.charcoalHairline)
                .frame(height: 0.5)

            VStack(spacing: 6) {
                PopoverToggleRow(
                    title: "Unmute after 5s of crying",
                    isOn: Binding(
                        get: { model.preferences.cryBehavior == .autoUnmute },
                        set: { model.setCryBehavior($0 ? .autoUnmute : .stayMuted) }
                    )
                )
                PopoverToggleRow(
                    title: "Open at login",
                    isOn: Binding(
                        get: { openAtLogin },
                        set: { on in
                            LoginItemController.setEnabled(on)
                            openAtLogin = on
                            loginNeedsApproval = on && LoginItemController.needsApproval
                        }
                    )
                )
                if loginNeedsApproval {
                    HStack {
                        Text("macOS needs your OK")
                            .font(MiaraFonts.sans(11.5))
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        Spacer()
                        Button("Open Login Items") { LoginItemController.openSystemSettings() }
                            .buttonStyle(.plain)
                            .font(MiaraFonts.sans(11.5, weight: .medium))
                            .foregroundStyle(MiaraPalette.paleOlive)
                    }
                    .padding(.horizontal, 8)
                }
                PopoverToggleRow(
                    title: "Only on home Wi-Fi",
                    isOn: Binding(
                        get: { model.preferences.onlyOnHomeWiFi },
                        set: { model.setOnlyOnHomeWiFi($0) }
                    )
                )
                PopoverToggleRow(
                    title: "Cut background hum",
                    isOn: Binding(
                        get: { model.preferences.cleanUpNoise },
                        set: { on in
                            var p = model.preferences
                            p.cleanUpNoise = on
                            model.updatePreferences(p)
                        }
                    )
                )
                if let update = model.bridgeUpdate, update.state != "unsupported" {
                    PopoverToggleRow(
                        title: "Keep bridge updated",
                        isOn: Binding(get: { update.auto }, set: { model.setKeepBridgeUpdated($0) })
                    )
                    if let bridgeUpdateNote = updateNote(update) {
                        Text(bridgeUpdateNote)
                            .font(MiaraFonts.sans(11.5))
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 8)
                    }
                }
                if model.preferences.onlyOnHomeWiFi && model.state.awayFromHome && model.canSaveCurrentNetwork {
                    HStack {
                        Spacer()
                        Button("This Wi-Fi is home") {
                            model.useCurrentNetworkAsHome()
                        }
                        .buttonStyle(.plain)
                        .font(MiaraFonts.sans(11.5, weight: .medium))
                        .foregroundStyle(MiaraPalette.paleOlive)
                    }
                    .padding(.horizontal, 8)
                }
            }
            .padding(.vertical, 2)

            Rectangle()
                .fill(MiaraPalette.charcoalHairline)
                .frame(height: 0.5)

            VStack(spacing: 4) {
                popoverButton(
                    title: model.useFahrenheit ? "Use Celsius (°C)" : "Use Fahrenheit (°F)",
                    shortcut: nil
                ) {
                    model.setUseFahrenheit(!model.useFahrenheit)
                }

                if miaraConnect.canConnect {
                    popoverButton(title: "Connect Miara…", shortcut: nil) {
                        closePopover()
                        onConnectMiara()
                    }
                }

                popoverButton(
                    title: "Set up bridge…",
                    shortcut: nil
                ) {
                    closePopover()
                    onOpenSetup()
                }

                if updater.isConfigured {
                    popoverButton(
                        title: "Check for updates…",
                        shortcut: nil
                    ) {
                        closePopover()
                        updater.checkForUpdates()
                    }
                }

                popoverButton(
                    title: editingBridge ? "Hide bridge settings" : "Bridge settings",
                    shortcut: nil
                ) {
                    if !editingBridge {
                        draftURL = model.endpoint.baseURLString
                        draftToken = model.endpoint.token ?? ""
                    }
                    editingBridge.toggle()
                }
            }

            if editingBridge {
                VStack(alignment: .leading, spacing: 6) {
                    TextField("http://100.x.x.x:18492", text: $draftURL)
                        .textFieldStyle(.roundedBorder)
                        .font(MiaraFonts.sans(11.5))
                    SecureField("Bridge token (optional)", text: $draftToken)
                        .textFieldStyle(.roundedBorder)
                        .font(MiaraFonts.sans(11.5))
                    HStack {
                        Spacer()
                        Button("Save") {
                            model.updateEndpoint(baseURLString: draftURL, token: draftToken)
                            editingBridge = false
                        }
                        .buttonStyle(MiaraPrimaryButtonStyle())
                    }
                }
                .padding(.top, 2)
            }

            Rectangle()
                .fill(MiaraPalette.charcoalHairline)
                .frame(height: 0.5)

            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(model.state.bridgeConnected ? MiaraPalette.careDark : MiaraPalette.dangerDark)
                            .frame(width: 6, height: 6)
                        Text(model.state.bridgeConnected ? "Bridge connected" : "Bridge unreachable")
                            .font(MiaraFonts.sans(11.5))
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    }
                    Spacer()
                    Button("Quit") {
                        NSApp.terminate(nil)
                    }
                    .buttonStyle(.plain)
                    .font(MiaraFonts.sans(11.5, weight: .medium))
                    .foregroundStyle(MiaraPalette.charcoalInkMuted)
                }

                if !model.state.bridgeConnected, let reason = model.state.lastBridgeError, !reason.isEmpty {
                    Text(reason)
                        .font(MiaraFonts.sans(10.5))
                        .foregroundStyle(MiaraPalette.dangerDark)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .padding(14)
        .frame(width: 248)
        .background(MiaraPalette.charcoalGreen)
    }

    private func updateNote(_ update: BridgeUpdateInfo) -> String? {
        switch update.state {
        case "waiting": return isNapActive ? "Updates when \(babyName) is awake" : "Updates in a quiet moment"
        case "installing": return "Installing an update"
        case "failed": return "The last update didn’t work. It tries again tomorrow."
        default: return nil
        }
    }

    private var headerDetail: String {
        if let until = model.state.snoozedUntil {
            return "Alerts paused \(SnoozeFormat.until(until))"
        }
        if model.state.awayFromHome {
            return "Away from home. Naps won’t open the monitor."
        }
        return isNapActive
            ? MonitorFormatters.asleepSince(model.state.baby?.sleepStartedAt)
            : "Opens automatically on the next nap"
    }

    private func popoverButton(title: String, shortcut: String?, emphasized: Bool = false, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack {
                Text(title)
                    .font(MiaraFonts.sans(12.5, weight: emphasized ? .semibold : .regular))
                    .foregroundStyle(emphasized ? MiaraPalette.paleOlive : MiaraPalette.charcoalInk)
                Spacer()
                if let shortcut {
                    Text(shortcut)
                        .font(MiaraFonts.sans(11))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            .contentShape(Rectangle())
        }
        .buttonStyle(PopoverRowButtonStyle())
    }
}

private struct PopoverRowButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(configuration.isPressed ? MiaraPalette.charcoalMuted : Color.clear)
            )
    }
}

enum SnoozeFormat {
    /// "until 3:40 PM", or "until midnight" for Rest of day.
    static func until(_ date: Date, calendar: Calendar = .current) -> String {
        if calendar.startOfDay(for: date) == date {
            return "until midnight"
        }
        let f = DateFormatter()
        f.timeStyle = .short
        f.dateStyle = .none
        return "until \(f.string(from: date))"
    }
}

private struct PopoverToggleRow: View {
    let title: String
    @Binding var isOn: Bool

    var body: some View {
        HStack {
            Text(title)
                .font(MiaraFonts.sans(12.5))
                .foregroundStyle(MiaraPalette.charcoalInk)
            Spacer(minLength: 8)
            Toggle(title, isOn: $isOn)
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.mini)
                .tint(MiaraPalette.paleOlive)
        }
        .padding(.horizontal, 8)
    }
}

private struct SnoozeChipStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(MiaraFonts.sans(11.5, weight: .medium))
            .foregroundStyle(MiaraPalette.charcoalInk)
            .lineLimit(1)
            .frame(maxWidth: .infinity)
            .frame(height: 26)
            .background(
                RoundedRectangle(cornerRadius: 7, style: .continuous)
                    .fill(configuration.isPressed ? MiaraPalette.charcoalHairline : MiaraPalette.charcoalMuted)
            )
    }
}
