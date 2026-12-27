import AppKit
import Combine
import NanitMacCore
import SwiftUI

private final class FloatingMonitorPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

/// Manages the borderless floating NSPanel that hugs the MacBook notch, floats as a pill
/// on external displays, and detaches into a freely moveable PiP window when pinned.
@MainActor
public final class NotchPanelController: NSObject, NSWindowDelegate {
    private let model: MonitorAppModel
    private let panel: FloatingMonitorPanel
    private let hostingController: NSHostingController<NotchPanelRootView>

    private var activeScreen: NSScreen
    private var metrics: DisplayNotchMetrics
    private var lastMode: MonitorPresentation = .hidden
    private var pinnedOrigin: NSPoint?
    private var isProgrammaticallyMoving = false

    private var cancellables: Set<AnyCancellable> = []
    private var screenFollowTimer: Timer?
    private var screenObserver: NSObjectProtocol?

    public init(model: MonitorAppModel) {
        self.model = model
        let screen = DisplayNotchMetrics.activeScreen() ?? NSScreen.screens.first!
        self.activeScreen = screen
        let initialMetrics = DisplayNotchMetrics.forScreen(screen)
        self.metrics = initialMetrics

        let rootView = NotchPanelRootView(model: model, metrics: initialMetrics)
        self.hostingController = NSHostingController(rootView: rootView)

        let p = FloatingMonitorPanel(
            contentRect: NSRect(x: 0, y: 0, width: 316, height: 32),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = false
        p.hidesOnDeactivate = false
        p.ignoresMouseEvents = false
        p.isMovableByWindowBackground = false
        p.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.statusWindow)) + 1)
        p.collectionBehavior = [
            .canJoinAllSpaces,
            .fullScreenAuxiliary,
            .stationary,
            .ignoresCycle,
        ]
        p.contentViewController = hostingController
        self.panel = p

        super.init()
        p.delegate = self

        // While the setup island is showing, the monitor island stays hidden.
        model.$state
            .map(\.presentationMode)
            .combineLatest(model.$setupActive)
            .map { mode, setupActive in setupActive ? MonitorPresentation.hidden : mode }
            .removeDuplicates()
            .receive(on: RunLoop.main)
            .sink { [weak self] mode in
                self?.applyPresentationMode(mode, animated: true)
            }
            .store(in: &cancellables)

        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                self?.refreshActiveDisplay(force: true)
            }
        }

        // Follow active display smoothly when moving between MacBook and external monitor.
        screenFollowTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.refreshActiveDisplay(force: false)
            }
        }

        applyPresentationMode(model.state.presentationMode, animated: false)
    }

    deinit {
        screenFollowTimer?.invalidate()
        if let screenObserver {
            NotificationCenter.default.removeObserver(screenObserver)
        }
    }

    public func windowDidMove(_ notification: Notification) {
        guard !isProgrammaticallyMoving, lastMode == .pinned else { return }
        pinnedOrigin = panel.frame.origin
    }

    private func refreshActiveDisplay(force: Bool) {
        // When pinned & manually placed by the user, don't yank it back to another screen.
        if lastMode == .pinned && !force {
            return
        }
        guard let candidate = DisplayNotchMetrics.activeScreen() else { return }
        let newMetrics = DisplayNotchMetrics.forScreen(candidate)
        if !force && newMetrics == metrics {
            return
        }
        activeScreen = candidate
        metrics = newMetrics
        hostingController.rootView = NotchPanelRootView(model: model, metrics: newMetrics)
        if lastMode != .hidden {
            let target = metrics.panelFrame(for: lastMode, pinnedOrigin: pinnedOrigin)
            setPanelFrame(target, animated: false)
        }
    }

    private func applyPresentationMode(_ mode: MonitorPresentation, animated: Bool) {
        let previousMode = lastMode
        lastMode = mode

        if mode == .hidden {
            panel.orderOut(nil)
            return
        }

        if previousMode == .hidden {
            refreshActiveDisplay(force: true)
        }

        // Update interactivity & window level: moveable floating PiP when pinned, notch-locked otherwise.
        let isPinned = (mode == .pinned)
        panel.isMovableByWindowBackground = isPinned
        panel.level = isPinned
            ? .floating
            : NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.statusWindow)) + 1)

        hostingController.rootView = NotchPanelRootView(model: model, metrics: metrics)

        let targetFrame = metrics.panelFrame(for: mode, pinnedOrigin: pinnedOrigin)
        let shouldAnimate = animated && previousMode != .hidden
        let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion

        if previousMode == .hidden {
            setPanelFrame(targetFrame, animated: false)
            panel.alphaValue = 0
            panel.orderFrontRegardless()
            NSAnimationContext.runAnimationGroup { ctx in
                ctx.duration = reduceMotion ? 0.18 : 0.24
                ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
                panel.animator().alphaValue = 1
            }
            return
        }

        if !panel.isVisible {
            panel.alphaValue = 1
            panel.orderFrontRegardless()
        }

        if reduceMotion || !shouldAnimate {
            if reduceMotion && shouldAnimate {
                NSAnimationContext.runAnimationGroup { ctx in
                    ctx.duration = 0.18
                    ctx.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
                    setPanelFrame(targetFrame, animated: false)
                }
            } else {
                setPanelFrame(targetFrame, animated: false)
            }
        } else {
            setPanelFrame(targetFrame, animated: true)
        }
    }

    private func setPanelFrame(_ frame: NSRect, animated: Bool) {
        isProgrammaticallyMoving = true
        defer { isProgrammaticallyMoving = false }

        if animated {
            NSAnimationContext.runAnimationGroup { ctx in
                ctx.duration = 0.30
                ctx.timingFunction = CAMediaTimingFunction(controlPoints: 0.22, 1.0, 0.36, 1.0)
                panel.animator().setFrame(frame, display: true)
            }
        } else {
            panel.setFrame(frame, display: true)
        }
    }
}

private struct NotchPanelRootView: View {
    @ObservedObject var model: MonitorAppModel
    let metrics: DisplayNotchMetrics

    var body: some View {
        NotchIslandView(model: model, metrics: metrics)
    }
}
