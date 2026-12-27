import AppKit
import NanitMacCore
import SwiftUI

/// Presents the native macOS onboarding sheet/window for first-run setup,
/// manual reconfiguration, and `nanitmac://connect?...` pairing links.
@MainActor
public final class OnboardingWindowController: NSObject, NSWindowDelegate {
    private var window: NSWindow?
    private let discovery = BridgeDiscovery()
    private let onComplete: (BridgeEndpointConfig, Bool) -> Void

    public init(onComplete: @escaping (BridgeEndpointConfig, Bool) -> Void) {
        self.onComplete = onComplete
        super.init()
    }

    public func show(pairingLink: ParsedPairingLink? = nil) {
        close()

        let view = OnboardingView(
            discovery: discovery,
            initialPairingLink: pairingLink,
            onComplete: { [weak self] endpoint, startAtLogin in
                LoginItemController.setEnabled(startAtLogin)
                self?.onComplete(endpoint, startAtLogin)
                self?.close()
            },
            onCancel: { [weak self] in
                self?.close()
            }
        )

        let hosting = NSHostingController(rootView: view)
        let win = NSWindow(contentViewController: hosting)
        win.title = "Miara nap monitor"
        win.styleMask = [.titled, .closable]
        win.titlebarAppearsTransparent = false
        win.isMovableByWindowBackground = true
        win.isReleasedWhenClosed = false
        win.center()
        win.delegate = self

        self.window = win
        NSApp.activate(ignoringOtherApps: true)
        win.makeKeyAndOrderFront(nil)
    }

    public func close() {
        discovery.stopScan()
        window?.close()
        window = nil
    }

    public func windowWillClose(_ notification: Notification) {
        discovery.stopScan()
        window = nil
    }
}
