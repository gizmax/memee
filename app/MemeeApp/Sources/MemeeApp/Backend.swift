import Foundation

/// Manages the local `memee api` process. The app owns a bearer token for the
/// session, launches the backend with it, and hands it to MemeeClient for
/// writes. If a backend is already reachable, we connect instead of spawning.
@MainActor
final class Backend: ObservableObject {
    @Published var running = false
    @Published var lastError: String?

    let host = "127.0.0.1"
    let port = 7878
    let token: String
    private var process: Process?

    var baseURL: URL { URL(string: "http://\(host):\(port)")! }

    init() {
        // A per-launch token: used only for local writes over loopback.
        self.token = Backend.loadOrMakeToken()
    }

    func client() -> MemeeClient { MemeeClient(baseURL: baseURL, token: token) }

    /// Try an existing server first; otherwise spawn `memee api`.
    func ensureRunning() async {
        let probe = MemeeClient(baseURL: baseURL, token: token)
        if await probe.health() { running = true; return }
        spawn()
        // Poll for readiness up to ~8s.
        for _ in 0..<40 {
            try? await Task.sleep(nanoseconds: 200_000_000)
            if await probe.health() { running = true; return }
        }
        lastError = "Could not start the memee backend on \(host):\(port)."
    }

    private func spawn() {
        guard let exe = Backend.resolveMemeeBinary() else {
            lastError = "memee not found on PATH. Install it, then reopen the app."
            return
        }
        let p = Process()
        p.executableURL = exe
        p.arguments = ["api", "--host", host, "--port", String(port)]
        var env = ProcessInfo.processInfo.environment
        env["MEMEE_TOKEN"] = token
        p.environment = env
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        do {
            try p.run()
            process = p
        } catch {
            lastError = "Failed to launch memee api: \(error.localizedDescription)"
        }
    }

    func shutdown() {
        process?.terminate()
        process = nil
        running = false
    }

    /// Loopback endpoint + bearer token for out-of-band writers — the
    /// "Send to Memee" service and the `memee://record` URL scheme, which run
    /// outside the SwiftUI scene and hold no `Backend` instance. The token is
    /// file-persisted (`~/.memee/app-api-token`), so this matches whatever
    /// `memee api` the app launched or attached to.
    static func captureEndpoint() -> (baseURL: URL, token: String) {
        let be = Backend()
        return (be.baseURL, be.token)
    }

    // ── Helpers ──────────────────────────────────────────────
    private static func resolveMemeeBinary() -> URL? {
        let candidates = [
            ProcessInfo.processInfo.environment["MEMEE_BINARY"],
            "/opt/homebrew/bin/memee",
            "/usr/local/bin/memee",
            NSHomeDirectory() + "/.local/bin/memee",
        ].compactMap { $0 }
        for c in candidates where FileManager.default.isExecutableFile(atPath: c) {
            return URL(fileURLWithPath: c)
        }
        // Fall back to `which memee` via the login shell.
        let which = Process()
        which.executableURL = URL(fileURLWithPath: "/bin/sh")
        which.arguments = ["-lc", "command -v memee"]
        let pipe = Pipe()
        which.standardOutput = pipe
        try? which.run()
        which.waitUntilExit()
        let out = String(data: pipe.fileHandleForReading.readDataToEndOfFile(),
                         encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let out, !out.isEmpty, FileManager.default.isExecutableFile(atPath: out) {
            return URL(fileURLWithPath: out)
        }
        return nil
    }

    private static func loadOrMakeToken() -> String {
        let dir = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".memee")
        let file = dir.appendingPathComponent("app-api-token")
        if let t = try? String(contentsOf: file, encoding: .utf8),
           !t.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return t.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let token = UUID().uuidString + UUID().uuidString.replacingOccurrences(of: "-", with: "")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try? token.write(to: file, atomically: true, encoding: .utf8)
        return token
    }
}
