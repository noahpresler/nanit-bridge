import NanitMacCore
import SwiftUI

struct NotchIslandView: View {
    @ObservedObject var model: MonitorAppModel
    let metrics: DisplayNotchMetrics

    private var mode: MonitorPresentation { model.state.presentationMode }
    private var baby: BabyMonitorStatus? { model.state.baby }
    private var isNotchFused: Bool { metrics.hasHardwareNotch && mode != .pinned }

    private var sleepDurationText: String? {
        MonitorFormatters.napDuration(since: baby?.sleepStartedAt, now: model.now)
    }


    var body: some View {
        ZStack(alignment: .top) {
            backgroundShape
            contentForMode
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .onHover { hovering in
            if mode != .pinned {
                model.setHovering(hovering)
            }
        }
        .accessibilityElement(children: .contain)
    }

    // MARK: - Surface & Bezel Geometry

    @ViewBuilder
    private var backgroundShape: some View {
        switch mode {
        case .calm:
            if isNotchFused {
                ZStack(alignment: .bottom) {
                    UnevenRoundedRectangle(
                        topLeadingRadius: 0,
                        bottomLeadingRadius: 12,
                        bottomTrailingRadius: 12,
                        topTrailingRadius: 0,
                        style: .continuous
                    )
                    .fill(MiaraPalette.bezelBlack)

                    if !model.state.isMuted {
                        Capsule()
                            .fill(MiaraPalette.paleOlive)
                            .frame(height: 2)
                            .padding(.horizontal, 18)
                    }
                }
            } else {
                ZStack(alignment: .bottom) {
                    Capsule(style: .continuous)
                        .fill(MiaraPalette.standGround)
                        .overlay(
                            Capsule(style: .continuous)
                                .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.75)
                        )
                    if !model.state.isMuted {
                        Capsule()
                            .fill(MiaraPalette.paleOlive)
                            .frame(height: 2)
                            .padding(.horizontal, 20)
                    }
                }
                .shadow(color: .black.opacity(0.24), radius: 8, y: 3)
            }

        case .pinned:
            RoundedRectangle(cornerRadius: 20, style: .continuous)
                .fill(MiaraPalette.standGround)
                .overlay(
                    RoundedRectangle(cornerRadius: 20, style: .continuous)
                        .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.75)
                )
                .shadow(color: .black.opacity(0.36), radius: 18, y: 8)

        default:
            if isNotchFused {
                UnevenRoundedRectangle(
                    topLeadingRadius: 0,
                    bottomLeadingRadius: 20,
                    bottomTrailingRadius: 20,
                    topTrailingRadius: 0,
                    style: .continuous
                )
                .fill(
                    LinearGradient(
                        stops: [
                            .init(color: MiaraPalette.bezelBlack, location: 0),
                            .init(color: MiaraPalette.bezelBlack, location: bezelStopFraction),
                            .init(color: MiaraPalette.standGround, location: bezelStopFraction),
                            .init(color: MiaraPalette.standGround, location: 1),
                        ],
                        startPoint: .top,
                        endPoint: .bottom
                    )
                )
                .overlay(
                    UnevenRoundedRectangle(
                        topLeadingRadius: 0,
                        bottomLeadingRadius: 20,
                        bottomTrailingRadius: 20,
                        topTrailingRadius: 0,
                        style: .continuous
                    )
                    .strokeBorder(borderColorForMode, lineWidth: 0.75)
                )
                .shadow(color: .black.opacity(0.32), radius: 14, y: 6)
            } else {
                RoundedRectangle(cornerRadius: 18, style: .continuous)
                    .fill(MiaraPalette.standGround)
                    .overlay(
                        RoundedRectangle(cornerRadius: 18, style: .continuous)
                            .strokeBorder(borderColorForMode, lineWidth: 0.75)
                    )
                    .shadow(color: .black.opacity(0.32), radius: 14, y: 6)
            }
        }
    }

    private var bezelStopFraction: CGFloat {
        let totalHeight = metrics.panelSize(for: mode).height
        guard totalHeight > 0 else { return 0.15 }
        return min(0.5, metrics.notchHeight / totalHeight)
    }

    private var borderColorForMode: Color {
        switch mode {
        case .alert(.crying):
            return MiaraPalette.clayDark.opacity(0.55)
        case .alert(.motion):
            return MiaraPalette.daylightDark.opacity(0.55)
        case .bridgeOffline:
            return MiaraPalette.dangerDark.opacity(0.5)
        default:
            return MiaraPalette.charcoalHairline.opacity(0.75)
        }
    }

    // MARK: - Mode Views

    @ViewBuilder
    private var contentForMode: some View {
        switch mode {
        case .hidden:
            EmptyView()
        case .calm:
            calmView
        case .alert(let kind):
            alertView(kind: kind)
        case .expanded:
            if model.showingSettings {
                NotchSettingsView(model: model, topPad: isNotchFused ? metrics.notchHeight + 6 : 12)
            } else {
                expandedView(pinned: false)
            }
        case .pinned:
            if model.showingSettings {
                NotchSettingsView(model: model, topPad: 10)
            } else {
                expandedView(pinned: true)
            }
        case .bridgeOffline(let retryIn):
            bridgeOfflineView(retryIn: retryIn)
        case .cameraSleepMode:
            cameraSleepModeView
        }
    }

    // 1. CALM (Resting wings flanking hardware notch, or external pill)
    private var calmView: some View {
        HStack(spacing: 0) {
            HStack(spacing: 6) {
                Circle()
                    .fill(MiaraPalette.healthDark)
                    .frame(width: 6, height: 6)

                if !model.state.isMuted {
                    Image(systemName: "speaker.wave.2.fill")
                        .font(.system(size: 10, weight: .medium))
                        .foregroundStyle(MiaraPalette.paleOlive)
                }

                videoBox(cornerRadius: 4)
                    .frame(width: 26, height: 17)
                    .overlay(
                        RoundedRectangle(cornerRadius: 4, style: .continuous)
                            .strokeBorder(MiaraPalette.paleOlive.opacity(0.28), lineWidth: 0.5)
                    )
            }

            if isNotchFused {
                Spacer(minLength: metrics.notchWidth + 8)
            } else {
                Spacer(minLength: 10)
            }

            HStack(spacing: 6) {
                if let sleepDurationText {
                    Text(sleepDurationText)
                        .font(MiaraFonts.serif(13))
                        .monospacedDigit()
                        .foregroundStyle(MiaraPalette.charcoalInk)
                        .lineLimit(1)
                }

                AudioWaveformView(
                    bands: Array(model.state.audio.bands.prefix(3)),
                    tint: model.state.isMuted
                        ? MiaraPalette.charcoalInkMuted.opacity(0.68)
                        : MiaraPalette.paleOlive,
                    maxHeight: 11
                )
            }
        }
        .padding(.horizontal, isNotchFused ? 11 : 12)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .contentShape(Rectangle())
        .onTapGesture {
            model.setHovering(true)
        }
    }

    // 2. ALERT (Auto-grow on gentle motion or crying)
    private func alertView(kind: AlertKind) -> some View {
        let topPad: CGFloat = isNotchFused ? metrics.notchHeight + 4 : 10
        let accent = (kind == .crying) ? MiaraPalette.clayDark : MiaraPalette.daylightDark
        let label = (kind == .crying) ? "Crying" : "Stirring"
        let countdown = model.state.autoUnmuteSecondsRemaining(now: model.now)

        return VStack(spacing: 9) {
            ZStack(alignment: .topLeading) {
                videoBox(cornerRadius: 10)
                    .frame(height: 128)
                    .overlay(
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .strokeBorder(accent.opacity(0.5), lineWidth: 0.75)
                    )

                livePill(dotColor: accent)
                    .padding(7)
            }

            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        AudioWaveformView(
                            bands: Array(model.state.audio.bands.prefix(4)),
                            tint: accent,
                            maxHeight: 13
                        )
                        Text(label)
                            .font(MiaraFonts.sans(12, weight: .semibold))
                            .foregroundStyle(accent)
                            .lineLimit(1)
                    }

                    if let countdown, kind == .crying {
                        Text("Unmuting in \(countdown)s")
                            .font(MiaraFonts.sans(11))
                            .monospacedDigit()
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    }
                }

                Spacer(minLength: 4)

                if countdown != nil, kind == .crying {
                    Button("Stay muted") {
                        model.stayMuted()
                    }
                    .buttonStyle(MiaraMutedButtonStyle())
                }

                if model.state.isMuted {
                    Button {
                        model.listen()
                    } label: {
                        Label("Listen", systemImage: "speaker.wave.2.fill")
                    }
                    .buttonStyle(MiaraPrimaryButtonStyle())
                } else {
                    Button {
                        model.mute()
                    } label: {
                        Label("Mute", systemImage: "speaker.slash.fill")
                    }
                    .buttonStyle(MiaraMutedButtonStyle())
                }
            }
            .padding(.horizontal, 2)

            if kind == .crying, model.state.autoUnmuteDeadline != nil {
                GeometryReader { geo in
                    let pct = model.state.autoUnmuteProgress(now: model.now)
                    ZStack(alignment: .leading) {
                        Capsule()
                            .fill(MiaraPalette.clayDark.opacity(0.24))
                        Capsule()
                            .fill(MiaraPalette.clayDark)
                            .frame(width: max(4, geo.size.width * pct))
                    }
                }
                .frame(height: 2.5)
            }
        }
        .padding(.top, topPad)
        .padding(.horizontal, 12)
        .padding(.bottom, 12)
    }

    // 3. EXPANDED (Hover/Click) & 4. PINNED (Moveable floating PiP card)
    private func expandedView(pinned: Bool) -> some View {
        let topPad: CGFloat = pinned ? 10 : (isNotchFused ? metrics.notchHeight + 6 : 12)

        return VStack(spacing: 10) {
            if pinned {
                // Subtle tactile drag handle signaling moveable PiP card
                Capsule()
                    .fill(MiaraPalette.charcoalHairline)
                    .frame(width: 34, height: 3.5)
                    .padding(.bottom, -2)
            }

            // Header: during a nap the nap time is the only words; otherwise the name.
            Group {
                if let sleepDurationText {
                    Text(sleepDurationText)
                        .monospacedDigit()
                        .foregroundStyle(MiaraPalette.paleOlive)
                } else {
                    Text(baby?.name ?? "Nursery")
                        .foregroundStyle(MiaraPalette.charcoalInk)
                        .truncationMode(.tail)
                }
            }
            .font(MiaraFonts.serif(18))
            .lineLimit(1)
            .frame(maxWidth: .infinity, alignment: .leading)

            // 16:9 Live Video Frame
            ZStack(alignment: .topLeading) {
                videoBox(cornerRadius: 12, zoomable: true)
                    .frame(height: 158)
                    .overlay(
                        RoundedRectangle(cornerRadius: 12, style: .continuous)
                            .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.5)
                    )

                livePill(
                    dotColor: model.state.activeAlert == .crying
                        ? MiaraPalette.clayDark
                        : (model.state.activeAlert == .motion ? MiaraPalette.daylightDark : MiaraPalette.healthDark)
                )
                .padding(8)
            }

            // Telemetry Strip (Room temp/humidity + Breathing BPM; omits missing values gracefully)
            telemetryStrip

            // Actions Bar: Listen / Mute (+ inline volume slider when listening), Pin / Unpin, Dismiss
            HStack(spacing: 8) {
                if model.state.isMuted {
                    Button {
                        model.listen()
                    } label: {
                        Label("Listen", systemImage: "speaker.wave.2.fill")
                    }
                    .buttonStyle(MiaraPrimaryButtonStyle())
                } else {
                    Button {
                        model.mute()
                    } label: {
                        Label("Mute", systemImage: "speaker.slash.fill")
                    }
                    .buttonStyle(MiaraMutedButtonStyle())

                    Slider(
                        value: Binding(
                            get: { model.state.volume },
                            set: { model.setVolume($0) }
                        ),
                        in: 0.05...1.0
                    )
                    .controlSize(.mini)
                    .tint(MiaraPalette.paleOlive)
                    .frame(width: 66)
                }

                Spacer(minLength: 4)

                Button {
                    model.showingSettings = true
                } label: {
                    Image(systemName: "gearshape")
                        .font(.system(size: 12, weight: .medium))
                        .frame(minWidth: 14, minHeight: 15)
                        .contentShape(Rectangle())
                }
                .buttonStyle(MiaraMutedButtonStyle())
                .accessibilityLabel("Settings")
                .help("Settings")

                Button(pinned ? "Unpin" : "Pin") {
                    model.togglePinned()
                }
                .buttonStyle(MiaraMutedButtonStyle())

                Button("Dismiss") {
                    model.dismissMonitor()
                }
                .buttonStyle(MiaraMutedButtonStyle())
            }
        }
        .padding(.top, topPad)
        .padding(.horizontal, 14)
        .padding(.bottom, 14)
    }

    @ViewBuilder
    private var telemetryStrip: some View {
        let room = MonitorFormatters.roomSummary(
            tempC: baby?.roomTempC,
            humidity: baby?.humidity,
            useFahrenheit: model.useFahrenheit
        )
        let breathing = MonitorFormatters.breathingSummary(
            state: baby?.breathingState,
            bpm: baby?.breathingBPM
        )

        if room != nil || breathing != nil {
            HStack {
                if let room {
                    HStack(spacing: 4) {
                        Text("Room")
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        Text(room)
                            .foregroundStyle(MiaraPalette.charcoalInk)
                            .fontWeight(.medium)
                    }
                }
                Spacer(minLength: 8)
                if let breathing {
                    HStack(spacing: 4) {
                        Text("Breathing")
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        Text(breathing)
                            .foregroundStyle(MiaraPalette.charcoalInk)
                            .fontWeight(.medium)
                    }
                }
            }
            .font(MiaraFonts.sans(12))
            .monospacedDigit()
            .padding(.bottom, 6)
            .overlay(alignment: .bottom) {
                Rectangle()
                    .fill(MiaraPalette.charcoalHairline.opacity(0.65))
                    .frame(height: 0.5)
            }
        }
    }

    // 5. BRIDGE OFFLINE (Honest error state with Retry)
    private func bridgeOfflineView(retryIn: Int) -> some View {
        let topPad: CGFloat = isNotchFused ? metrics.notchHeight + 6 : 12
        let subtitle = model.state.lastBridgeError.map { "\($0) · Retrying in \(retryIn)s" } ?? "Retrying in \(retryIn)s"
        return HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Bridge unreachable")
                    .font(MiaraFonts.sans(12, weight: .semibold))
                    .foregroundStyle(MiaraPalette.dangerDark)
                Text(subtitle)
                    .font(MiaraFonts.sans(11))
                    .monospacedDigit()
                    .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    .lineLimit(2)
            }
            Spacer(minLength: 8)
            Button("Retry") {
                model.retryConnection()
            }
            .buttonStyle(MiaraMutedButtonStyle())
        }
        .padding(.top, topPad)
        .padding(.horizontal, 14)
        .padding(.bottom, 12)
    }

    // 6. CAMERA IN SLEEP MODE (Neutral non-error state)
    private var cameraSleepModeView: some View {
        let topPad: CGFloat = isNotchFused ? metrics.notchHeight + 6 : 12
        return HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Camera in sleep mode")
                    .font(MiaraFonts.sans(12, weight: .medium))
                    .foregroundStyle(MiaraPalette.charcoalInk)
                Text("Nap timer keeps running in Miara")
                    .font(MiaraFonts.sans(11))
                    .foregroundStyle(MiaraPalette.charcoalInkMuted)
            }
            Spacer(minLength: 8)
            Button("Dismiss") {
                model.dismissMonitor()
            }
            .buttonStyle(MiaraMutedButtonStyle())
        }
        .padding(.top, topPad)
        .padding(.horizontal, 14)
        .padding(.bottom, 12)
    }

    // MARK: - Shared Subviews

    private func videoBox(cornerRadius: CGFloat, zoomable: Bool = false) -> some View {
        ZStack {
            if zoomable {
                ZoomableVideo(player: model.player) { LiveVideoSurface(webView: model.player.webView) }
            } else {
                LiveVideoSurface(webView: model.player.webView)
            }

            if model.streamPhase != .live {
                ZStack {
                    MiaraPalette.charcoalSurface
                    if cornerRadius >= 8 {
                        Text(model.streamPhase == .error(WebRTCPlayerController.busyMessage)
                             ? WebRTCPlayerController.busyMessage
                             : "Connecting to nursery camera…")
                            .font(MiaraFonts.sans(11.5))
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    }
                }
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: cornerRadius, style: .continuous))
    }

    /// The status dot on the video: no words; the picture or the message in the middle says the rest.
    private func livePill(dotColor: Color) -> some View {
        Circle()
            .fill(dotColor)
            .frame(width: 5.5, height: 5.5)
            .padding(5)
            .background(MiaraPalette.standGround.opacity(0.78), in: Circle())
    }
}

/// Pinch to zoom the picture, drag to look around while zoomed, double-click to zoom in or back out.
/// At 1x it takes no drags, so a pinned card still moves by its background.
struct ZoomableVideo<Content: View>: View {
    let player: WebRTCPlayerController
    @ViewBuilder let content: Content

    @State private var zoom: CGFloat = 1
    @State private var pinchStartZoom: CGFloat?
    @State private var pan: CGSize = .zero
    @State private var dragStartPan: CGSize?

    private let maxZoom: CGFloat = 4
    private let doubleClickZoom: CGFloat = 2

    var body: some View {
        GeometryReader { geo in
            content
                .overlay {
                    // The video view passes clicks through, so the gestures live on this layer.
                    Color.clear
                        .contentShape(Rectangle())
                        .gesture(
                            MagnifyGesture()
                                .onChanged { value in
                                    let start = pinchStartZoom ?? zoom
                                    pinchStartZoom = start
                                    zoom = min(maxZoom, max(1, start * value.magnification))
                                    pan = clamped(pan, size: geo.size)
                                    apply(geo.size)
                                }
                                .onEnded { _ in
                                    pinchStartZoom = nil
                                    if zoom < 1.05 { reset(geo.size) }
                                }
                        )
                        .simultaneousGesture(
                            DragGesture(minimumDistance: 2)
                                .onChanged { value in
                                    let start = dragStartPan ?? pan
                                    dragStartPan = start
                                    pan = clamped(
                                        CGSize(width: start.width + value.translation.width,
                                               height: start.height + value.translation.height),
                                        size: geo.size
                                    )
                                    apply(geo.size)
                                }
                                .onEnded { _ in dragStartPan = nil },
                            including: zoom > 1 ? .all : .subviews
                        )
                        .onTapGesture(count: 2) { location in
                            if zoom > 1 {
                                reset(geo.size, animated: true)
                            } else {
                                zoom = doubleClickZoom
                                // Zoom toward the clicked point.
                                pan = clamped(
                                    CGSize(width: (geo.size.width / 2 - location.x) * (doubleClickZoom - 1),
                                           height: (geo.size.height / 2 - location.y) * (doubleClickZoom - 1)),
                                    size: geo.size
                                )
                                apply(geo.size, animated: true)
                            }
                        }
                }
        }
        // The one player is shared with the small notch views; they always show the whole picture.
        .onDisappear { player.setZoom(1, panX: 0, panY: 0, animated: false) }
    }

    private func apply(_ size: CGSize, animated: Bool = false) {
        guard size.width > 0, size.height > 0 else { return }
        player.setZoom(zoom, panX: pan.width / size.width, panY: pan.height / size.height, animated: animated)
    }

    private func reset(_ size: CGSize, animated: Bool = false) {
        zoom = 1
        pan = .zero
        apply(size, animated: animated)
    }

    /// Keep the zoomed picture covering the frame: no empty edge ever shows.
    private func clamped(_ offset: CGSize, size: CGSize) -> CGSize {
        let maxX = (zoom - 1) * size.width / 2
        let maxY = (zoom - 1) * size.height / 2
        return CGSize(width: min(maxX, max(-maxX, offset.width)),
                      height: min(maxY, max(-maxY, offset.height)))
    }
}

struct AudioWaveformView: View {
    let bands: [Double]
    let tint: Color
    let maxHeight: CGFloat

    var body: some View {
        HStack(alignment: .center, spacing: 2) {
            ForEach(Array(bands.enumerated()), id: \.offset) { _, value in
                let h = max(3, min(maxHeight, CGFloat(value) * maxHeight))
                Capsule()
                    .fill(tint)
                    .frame(width: 2, height: h)
            }
        }
        .frame(height: maxHeight)
        .animation(.linear(duration: 0.08), value: bands)
    }
}

struct MiaraPrimaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(MiaraFonts.sans(12, weight: .semibold))
            .foregroundStyle(MiaraPalette.onPrimaryDark)
            .padding(.horizontal, 11)
            .padding(.vertical, 6)
            .background(MiaraPalette.paleOlive, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            .opacity(configuration.isPressed ? 0.85 : 1.0)
            .scaleEffect(configuration.isPressed ? 0.98 : 1.0)
            .animation(.easeOut(duration: 0.12), value: configuration.isPressed)
    }
}

struct MiaraMutedButtonStyle: ButtonStyle {
    /// Shorter, for a button beside a title.
    var compact = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(MiaraFonts.sans(12, weight: .medium))
            .foregroundStyle(MiaraPalette.charcoalInk)
            .padding(.horizontal, 10)
            .padding(.vertical, compact ? 4 : 6)
            .background(MiaraPalette.charcoalMuted, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.5)
            )
            .opacity(configuration.isPressed ? 0.82 : 1.0)
            .scaleEffect(configuration.isPressed ? 0.98 : 1.0)
            .animation(.easeOut(duration: 0.12), value: configuration.isPressed)
    }
}
