import AppKit
import Foundation
import UserNotifications

/// One piece of text on its way into Memee — from the "Send to Memee"
/// service, the `memee://record` URL scheme, or anything else that can hand
/// the app a string.
struct CaptureRequest {
    var text: String
    var title: String? = nil
    var realm: String? = nil
    var tags: [String] = []
    /// The app the text came from. Captured *before* any of our UI takes
    /// focus; when nil the service falls back to the last app it saw active.
    var sourceApp: String? = nil
}

enum CaptureOutcome {
    case saved(title: String, handle: String)
    case merged(title: String)
    /// The server said no (quality gate, hard blocklist, realm policy).
    case rejected(reason: String)
    /// We never got an answer worth showing: backend down, auth, transport.
    case failed(reason: String)
}

/// Writes captured text to the local `memee api` and shows a small,
/// non-blocking confirmation. Talks to the API directly over URLSession —
/// deliberately independent of `MemeeClient`, which is owned by the main
/// window's store and shaped for reads.
///
/// Conventions (shared with `memee capture` in the CLI):
/// * title = first sentence of the first line, ≤ 80 chars, `"Captured: "`
///   prefix when shorter than the gate's 10-char floor;
/// * content = full text + trailing `Source: <app> · <ISO date>`;
/// * type `observation`, tags `captured` + `app:<slug>`; realm left to the
///   server's classifier unless the caller pins it.
@MainActor
final class CaptureService {
    static let shared = CaptureService()

    static let titleMax = 80
    static let titleMin = 10
    static let titlePrefix = "Captured: "
    static let captureTag = "captured"
    static let agentLabel = "capture"

    private let feedback = CaptureFeedback()
    private var frontmostObserver: NSObjectProtocol?
    /// Last app that was active and is not us — the source for a URL-scheme
    /// capture, where LaunchServices has already activated Memee by the time
    /// `onOpenURL` fires.
    private(set) var lastOtherFrontmostApp: String?

    private init() {}

    // MARK: - Entry points

    /// Fire-and-forget: capture, then confirm or explain. Never throws, never
    /// blocks the caller (the Services machinery calls us synchronously on the
    /// main thread and expects a fast return).
    func captureAndNotify(_ request: CaptureRequest) {
        Task { [weak self] in
            guard let self else { return }
            let outcome = await self.capture(request)
            self.feedback.present(outcome)
        }
    }

    /// `memee://record?text=…&title=…&realm=…&tags=a,b&source=Raycast`
    /// (all values percent-encoded). Returns false when the URL is not ours.
    @discardableResult
    func handle(url: URL) -> Bool {
        guard url.scheme?.lowercased() == "memee" else { return false }
        // Take the frontmost app *now*, before anything below can touch UI.
        let frontmostNow = Self.frontmostAppName()
        let host = (url.host ?? "").lowercased()
        let path = url.path.trimmingCharacters(in: CharacterSet(charactersIn: "/")).lowercased()
        guard host == "record" || host == "capture" || path == "record" || path == "capture" else {
            feedback.present(.failed(reason: "Unknown memee:// action “\(host.isEmpty ? path : host)”."))
            return true
        }
        let comps = URLComponents(url: url, resolvingAgainstBaseURL: false)
        var params: [String: String] = [:]
        for item in comps?.queryItems ?? [] {
            // URLComponents percent-decodes; "+" survives, so treat it as a space
            // the way form-encoding callers (Shortcuts, shell one-liners) expect.
            params[item.name.lowercased()] = item.value?.replacingOccurrences(of: "+", with: " ")
        }
        let text = params["text"] ?? params["content"] ?? params["body"] ?? ""
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            feedback.present(.rejected(reason: "memee://record needs a text= parameter."))
            return true
        }
        let tags = (params["tags"] ?? "")
            .split(separator: ",").map { String($0) }
        let source = params["source"].flatMap { $0.isEmpty ? nil : $0 } ?? frontmostNow
        captureAndNotify(CaptureRequest(
            text: text,
            title: params["title"].flatMap { $0.isEmpty ? nil : $0 },
            realm: params["realm"].flatMap { $0.isEmpty ? nil : $0.lowercased() },
            tags: tags,
            sourceApp: source
        ))
        return true
    }

    /// Remember the last non-Memee app that became active, so a capture that
    /// arrives after we were activated (URL scheme) still knows its origin.
    func startTrackingFrontmostApp() {
        guard frontmostObserver == nil else { return }
        lastOtherFrontmostApp = Self.frontmostAppName()
        frontmostObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil, queue: .main
        ) { note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            guard let app, app.processIdentifier != ProcessInfo.processInfo.processIdentifier,
                  let name = app.localizedName, !name.isEmpty else { return }
            Task { @MainActor in
                CaptureService.shared.lastOtherFrontmostApp = name
            }
        }
    }

    // MARK: - The write

    func capture(_ request: CaptureRequest) async -> CaptureOutcome {
        let text = request.text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return .rejected(reason: "Nothing to capture (empty text).") }

        let source = request.sourceApp ?? lastOtherFrontmostApp ?? "Mac"
        let title = (request.title?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap {
            $0.isEmpty ? nil : $0
        } ?? Self.deriveTitle(text)
        let content = text + "\n\n" + Self.sourceLine(source)
        let tags = Self.normalizeTags([Self.captureTag, "app:" + Self.slug(source)] + request.tags)

        var body: [String: Any] = [
            "type": "observation",
            "title": title,
            "content": content,
            "tags": tags,
            "context": ["captured_from": source, "surface": Self.agentLabel],
        ]
        if let realm = request.realm, !realm.isEmpty {
            // POST /memories does not take a realm yet; carry the request in
            // `context` (and as a top-level hint the server may grow into).
            body["realm"] = realm
            var ctx = body["context"] as? [String: Any] ?? [:]
            ctx["requested_realm"] = realm
            body["context"] = ctx
        }

        let endpoint = Backend.captureEndpoint()
        var req = URLRequest(url: endpoint.baseURL.appendingPathComponent("api/v1/memories"))
        req.httpMethod = "POST"
        req.timeoutInterval = 10
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
        req.setValue(Self.agentLabel, forHTTPHeaderField: "X-Memee-Agent")
        do {
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        } catch {
            return .failed(reason: "Could not encode the capture: \(error.localizedDescription)")
        }

        let data: Data
        let status: Int
        do {
            let cfg = URLSessionConfiguration.ephemeral
            cfg.timeoutIntervalForRequest = 10
            let (d, resp) = try await URLSession(configuration: cfg).data(for: req)
            data = d
            status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        } catch {
            return .failed(reason: "Memee backend not reachable — open Memee once. (\(error.localizedDescription))")
        }

        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        switch status {
        case 201:
            let memory = json?["memory"] as? [String: Any]
            let id = (memory?["id"] as? String) ?? ""
            let savedTitle = (memory?["title"] as? String) ?? title
            return .saved(title: savedTitle, handle: id.isEmpty ? "" : "[mem:\(id.prefix(8))]")
        case 200:
            let statusWord = (json?["status"] as? String) ?? ""
            if statusWord == "merged" {
                let memory = json?["memory"] as? [String: Any]
                return .merged(title: (memory?["title"] as? String) ?? title)
            }
            // "flagged": the gate parked it for manual review — not stored.
            let issues = (json?["issues"] as? [String]) ?? []
            let reason = (json?["reason"] as? String) ?? "flagged for review"
            return .rejected(reason: ([reason] + issues).joined(separator: " · "))
        case 400..<500:
            return .rejected(reason: Self.serverReason(json, fallback: "HTTP \(status)"))
        default:
            return .failed(reason: Self.serverReason(json, fallback: "HTTP \(status)"))
        }
    }

    // MARK: - Conventions

    static func frontmostAppName() -> String? {
        guard let app = NSWorkspace.shared.frontmostApplication,
              app.processIdentifier != ProcessInfo.processInfo.processIdentifier
        else { return nil }
        return app.localizedName
    }

    /// First sentence of the first non-empty line, trimmed to `titleMax`;
    /// `"Captured: "` prefix when shorter than the gate's floor.
    static func deriveTitle(_ text: String) -> String {
        let firstLine = text
            .split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .first { !$0.isEmpty } ?? ""
        var title = firstSentence(of: firstLine)
            .split(whereSeparator: \.isWhitespace).joined(separator: " ")
        if title.count > titleMax {
            var cut = String(title.prefix(titleMax))
            if let space = cut.lastIndex(of: " "),
               cut.distance(from: cut.startIndex, to: space) >= titleMax / 2 {
                cut = String(cut[..<space])
            }
            title = cut.trimmingCharacters(in: CharacterSet(charactersIn: " ,;:-")) + "…"
        }
        if title.count < titleMin {
            title = (titlePrefix + title).trimmingCharacters(in: .whitespaces)
        }
        return title
    }

    private static func firstSentence(of line: String) -> String {
        // Split on ". ", "! ", "? " — a terminator followed by whitespace.
        var out = ""
        var previous: Character?
        for ch in line {
            if let p = previous, ch.isWhitespace, ".!?".contains(p) { break }
            out.append(ch)
            previous = ch
        }
        return out
    }

    static func sourceLine(_ source: String, now: Date = Date()) -> String {
        let fmt = ISO8601DateFormatter()
        fmt.formatOptions = [.withInternetDateTime]
        return "Source: \(source) · \(fmt.string(from: now))"
    }

    /// `"Google Chrome"` → `google-chrome` (mirrors `cli_capture.app_slug`).
    static func slug(_ name: String) -> String {
        let lowered = name.lowercased()
        var out = ""
        var pendingDash = false
        for scalar in lowered.unicodeScalars {
            let isAlnum = (scalar.value >= 0x61 && scalar.value <= 0x7A)
                || (scalar.value >= 0x30 && scalar.value <= 0x39)
            if isAlnum {
                if pendingDash, !out.isEmpty { out.append("-") }
                pendingDash = false
                out.unicodeScalars.append(scalar)
            } else {
                pendingDash = true
            }
        }
        return out.isEmpty ? "unknown" : out
    }

    /// Lower-case, whitespace → `-`, dedupe, order-preserving.
    static func normalizeTags(_ tags: [String]) -> [String] {
        var seen = Set<String>()
        var out: [String] = []
        for raw in tags {
            for part in raw.split(separator: ",") {
                let tag = part.trimmingCharacters(in: .whitespacesAndNewlines)
                    .lowercased()
                    .split(whereSeparator: \.isWhitespace).joined(separator: "-")
                if !tag.isEmpty, seen.insert(tag).inserted { out.append(tag) }
            }
        }
        return out
    }

    private static func serverReason(_ json: [String: Any]?, fallback: String) -> String {
        if let issues = json?["issues"] as? [String], !issues.isEmpty {
            return issues.joined(separator: " · ")
        }
        if let detail = json?["detail"] as? String { return detail }
        if let detail = json?["detail"] as? [[String: Any]] {
            let msgs = detail.compactMap { $0["msg"] as? String }
            if !msgs.isEmpty { return msgs.joined(separator: " · ") }
        }
        if let reason = json?["reason"] as? String { return reason }
        return fallback
    }
}

// MARK: - Confirmation UI

/// A banner through `UNUserNotificationCenter` when the app is bundled and
/// notifications are authorized; otherwise a floating HUD panel that never
/// takes focus and fades after ~1.5 s (longer for an error, which the user
/// has to read).
@MainActor
final class CaptureFeedback {
    private var hudPanel: NSPanel?
    private var hideWorkItem: DispatchWorkItem?

    func present(_ outcome: CaptureOutcome) {
        let (headline, detail, isError): (String, String, Bool)
        switch outcome {
        case .saved(let title, let handle):
            headline = "Saved to Memee"
            detail = handle.isEmpty ? title : "\(title)  \(handle)"
            isError = false
        case .merged(let title):
            headline = "Merged into Memee"
            detail = title
            isError = false
        case .rejected(let reason):
            headline = "Not saved"
            detail = reason
            isError = true
        case .failed(let reason):
            headline = "Memee could not save"
            detail = reason
            isError = true
        }
        Task { [weak self] in
            guard let self else { return }
            if await self.postNotification(headline: headline, detail: detail) { return }
            self.showHUD(headline: headline, detail: detail, isError: isError)
        }
    }

    // MARK: Notification banner

    private var notificationsAvailable: Bool {
        // UNUserNotificationCenter aborts the process outside an .app bundle
        // (a bare `swift run` binary has no bundle proxy).
        Bundle.main.bundleIdentifier != nil && Bundle.main.bundleURL.pathExtension == "app"
    }

    /// True when a banner was posted; false means "show the HUD instead".
    private func postNotification(headline: String, detail: String) async -> Bool {
        guard notificationsAvailable else { return false }
        let center = UNUserNotificationCenter.current()
        let settings = await center.notificationSettings()
        switch settings.authorizationStatus {
        case .authorized, .provisional:
            break
        case .notDetermined:
            // Ask once, in the background; this capture uses the HUD.
            Task { _ = try? await center.requestAuthorization(options: [.alert, .sound]) }
            return false
        default:
            return false
        }
        let content = UNMutableNotificationContent()
        content.title = headline
        content.body = detail
        let request = UNNotificationRequest(
            identifier: "memee-capture-\(UUID().uuidString)", content: content, trigger: nil
        )
        do {
            try await center.add(request)
            return true
        } catch {
            return false
        }
    }

    // MARK: HUD panel

    private func showHUD(headline: String, detail: String, isError: Bool) {
        hideWorkItem?.cancel()
        hudPanel?.orderOut(nil)

        let width: CGFloat = 340
        let height: CGFloat = 64
        let panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: width, height: height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered, defer: false
        )
        panel.level = .statusBar
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.ignoresMouseEvents = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.collectionBehavior = [.canJoinAllSpaces, .transient, .ignoresCycle]

        let effect = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        effect.material = .hudWindow
        effect.blendingMode = .behindWindow
        effect.state = .active
        effect.wantsLayer = true
        effect.layer?.cornerRadius = 14
        effect.layer?.masksToBounds = true

        let icon = NSImageView(frame: NSRect(x: 16, y: (height - 22) / 2, width: 22, height: 22))
        icon.image = NSImage(
            systemSymbolName: isError ? "exclamationmark.triangle.fill" : "brain",
            accessibilityDescription: nil
        )
        icon.contentTintColor = isError ? .systemOrange : .controlAccentColor
        icon.symbolConfiguration = .init(pointSize: 18, weight: .medium)

        let head = NSTextField(labelWithString: headline)
        head.font = .systemFont(ofSize: 13, weight: .semibold)
        head.textColor = .labelColor
        head.frame = NSRect(x: 48, y: height / 2 + 1, width: width - 60, height: 18)
        head.lineBreakMode = .byTruncatingTail

        let body = NSTextField(labelWithString: detail)
        body.font = .systemFont(ofSize: 12)
        body.textColor = .secondaryLabelColor
        body.frame = NSRect(x: 48, y: height / 2 - 18, width: width - 60, height: 17)
        body.lineBreakMode = .byTruncatingTail

        effect.addSubview(icon)
        effect.addSubview(head)
        effect.addSubview(body)
        panel.contentView = effect

        // Top-centre of the screen the pointer is on.
        let mouse = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) }
            ?? NSScreen.main ?? NSScreen.screens.first
        if let frame = screen?.visibleFrame {
            panel.setFrameOrigin(NSPoint(x: frame.midX - width / 2, y: frame.maxY - height - 24))
        }

        panel.alphaValue = 0
        panel.orderFrontRegardless()
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.15
            panel.animator().alphaValue = 1
        }
        hudPanel = panel

        let work = DispatchWorkItem { [weak self, weak panel] in
            guard let panel else { return }
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.25
                panel.animator().alphaValue = 0
            }, completionHandler: {
                Task { @MainActor in
                    panel.orderOut(nil)
                    if self?.hudPanel === panel { self?.hudPanel = nil }
                }
            })
        }
        hideWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + (isError ? 3.5 : 1.5), execute: work)
    }
}
