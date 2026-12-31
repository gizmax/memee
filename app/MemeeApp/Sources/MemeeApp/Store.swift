import Foundation

/// Observable app state: loads from the backend and publishes to the UI.
@MainActor
final class Store: ObservableObject {
    @Published var summary = RealmsSummary()
    @Published var memories: [MemoryItem] = []
    @Published var profile: [ProfileFact] = []
    @Published var episodes: [Episode] = []
    @Published var projects: [Project] = []
    @Published var projectMemories: [MemoryItem] = []
    @Published var clients = ClientsResponse()
    @Published var selection: SidebarItem = .realm(.professional)
    @Published var loading = false
    @Published var errorText: String?

    let backend: Backend
    init(backend: Backend) { self.backend = backend }

    private var client: MemeeClient { backend.client() }

    func start() async {
        await backend.ensureRunning()
        await reloadAll()
    }

    func reloadAll() async {
        loading = true
        defer { loading = false }
        do {
            summary = try await client.realmsSummary()
            profile = try await client.profile()
            episodes = try await client.episodes(includePersonal: true)
            projects = (try? await client.projects()) ?? projects
            clients = (try? await client.clients()) ?? clients
            try await loadSelection()
            errorText = nil
        } catch {
            errorText = error.localizedDescription
        }
    }

    func loadSelection() async throws {
        switch selection {
        case .realm(let r):
            memories = try await client.memories(realm: r, includePersonal: r == .personal)
        case .project(let id, _):
            projectMemories = try await client.projectMemories(id: id)
        default:
            break
        }
    }

    /// The currently-selected project's list row (name, count), if any.
    var selectedProject: Project? {
        if case .project(let id, _) = selection {
            return projects.first { $0.id == id }
        }
        return nil
    }

    /// Refresh just the clients dashboard (menubar popover), quietly.
    func reloadClients() async {
        if let c = try? await client.clients() { clients = c }
    }

    func select(_ item: SidebarItem) {
        selection = item
        Task { try? await loadSelection() }
    }

    // ── Mutations ────────────────────────────────────────────
    func addFact(topic: String, content: String, pinned: Bool) async {
        do {
            try await client.setFact(topic: topic, content: content, pinned: pinned)
            profile = try await client.profile()
        } catch { errorText = error.localizedDescription }
    }

    func removeFact(_ topic: String) async {
        do {
            try await client.removeFact(topic: topic)
            profile = try await client.profile()
        } catch { errorText = error.localizedDescription }
    }

    func forget(_ id: String) async {
        do {
            try await client.forget(id: id, purge: false)
            try await loadSelection()
        } catch { errorText = error.localizedDescription }
    }
}

enum SidebarItem: Hashable {
    case inbox
    case realm(Realm)
    case project(id: String, name: String)
    case timeline
    case profile
    case connect
    case importHistory
}
