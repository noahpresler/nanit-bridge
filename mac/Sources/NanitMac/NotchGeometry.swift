import AppKit
import NanitMacCore

/// Measures physical MacBook notch geometry and computes exact panel frames for both
/// notched MacBook screens and external monitors, plus moveable pinned PiP positioning.
public struct DisplayNotchMetrics: Equatable {
    public let screenFrame: NSRect
    public let visibleFrame: NSRect
    public let hasHardwareNotch: Bool
    public let notchWidth: CGFloat
    public let notchHeight: CGFloat

    public static func forScreen(_ screen: NSScreen) -> DisplayNotchMetrics {
        let frame = screen.frame
        let visible = screen.visibleFrame
        let topInset = screen.safeAreaInsets.top

        let hasNotch = topInset > 0
        var measuredNotchWidth: CGFloat = 184
        if hasNotch,
           let left = screen.auxiliaryTopLeftArea,
           let right = screen.auxiliaryTopRightArea {
            let gap = right.minX - left.maxX
            if gap > 80 && gap < 340 {
                measuredNotchWidth = gap
            }
        }
        let notchHeight = hasNotch ? max(32, topInset) : 30
        return DisplayNotchMetrics(
            screenFrame: frame,
            visibleFrame: visible,
            hasHardwareNotch: hasNotch,
            notchWidth: measuredNotchWidth,
            notchHeight: notchHeight
        )
    }

    /// Returns the active display (preferring the screen under the mouse cursor, then NSScreen.main).
    public static func activeScreen() -> NSScreen? {
        let mouse = NSEvent.mouseLocation
        if let underMouse = NSScreen.screens.first(where: { NSMouseInRect(mouse, $0.frame, false) }) {
            return underMouse
        }
        return NSScreen.main ?? NSScreen.screens.first
    }

    /// Computes the panel size for a given presentation mode on this display.
    public func panelSize(for mode: MonitorPresentation) -> NSSize {
        switch mode {
        case .hidden:
            return NSSize(width: 1, height: 1)
        case .calm:
            if hasHardwareNotch {
                // Physical notch width + ~68pt wing on each side (dot+micro-thumb left, timer+bars right)
                let width = max(316, ceil(notchWidth + 140))
                return NSSize(width: width, height: notchHeight)
            } else {
                return NSSize(width: 178, height: 32)
            }
        case .alert(let kind):
            let topPad: CGFloat = hasHardwareNotch ? notchHeight : 8
            let bodyHeight: CGFloat = (kind == .crying) ? 196 : 182
            return NSSize(width: 336, height: topPad + bodyHeight)
        case .expanded:
            let topPad: CGFloat = hasHardwareNotch ? notchHeight : 8
            return NSSize(width: 364, height: topPad + 280)
        case .pinned:
            return NSSize(width: 364, height: 288)
        case .bridgeOffline, .cameraSleepMode:
            let topPad: CGFloat = hasHardwareNotch ? notchHeight : 8
            return NSSize(width: 306, height: topPad + 66)
        }
    }

    /// Computes the screen frame for anchored modes (or clamped pinned frame for moveable PiP mode).
    public func panelFrame(for mode: MonitorPresentation, pinnedOrigin: NSPoint?) -> NSRect {
        let size = panelSize(for: mode)

        if mode == .pinned {
            let origin: NSPoint
            if let saved = pinnedOrigin {
                origin = clampedOrigin(saved, size: size, within: visibleFrame)
            } else {
                // Default pinned spot: neatly tucked top-right with 20pt breathing room.
                origin = NSPoint(
                    x: visibleFrame.maxX - size.width - 20,
                    y: visibleFrame.maxY - size.height - 20
                )
            }
            return NSRect(origin: origin, size: size)
        }

        let x = round(screenFrame.midX - size.width / 2.0)
        let y: CGFloat
        if hasHardwareNotch {
            // Flush against the top hardware bezel edge
            y = screenFrame.maxY - size.height
        } else {
            // Floating 8pt below the menu bar on external displays
            y = visibleFrame.maxY - size.height - 8
        }
        return NSRect(x: x, y: y, width: size.width, height: size.height)
    }

    private func clampedOrigin(_ origin: NSPoint, size: NSSize, within bounds: NSRect) -> NSPoint {
        let minX = bounds.minX + 8
        let maxX = max(minX, bounds.maxX - size.width - 8)
        let minY = bounds.minY + 8
        let maxY = max(minY, bounds.maxY - size.height - 8)
        return NSPoint(
            x: min(max(origin.x, minX), maxX),
            y: min(max(origin.y, minY), maxY)
        )
    }
}
