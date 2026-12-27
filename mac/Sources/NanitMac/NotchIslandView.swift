import NanitMacCore
import SwiftUI

struct NotchIslandView: View {
    @ObservedObject var model: MonitorAppModel
    let metrics: DisplayNotchMetrics

    private var mode: MonitorPresentation { model.state.presentationMode }
    private var baby: BabyMonitorStatus? { model.state.baby }
    private var isNotchFused: Bool { metrics.hasHardwareNotch && mode != .pinned }

    private var sleepDurationText: String {
        MonitorFormatters.napDuration(since: baby?.sleepStartedAt, now: model.now)
    }

    private var asleepSinceText: String {
        MonitorFormatters.asleepSince(baby?.sleepStartedAt)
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
            expandedView(pinned: false)
        case .pinned:
            expandedView(pinned: true)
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
                Text(sleepDurationText)
                    .font(MiaraFonts.serif(13))
                    .monospacedDigit()
                    .foregroundStyle(MiaraPalette.charcoalInk)
                    .lineLimit(1)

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

                livePill(dotColor: accent, text: kind == .crying ? "Live" : "Motion")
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

            // Header: Newsreader name (truncates cleanly) + non-wrapping elapsed nap figure
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                VStack(alignment: .leading, spacing: 1) {
                    Text(baby?.name ?? "Nursery")
                        .font(MiaraFonts.serif(18))
                        .foregroundStyle(MiaraPalette.charcoalInk)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Text(asleepSinceText)
                        .font(MiaraFonts.sans(11.5))
                        .foregroundStyle(MiaraPalette.charcoalInkMuted)
                        .lineLimit(1)
                }
                .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)

                Text(sleepDurationText)
                    .font(MiaraFonts.serif(18))
                    .monospacedDigit()
                    .foregroundStyle(MiaraPalette.paleOlive)
                    .fixedSize()
            }

            // 16:9 Live Video Frame
            ZStack(alignment: .topLeading) {
                videoBox(cornerRadius: 12)
                    .frame(height: 158)
                    .overlay(
                        RoundedRectangle(cornerRadius: 12, style: .continuous)
                            .strokeBorder(MiaraPalette.charcoalHairline, lineWidth: 0.5)
                    )

                livePill(
                    dotColor: model.state.activeAlert == .crying
                        ? MiaraPalette.clayDark
                        : (model.state.activeAlert == .motion ? MiaraPalette.daylightDark : MiaraPalette.healthDark),
                    text: model.streamPhase == .live ? "Live" : "Connecting…"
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

    private func videoBox(cornerRadius: CGFloat) -> some View {
        ZStack {
            LiveVideoSurface(webView: model.player.webView)

            if model.streamPhase != .live {
                ZStack {
                    MiaraPalette.charcoalSurface
                    if cornerRadius >= 8 {
                        Text("Connecting to nursery camera…")
                            .font(MiaraFonts.sans(11.5))
                            .foregroundStyle(MiaraPalette.charcoalInkMuted)
                    }
                }
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: cornerRadius, style: .continuous))
    }

    private func livePill(dotColor: Color, text: String) -> some View {
        HStack(spacing: 5) {
            Circle()
                .fill(dotColor)
                .frame(width: 5.5, height: 5.5)
            Text(text)
                .font(MiaraFonts.sans(10, weight: .medium))
                .foregroundStyle(MiaraPalette.charcoalInk)
        }
        .padding(.horizontal, 7)
        .padding(.vertical, 3)
        .background(MiaraPalette.standGround.opacity(0.78), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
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
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(MiaraFonts.sans(12, weight: .medium))
            .foregroundStyle(MiaraPalette.charcoalInk)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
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
