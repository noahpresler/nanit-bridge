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
    private let statusItem: NSStatusItem
    private let popover: NSPopover
    private var cancellables: Set<AnyCancellable> = []
    private var hotKeyRef: EventHotKeyRef?
    private var eventHandlerRef: EventHandlerRef?

    public init(
        model: MonitorAppModel,
        updater: UpdaterController,
        onOpenSetup: @escaping () -> Void
    ) {
        self.model = model
        self.updater = updater
        self.onOpenSetup = onOpenSetup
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
                onOpenSetup: onOpenSetup
            ) { [weak self] in
                self?.popover.performClose(nil)
            }
        )

        if let button = statusItem.button {
            button.action = #selector(togglePopover(_:))
            button.target = self
            updateStatusIcon(napActive: false)
        }

        model.$state
            .map { $0.baby?.napActive ?? false }
            .removeDuplicates()
            .receive(on: RunLoop.main)
            .sink { [weak self] active in
                self?.updateStatusIcon(napActive: active)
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

    private func updateStatusIcon(napActive: Bool) {
        guard let button = statusItem.button else { return }
        let symbolName = napActive ? "moon.fill" : "moon"
        let img = NSImage(systemSymbolName: symbolName, accessibilityDescription: "Miara nap monitor")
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

private struct MenuBarPopoverView: View {
    @ObservedObject var model: MonitorAppModel
    @ObservedObject var updater: UpdaterController
    let onOpenSetup: () -> Void
    let closePopover: () -> Void

    @State private var editingBridge = false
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

                Text(
                    isNapActive
                        ? MonitorFormatters.asleepSince(model.state.baby?.sleepStartedAt)
                        : "Opens automatically on the next nap"
                )
                .font(MiaraFonts.sans(11.5))
                .foregroundStyle(MiaraPalette.charcoalInkMuted)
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

                popoverButton(
                    title: model.useFahrenheit ? "Use Celsius (°C)" : "Use Fahrenheit (°F)",
                    shortcut: nil
                ) {
                    model.useFahrenheit.toggle()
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

    private func popoverButton(title: String, shortcut: String?, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack {
                Text(title)
                    .font(MiaraFonts.sans(12.5))
                    .foregroundStyle(MiaraPalette.charcoalInk)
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
