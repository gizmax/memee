import Foundation

// Wire models matching the memee REST API (docs: docs/remote-serve.md + api_v1).
// Field names mirror the JSON exactly so Codable needs no CodingKeys.

struct RealmsSummary: Codable, Sendable {
    var professional: Int = 0
    var personal: Int = 0
    var project: Int = 0
    var total: Int = 0
    var edition: String = "personal"
}

struct MemoryItem: Codable, Identifiable, Sendable {
    let id: String
    var title: String
    var content: String?
    var realm: String?
    var sensitivity: String?
    var maturity: String?
    var confidence_score: Double?
    var tags: [String]?
    var updated_at: String?
    var source_agent: String?

    var realmLabel: String { (realm ?? "professional").capitalized }
    var maturityPlain: String {
        switch maturity {
        case "canon": return "proven"
        case "validated": return "confirmed"
        case "tested": return "tried once"
        case "hypothesis": return "new idea"
        case "deprecated": return "retired"
        default: return maturity ?? ""
        }
    }
}

struct ProfileFact: Codable, Identifiable, Sendable {
    var topic: String
    var content: String
    var pinned: Bool = false
    var updated_at: String?
    var id: String { topic }
}

struct Episode: Codable, Identifiable, Sendable {
    let id: String
    var title: String
    var summary: String?
    var project: String?
    var outcome: String?
    var realm: String?
    var occurred_at: String?
}

struct Project: Codable, Identifiable, Sendable {
    let id: String
    var name: String
    var stack: [String]?
    var tags: [String]?
    var memories: Int = 0
}

/// One AI tool/agent Memee can be wired into (Claude Code, Cursor, …).
struct ClientTool: Codable, Identifiable, Sendable {
    var name: String
    var detected: Bool
    var configured: Bool
    var id: String { name }
}

/// Public-connector state (Claude/ChatGPT reaching Memee over the connector).
struct ConnectorState: Codable, Sendable {
    var supported = false
    var installed = false
    var loaded = false
    var funnel = false
    var authorized = false
    var url: String = ""

    /// Live only when the LaunchAgent is loaded and a Funnel is serving it.
    var live: Bool { loaded && funnel }
}

struct ClientsResponse: Codable, Sendable {
    var clients: [ClientTool] = []
    var connector: ConnectorState? = nil
}

struct ImportSummary: Codable, Sendable {
    var source = ""
    var conversations = 0
    var lessons = 0
    var episodes = 0
    var profile_facts = 0
    var skipped_noise = 0
    var deduped = 0
    var hard_blocked = 0
    var committed = false
    var active = false
    var notes: [String] = []
}

/// One agent's adoption row — is it actually USING the shared memory?
struct AdoptionAgent: Codable, Identifiable, Sendable {
    var agent: String
    var briefs: Int = 0
    var searches: Int = 0
    var used: Int = 0
    var reads: Int = 0
    var records: Int = 0
    var acceptance: Double? = nil
    var id: String { agent }

    var acceptancePct: String {
        guard let a = acceptance else { return "—" }
        return "\(Int((a * 100).rounded()))%"
    }
    /// A blunt engagement score for the bar: reads + records this window.
    var activity: Int { reads + records }
}

struct AdoptionResponse: Codable, Sendable {
    var since_days: Int = 30
    var agents: [AdoptionAgent] = []
}

// MARK: - Inbox (staged captures awaiting review)

/// One memory Memee captured that is waiting for a human to keep or drop.
struct InboxItem: Codable, Identifiable, Sendable {
    let id: String
    var title: String
    var content: String
    var type: String?
    var realm: String?
    var sensitivity: String?
    var tags: [String]?
    var source_agent: String?
    /// Normalised capture path: "claude-ai" · "claude-code" · "claude-export" · other.
    var source: String?
    var created_at: String?

    var realmLabel: String { (realm ?? "professional").capitalized }

    /// Human name for the source chip.
    var sourceLabel: String {
        switch (source ?? "").lowercased() {
        case "claude-ai":     return "claude.ai"
        case "claude-code":   return "Claude Code"
        case "claude-export": return "Claude export"
        case "":              return source_agent ?? "agent"
        default:              return source ?? ""
        }
    }
    var sourceSymbol: String {
        switch (source ?? "").lowercased() {
        case "claude-ai":     return "bubble.left.and.bubble.right"
        case "claude-code":   return "terminal"
        case "claude-export": return "square.and.arrow.down"
        default:              return "sparkles"
        }
    }
}

struct InboxResponse: Codable, Sendable {
    var items: [InboxItem] = []
    var count: Int = 0
}

/// Status of one capture path (is it set up, when did it last run, what is waiting).
struct InboxSource: Codable, Identifiable, Sendable {
    var name: String
    var configured: Bool
    var last_run: String?
    var last_error: String?
    var staged: Int = 0
    var id: String { name }

    var displayName: String {
        switch name {
        case "claude-ai":     return "claude.ai"
        case "claude-code":   return "Claude Code"
        case "claude-export": return "Claude export"
        default:              return name
        }
    }
}

struct InboxSourcesResponse: Codable, Sendable {
    var sources: [InboxSource] = []
}

// MARK: - Today's question

struct InterviewMemoryRef: Codable, Sendable {
    var id: String
    var title: String
}

/// Memee's one question a day. `options` empty = free-text answer.
struct InterviewQuestion: Codable, Identifiable, Sendable {
    var id: String
    var key: String?
    var kind: String
    var text: String
    var hint: String?
    var memory: InterviewMemoryRef?
    var options: [String] = []
}

struct InterviewNextResponse: Codable, Sendable {
    var question: InterviewQuestion?
}

struct InterviewAnswerResponse: Codable, Sendable {
    var status: String
    var issues: [String]?
}

/// The three user-facing realms the sidebar is organised around.
enum Realm: String, CaseIterable, Identifiable, Sendable {
    case professional, personal, project
    var id: String { rawValue }
    var display: String {
        switch self {
        case .professional: return "Professional"
        case .personal: return "Personal"
        case .project: return "Project"
        }
    }
    var symbol: String {
        switch self {
        case .professional: return "briefcase"
        case .personal: return "person.crop.circle"
        case .project: return "folder"
        }
    }
}
