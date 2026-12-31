import Foundation

/// Async HTTP client for the local `memee api` server. Reads are open on
/// loopback; writes carry the bearer token the app launched the backend with.
actor MemeeClient {
    struct APIError: Error, LocalizedError {
        let status: Int
        let detail: String
        var errorDescription: String? { "memee api \(status): \(detail)" }
    }

    private let baseURL: URL
    private let token: String?
    private let session: URLSession

    init(baseURL: URL, token: String?) {
        self.baseURL = baseURL
        self.token = token
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 10
        self.session = URLSession(configuration: cfg)
    }

    private func request(_ method: String, _ path: String,
                         query: [URLQueryItem] = [],
                         body: Encodable? = nil) async throws -> Data {
        var comps = URLComponents(url: baseURL.appendingPathComponent(path),
                                  resolvingAgainstBaseURL: false)!
        if !query.isEmpty { comps.queryItems = query }
        var req = URLRequest(url: comps.url!)
        req.httpMethod = method
        if let token, method != "GET" {
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        if let body {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONEncoder().encode(AnyEncodable(body))
        }
        let (data, resp) = try await session.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(code) else {
            throw APIError(status: code,
                           detail: String(data: data, encoding: .utf8) ?? "")
        }
        return data
    }

    private func decode<T: Decodable>(_ data: Data) throws -> T {
        try JSONDecoder().decode(T.self, from: data)
    }

    // ── Reads ────────────────────────────────────────────────
    func health() async -> Bool {
        (try? await request("GET", "api/v1/stats")) != nil
    }

    func realmsSummary() async throws -> RealmsSummary {
        try decode(try await request("GET", "api/v1/realms/summary"))
    }

    func memories(realm: Realm?, includePersonal: Bool) async throws -> [MemoryItem] {
        var q: [URLQueryItem] = []
        if let realm { q.append(.init(name: "realm", value: realm.rawValue)) }
        if includePersonal { q.append(.init(name: "include_personal", value: "true")) }
        // The API may return a bare array or an envelope; handle both.
        let data = try await request("GET", "api/v1/memories", query: q)
        if let arr = try? JSONDecoder().decode([MemoryItem].self, from: data) {
            return arr
        }
        struct Env: Decodable { let memories: [MemoryItem]?; let results: [MemoryItem]? }
        let env = try JSONDecoder().decode(Env.self, from: data)
        return env.memories ?? env.results ?? []
    }

    func profile() async throws -> [ProfileFact] {
        try decode(try await request("GET", "api/v1/profile"))
    }

    func projects() async throws -> [Project] {
        try decode(try await request("GET", "api/v1/projects"))
    }

    func projectMemories(id: String) async throws -> [MemoryItem] {
        let enc = id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? id
        return try decode(try await request("GET", "api/v1/projects/\(enc)/memories"))
    }

    func clients() async throws -> ClientsResponse {
        try decode(try await request("GET", "api/v1/clients"))
    }

    func adoption(sinceDays: Int = 30) async throws -> AdoptionResponse {
        try decode(try await request(
            "GET", "api/v1/adoption",
            query: [.init(name: "since_days", value: String(sinceDays))]))
    }

    func episodes(includePersonal: Bool, limit: Int = 50) async throws -> [Episode] {
        let q = [URLQueryItem(name: "include_personal", value: includePersonal ? "true" : "false"),
                 URLQueryItem(name: "limit", value: String(limit))]
        return try decode(try await request("GET", "api/v1/episodes", query: q))
    }

    // ── Writes ───────────────────────────────────────────────
    struct ProfileBody: Encodable { let topic: String; let content: String; let pinned: Bool }
    func setFact(topic: String, content: String, pinned: Bool) async throws {
        _ = try await request("POST", "api/v1/profile",
                              body: ProfileBody(topic: topic, content: content, pinned: pinned))
    }
    func removeFact(topic: String) async throws {
        _ = try await request("DELETE", "api/v1/profile/\(topic.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? topic)")
    }

    struct EpisodeBody: Encodable { let title: String; let summary: String; let project: String?; let outcome: String? }
    func recordEpisode(title: String, summary: String, project: String?, outcome: String?) async throws {
        _ = try await request("POST", "api/v1/episodes",
                              body: EpisodeBody(title: title, summary: summary, project: project, outcome: outcome))
    }

    struct MemoryBody: Encodable { let type: String; let title: String; let content: String; let tags: [String] }
    func recordMemory(type: String, title: String, content: String, tags: [String]) async throws {
        _ = try await request("POST", "api/v1/memories",
                              body: MemoryBody(type: type, title: title, content: content, tags: tags))
    }
    func forget(id: String, purge: Bool) async throws {
        let q = purge ? [URLQueryItem(name: "purge", value: "true")] : []
        _ = try await request("DELETE", "api/v1/memories/\(id)", query: q)
    }

    // ── Inbox: staged captures awaiting review ────────────────
    func inbox(includePersonal: Bool = true) async throws -> InboxResponse {
        try decode(try await request(
            "GET", "api/v1/inbox",
            query: [.init(name: "include_personal", value: includePersonal ? "true" : "false")]))
    }

    func inboxSources(includePersonal: Bool = true) async throws -> InboxSourcesResponse {
        try decode(try await request(
            "GET", "api/v1/inbox/sources",
            query: [.init(name: "include_personal", value: includePersonal ? "true" : "false")]))
    }

    struct KeepBody: Encodable {
        let title: String?; let content: String?
        let realm: String?; let tags: [String]?
    }
    /// Keep a staged memory: optional edits first, then it goes live.
    func keep(id: String, title: String? = nil, content: String? = nil,
              realm: String? = nil, tags: [String]? = nil) async throws {
        _ = try await request("POST", "api/v1/inbox/\(id)/keep",
                              body: KeepBody(title: title, content: content, realm: realm, tags: tags))
    }

    /// Drop a staged memory for good (hard delete, history included).
    func drop(id: String) async throws {
        _ = try await request("POST", "api/v1/inbox/\(id)/drop")
    }

    private struct BulkResponse: Decodable { let count: Int }
    func keepAll(includePersonal: Bool = true) async throws -> Int {
        let data = try await request(
            "POST", "api/v1/inbox/keep-all",
            query: [.init(name: "include_personal", value: includePersonal ? "true" : "false")])
        return (try decode(data) as BulkResponse).count
    }
    func dropAll(includePersonal: Bool = true) async throws -> Int {
        let data = try await request(
            "POST", "api/v1/inbox/drop-all",
            query: [.init(name: "include_personal", value: includePersonal ? "true" : "false")])
        return (try decode(data) as BulkResponse).count
    }

    // ── Today's question ─────────────────────────────────────
    func interviewNext() async throws -> InterviewQuestion? {
        (try decode(try await request("GET", "api/v1/interview/next")) as InterviewNextResponse).question
    }

    struct AnswerBody: Encodable { let id: String; let answer: String; let action: String }
    /// `action`: "answer" (default) · "skip" (never again) · "snooze" (ask in a week).
    func interviewAnswer(id: String, answer: String, action: String = "answer") async throws -> InterviewAnswerResponse {
        try decode(try await request("POST", "api/v1/interview/answer",
                                     body: AnswerBody(id: id, answer: answer, action: action)))
    }

    // ── Historical import ────────────────────────────────────
    struct ImportBody: Encodable {
        let source: String; let path: String
        let commit: Bool; let active: Bool
    }
    /// Import can take a while on a large export, so this uses its own request
    /// with a generous timeout rather than the shared 10s one.
    func runImport(source: String, path: String, commit: Bool, active: Bool) async throws -> ImportSummary {
        var req = URLRequest(url: baseURL.appendingPathComponent("api/v1/import"))
        req.httpMethod = "POST"
        req.timeoutInterval = 300
        if let token { req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONEncoder().encode(
            ImportBody(source: source, path: path, commit: commit, active: active))
        let (data, resp) = try await session.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(code) else {
            throw APIError(status: code, detail: String(data: data, encoding: .utf8) ?? "")
        }
        return try JSONDecoder().decode(ImportSummary.self, from: data)
    }
}

/// Type-erasing wrapper so `request(body:)` can take any Encodable.
private struct AnyEncodable: Encodable {
    private let encodeFn: (Encoder) throws -> Void
    init(_ wrapped: Encodable) { encodeFn = wrapped.encode }
    func encode(to encoder: Encoder) throws { try encodeFn(encoder) }
}
