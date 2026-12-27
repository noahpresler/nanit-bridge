import AppKit
import NanitMacCore
import SwiftUI
import WebKit

public enum StreamPhase: Equatable {
    case idle
    case connecting
    case live
    case reconnecting
    case error(String)
}

/// Owns a single persistent WKWebView playing nanit-bridge's loopback WebRTC stream.
/// Reusing the same WKWebView across Calm / Alert / Expanded / Pinned morphs guarantees
/// zero reconnects and zero black flicker when the notch grows or detaches.
@MainActor
public final class WebRTCPlayerController: NSObject, ObservableObject, WKScriptMessageHandler {
    @Published public private(set) var streamPhase: StreamPhase = .idle

    public var onAudioSample: ((AudioSample) -> Void)?
    public var onMotionScore: ((Double) -> Void)?

    public let webView: WKWebView

    private var isPageReady = false
    private var desiredConnection: (baseURL: String, babyUID: String, token: String?)?
    private var activeConnection: (baseURL: String, babyUID: String, token: String?)?
    private var currentMuted = true
    private var currentVolume = 0.65
    private var noiseCleanup = true
    private var loadedOriginURL: String = "http://127.0.0.1:18492/"

    public override init() {
        let config = WKWebViewConfiguration()
        config.mediaTypesRequiringUserActionForPlayback = []
        config.allowsAirPlayForMediaPlayback = false
        let ucc = WKUserContentController()
        config.userContentController = ucc

        let wv = WKWebView(frame: NSRect(x: 0, y: 0, width: 320, height: 180), configuration: config)
        wv.setValue(false, forKey: "drawsBackground")
        wv.allowsMagnification = false
        self.webView = wv

        super.init()

        ucc.add(self, name: "monitor")
        loadPlayerPage()
    }

    public func teardownHandler() {
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "monitor")
    }

    private func loadPlayerPage(originURL: String = "http://127.0.0.1:18492/") {
        loadedOriginURL = originURL
        isPageReady = false
        if let url = Bundle.module.url(forResource: "player", withExtension: "html"),
           let html = try? String(contentsOf: url, encoding: .utf8) {
            webView.loadHTMLString(html, baseURL: URL(string: originURL))
        }
    }

    public func ensureConnected(baseURL: String, babyUID: String, token: String? = nil) {
        desiredConnection = (baseURL, babyUID, token)
        let origin = baseURL.hasSuffix("/") ? baseURL : "\(baseURL)/"
        if origin != loadedOriginURL {
            activeConnection = nil
            loadPlayerPage(originURL: origin)
            return
        }
        guard isPageReady else { return }
        if activeConnection?.baseURL == baseURL &&
           activeConnection?.babyUID == babyUID &&
           activeConnection?.token == token {
            return
        }
        activeConnection = (baseURL, babyUID, token)
        streamPhase = .connecting
        let escapedBase = jsEscape(baseURL)
        let escapedUID = jsEscape(babyUID)
        let escapedToken = jsEscape(token ?? "")
        webView.evaluateJavaScript("window.NanitPlayer && window.NanitPlayer.connect(\(escapedBase), \(escapedUID), \(escapedToken));")
        applyAudioJS()
    }

    public func disconnect() {
        desiredConnection = nil
        guard activeConnection != nil else { return }
        activeConnection = nil
        streamPhase = .idle
        if isPageReady {
            webView.evaluateJavaScript("window.NanitPlayer && window.NanitPlayer.disconnect();")
        }
    }

    /// Shown when Nanit refuses another viewer (its limit on people watching at once).
    public static let busyMessage = "Too many people are watching on Nanit right now"

    /// Zoom the picture: `panX`/`panY` are offsets as a fraction of the view's width and height.
    public func setZoom(_ scale: CGFloat, panX: CGFloat, panY: CGFloat, animated: Bool) {
        guard isPageReady else { return }
        let js = "window.NanitPlayer && window.NanitPlayer.setZoom(\(Double(scale)), \(Double(panX)), \(Double(panY)), \(animated));"
        webView.evaluateJavaScript(js)
    }

    public func setAudio(muted: Bool, volume: Double) {
        currentMuted = muted
        currentVolume = max(0, min(1, volume))
        if isPageReady {
            applyAudioJS()
        }
    }

    public func setNoiseCleanup(_ on: Bool) {
        noiseCleanup = on
        if isPageReady { applyAudioJS() }
    }

    private func applyAudioJS() {
        webView.evaluateJavaScript("window.NanitPlayer && window.NanitPlayer.setNoiseCleanup(\(noiseCleanup));")
        let mutedStr = currentMuted ? "true" : "false"
        let volStr = String(format: "%.3f", currentVolume)
        webView.evaluateJavaScript("window.NanitPlayer && window.NanitPlayer.setAudio(\(mutedStr), \(volStr));")
    }

    private func jsEscape(_ value: String) -> String {
        guard let data = try? JSONEncoder().encode(value),
              let json = String(data: data, encoding: .utf8) else {
            return "\"\""
        }
        return json
    }

    // MARK: - WKScriptMessageHandler

    public func userContentController(
        _ userContentController: WKUserContentController,
        didReceive message: WKScriptMessage
    ) {
        guard let body = message.body as? [String: Any],
              let type = body["type"] as? String else {
            return
        }
        switch type {
        case "ready":
            isPageReady = true
            applyAudioJS()
            if let desired = desiredConnection {
                ensureConnected(baseURL: desired.baseURL, babyUID: desired.babyUID, token: desired.token)
            }
        case "state":
            let st = body["state"] as? String ?? ""
            switch st {
            case "connecting": streamPhase = .connecting
            case "live": streamPhase = .live
            case "reconnecting": streamPhase = .reconnecting
            case "idle": streamPhase = .idle
            case "error":
                let busy = (body["code"] as? String) == "stream_limit"
                streamPhase = .error(busy ? Self.busyMessage : (body["message"] as? String ?? "Stream error"))
            default: break
            }
        case "audio":
            let rms = body["rms"] as? Double ?? 0
            let bands = (body["bands"] as? [Double]) ?? [0.08, 0.14, 0.10, 0.08, 0.06]
            onAudioSample?(AudioSample(rms: rms, bands: bands))
        case "motion":
            if let score = body["score"] as? Double {
                onMotionScore?(score)
            }
        default:
            break
        }
    }
}

/// Hosts the single persistent WKWebView inside any SwiftUI slot (micro-thumb or full card)
/// cleanly reparenting it without tearing down the WebRTC session.
public struct LiveVideoSurface: NSViewRepresentable {
    public let webView: WKWebView

    public init(webView: WKWebView) {
        self.webView = webView
    }

    public func makeNSView(context: Context) -> VideoContainerView {
        let container = VideoContainerView()
        container.attach(webView)
        return container
    }

    public func updateNSView(_ nsView: VideoContainerView, context: Context) {
        nsView.attach(webView)
    }
}

public final class VideoContainerView: NSView {
    public override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.backgroundColor = NSColor(red: 0.071, green: 0.086, blue: 0.078, alpha: 1.0).cgColor
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    public func attach(_ webView: WKWebView) {
        if webView.superview !== self {
            webView.removeFromSuperview()
            webView.translatesAutoresizingMaskIntoConstraints = false
            addSubview(webView)
            NSLayoutConstraint.activate([
                webView.leadingAnchor.constraint(equalTo: leadingAnchor),
                webView.trailingAnchor.constraint(equalTo: trailingAnchor),
                webView.topAnchor.constraint(equalTo: topAnchor),
                webView.bottomAnchor.constraint(equalTo: bottomAnchor),
            ])
        }
    }

    /// Pass mouse hover and click events through to SwiftUI overlay controls and panel dragging.
    public override func hitTest(_ point: NSPoint) -> NSView? {
        nil
    }
}

#if DEBUG
extension WebRTCPlayerController {
    /// Preview renderer only.
    func debugSetPhase(_ phase: StreamPhase) {
        streamPhase = phase
    }
}
#endif
