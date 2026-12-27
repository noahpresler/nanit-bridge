import AppKit
import NanitMacCore
import SwiftUI

/// Setup lives in the notch: a larger island that can take keyboard focus for the
/// address field, then hands back to the monitor island when the parent finishes.
private final class SetupIslandPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    /// Paste and friends in the address field, even when the menu bar belongs to another app.
    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        let mods = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        if mods == .command, let key = event.charactersIgnoringModifiers?.lowercased() {
            let action: Selector?
            switch key {
            case "v": action = #selector(NSText.paste(_:))
            case "c": action = #selector(NSText.copy(_:))
            case "x": action = #selector(NSText.cut(_:))
            case "a": action = #selector(NSText.selectAll(_:))
            case "z": action = Selector(("undo:"))
            default: action = nil
            }
            if let action, NSApp.sendAction(action, to: nil, from: self) { return true }
        }
        return super.performKeyEquivalent(with: event)
    }
}

@MainActor
final class SetupIslandController {
    private let monitor: MonitorAppModel
    private let discovery = BridgeDiscovery()
    private let updater: BridgeUpdater
    private var panel: SetupIslandPanel?
    private var model: SetupIslandModel?
    private var metrics: DisplayNotchMetrics?
    private var shrinkTask: Task<Void, Never>?
    private let onComplete: (SetupResult) -> Void
    /// Called whenever the island goes away, however setup ended.
    var onDismiss: () -> Void = {}

    init(monitor: MonitorAppModel, updater: BridgeUpdater, onComplete: @escaping (SetupResult) -> Void) {
        self.monitor = monitor
        self.updater = updater
        self.onComplete = onComplete
    }

    var isShowing: Bool { panel != nil }

    /// - Parameters:
    ///   - firstRun: also plays the three-step tour after the preferences step.
    ///   - pairingLink: a `nanitmac://` link to check instead of scanning.
    func show(firstRun: Bool, pairingLink: ParsedPairingLink? = nil, moveFirst: Bool = false, connectMiara: Bool = false, updateFor: DiscoveredBridge? = nil) {
        close(animated: false)

        let screen = DisplayNotchMetrics.activeScreen() ?? NSScreen.screens.first!
        let metrics = DisplayNotchMetrics.forScreen(screen)
        self.metrics = metrics

        let model = SetupIslandModel(discovery: discovery, updater: updater, preferences: monitor.preferences, showsTour: firstRun)
        model.onFinish = { [weak self] result in
            guard let self else { return }
            LoginItemController.setEnabled(result.startAtLogin)
            self.onComplete(result)
            if result.startAtLogin && LoginItemController.needsApproval {
                // macOS wants an OK in System Settings before it opens the app at login.
                self.model?.step = .loginItemApproval
            } else {
                self.close(animated: true)
            }
        }
        model.onClose = { [weak self] in
            self?.close(animated: true)
        }
        self.model = model

        let view = SetupIslandView(
            model: model,
            notchHeight: metrics.notchHeight,
            hasHardwareNotch: metrics.hasHardwareNotch,
            onSizeChange: { [weak self] size in
                self?.resize(to: size)
            }
        )
        let hosting = NSHostingView(rootView: view)
        hosting.sizingOptions = []

        let initial = frame(for: NSSize(width: SetupIslandView.width, height: metrics.notchHeight + 120))
        let p = SetupIslandPanel(
            contentRect: initial,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = false
        p.hidesOnDeactivate = false
        p.isMovableByWindowBackground = false
        p.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.statusWindow)) + 1)
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        p.contentView = hosting
        self.panel = p

        monitor.setupActive = true
        p.alphaValue = 0
        p.setFrame(initial, display: true)
        NSApp.activate(ignoringOtherApps: true)
        p.makeKeyAndOrderFront(nil)
        let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = reduceMotion ? 0.18 : 0.28
            ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
            p.animator().alphaValue = 1
        }

        if let updateFor {
            model.updateOnly = true
            model.askToUpdate(updateFor)
        } else if connectMiara {
            model.flow.reconnectOnly = true
            model.flow.babyName = monitor.state.baby?.name ?? "your baby"
            model.step = .macMiaraOffer(error: nil)
        } else if moveFirst {
            model.step = .moveToApplications(error: nil)
        } else if let pairingLink {
            model.openPairingLink(pairingLink)
        } else {
            model.startScan()
        }
    }

    func close(animated: Bool) {
        shrinkTask?.cancel()
        discovery.stopScan()
        updater.stopWatching()
        guard let p = panel else { return }
        panel = nil
        model?.flow.cancel()
        model = nil
        onDismiss()
        let finish: () -> Void = { [weak self] in
            p.orderOut(nil)
            self?.monitor.setupActive = false
        }
        if animated {
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.2
                ctx.timingFunction = CAMediaTimingFunction(name: .easeIn)
                p.animator().alphaValue = 0
            }, completionHandler: {
                Task { @MainActor in finish() }
            })
        } else {
            finish()
        }
    }

    /// The panel follows the island's height. It grows at once so nothing is clipped while
    /// SwiftUI animates, and shrinks after the animation settles.
    private func resize(to size: NSSize) {
        guard let p = panel else { return }
        let target = frame(for: NSSize(width: SetupIslandView.width, height: ceil(size.height) + 28))
        shrinkTask?.cancel()
        if target.height >= p.frame.height {
            p.setFrame(target, display: true)
        } else {
            shrinkTask = Task { [weak p] in
                try? await Task.sleep(for: .milliseconds(420))
                guard !Task.isCancelled else { return }
                p?.setFrame(target, display: true)
            }
        }
    }

    /// Room for the shadow: 14pt each side, 28pt below.
    private func frame(for content: NSSize) -> NSRect {
        guard let metrics else { return .zero }
        let width = content.width + 28
        let x = round(metrics.screenFrame.midX - width / 2)
        let top = metrics.hasHardwareNotch ? metrics.screenFrame.maxY : metrics.visibleFrame.maxY - 8
        return NSRect(x: x, y: top - content.height, width: width, height: content.height)
    }
}
