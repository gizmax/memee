import SwiftUI

// MARK: - Model

/// Inbox state, shared between the sidebar (unread count) and the Inbox
/// screen. A singleton rather than a `Store` field so the sidebar badge and
/// the screen never disagree about what is waiting.
@MainActor
final class InboxModel: ObservableObject {
    static let shared = InboxModel()

    @Published var items: [InboxItem] = []
    @Published var count = 0
    @Published var sources: [InboxSource] = []
    @Published var question: InterviewQuestion?
    @Published var busy = false
    @Published var note: String?        // a quiet confirmation ("Kept 3")
    @Published var errorText: String?
    @Published private(set) var loaded = false

    func refresh(client: MemeeClient) async {
        do {
            let r = try await client.inbox()
            items = r.items
            count = r.count
            sources = (try? await client.inboxSources())?.sources ?? sources
            question = (try? await client.interviewNext()) ?? nil
            errorText = nil
            loaded = true
        } catch {
            errorText = error.localizedDescription
        }
    }

    func keep(_ item: InboxItem, title: String?, content: String?, client: MemeeClient) async {
        await run(client: client) {
            try await client.keep(id: item.id, title: title, content: content)
            self.remove(item.id)
            self.note = "Kept — it's now live for your agents."
        }
    }

    func drop(_ item: InboxItem, client: MemeeClient) async {
        await run(client: client) {
            try await client.drop(id: item.id)
            self.remove(item.id)
            self.note = "Dropped."
        }
    }

    func keepAll(client: MemeeClient) async {
        await run(client: client) {
            let n = try await client.keepAll()
            self.note = n == 1 ? "Kept 1 memory." : "Kept \(n) memories."
        }
    }

    func dropAll(client: MemeeClient) async {
        await run(client: client) {
            let n = try await client.dropAll()
            self.note = n == 1 ? "Dropped 1 memory." : "Dropped \(n) memories."
        }
    }

    /// `action`: "answer" · "skip" · "snooze".
    func answer(_ text: String, action: String = "answer", client: MemeeClient) async {
        guard let q = question else { return }
        await run(client: client) {
            let r = try await client.interviewAnswer(id: q.id, answer: text, action: action)
            switch r.status {
            case "rejected", "ambiguous":
                // The question stays open; say why in plain words.
                self.errorText = r.issues?.first
                    ?? "Memee didn't understand that — try one of the options, or say a bit more."
            case "skipped":
                self.question = nil
                self.note = "Okay — never again."
            case "snoozed":
                self.question = nil
                self.note = "Okay — asked again in a week."
            default:
                self.question = nil
                self.note = "Thanks — noted."
            }
        }
    }

    // ── internals ──

    private func remove(_ id: String) {
        items.removeAll { $0.id == id }
        count = max(0, count - 1)
    }

    private func run(client: MemeeClient, _ work: @MainActor () async throws -> Void) async {
        busy = true
        defer { busy = false }
        note = nil
        errorText = nil
        do {
            try await work()
        } catch {
            errorText = error.localizedDescription
        }
        // Re-sync counts and the question from the server after any change.
        await refresh(client: client)
    }
}

// MARK: - Screen

/// The daily loop: answer today's question, then keep / edit / drop what
/// Memee captured since last time.
struct InboxView: View {
    @EnvironmentObject var store: Store
    @ObservedObject private var model = InboxModel.shared
    @State private var confirmKeepAll = false
    @State private var confirmDropAll = false

    private var client: MemeeClient { store.backend.client() }

    var body: some View {
        DetailPage(title: "Inbox", subtitle: subtitle, icon: "tray") {
            HStack(spacing: Space.s) {
                if !model.items.isEmpty {
                    Button("Keep all") { confirmKeepAll = true }
                        .buttonStyle(SoftButtonStyle())
                        .disabled(model.busy)
                    Button("Drop all") { confirmDropAll = true }
                        .buttonStyle(SoftButtonStyle())
                        .disabled(model.busy)
                }
                IconButton(systemName: "arrow.clockwise", help: "Refresh") {
                    Task { await model.refresh(client: client) }
                }
            }
        } content: {
            VStack(alignment: .leading, spacing: Space.l) {
                if let q = model.question {
                    QuestionCard(
                        question: q,
                        busy: model.busy,
                        onAnswer: { text in Task { await answer(text) } },
                        onLater: { Task { await answer("", action: "snooze") } },
                        onSkip: { Task { await answer("", action: "skip") } }
                    )
                }

                if let note = model.note {
                    Label(note, systemImage: "checkmark.circle.fill")
                        .font(Typo.caption)
                        .foregroundStyle(Palette.ok)
                }
                if let err = model.errorText {
                    Label(err, systemImage: "exclamationmark.triangle.fill")
                        .font(Typo.caption)
                        .foregroundStyle(Palette.warn)
                }

                if model.items.isEmpty {
                    if model.loaded {
                        EmptyStateView(
                            icon: "tray",
                            title: "Inbox is empty",
                            message: "Memee captured nothing new. Come back after your next conversation."
                        )
                        .frame(minHeight: model.question == nil ? 280 : 180)
                    }
                } else {
                    Text(model.items.count == 1
                         ? "One new memory to look at. Keep what's right, fix what's off, drop the rest."
                         : "\(model.items.count) new memories to look at. Keep what's right, fix what's off, drop the rest.")
                        .font(Typo.body)
                        .foregroundStyle(Palette.secondary)
                        .fixedSize(horizontal: false, vertical: true)

                    LazyVStack(spacing: Space.m) {
                        ForEach(model.items) { item in
                            InboxCard(
                                item: item,
                                busy: model.busy,
                                onKeep: { title, content in
                                    Task {
                                        await model.keep(item, title: title, content: content, client: client)
                                        await store.reloadAll()
                                    }
                                },
                                onDrop: {
                                    Task { await model.drop(item, client: client) }
                                }
                            )
                        }
                    }
                }

                if !model.sources.isEmpty {
                    SourcesLine(sources: model.sources) {
                        store.select(.connect)
                    }
                    .padding(.top, Space.s)
                }
            }
        }
        .task { await model.refresh(client: client) }
        .confirmationDialog(
            model.items.count == 1 ? "Keep this memory?" : "Keep all \(model.items.count) memories?",
            isPresented: $confirmKeepAll, titleVisibility: .visible
        ) {
            Button("Keep all") {
                Task {
                    await model.keepAll(client: client)
                    await store.reloadAll()
                }
            }
        } message: {
            Text("They go live for every agent that uses your memory.")
        }
        .confirmationDialog(
            model.items.count == 1 ? "Drop this memory?" : "Drop all \(model.items.count) memories?",
            isPresented: $confirmDropAll, titleVisibility: .visible
        ) {
            Button("Drop all", role: .destructive) {
                Task { await model.dropAll(client: client) }
            }
        } message: {
            Text("This can't be undone.")
        }
    }

    private var subtitle: String {
        if !model.loaded { return "Checking what's new…" }
        switch model.count {
        case 0:  return "Nothing new"
        case 1:  return "1 to review"
        default: return "\(model.count) to review"
        }
    }

    private func answer(_ text: String, action: String = "answer") async {
        await model.answer(text, action: action, client: client)
        if action == "answer" { await store.reloadAll() }
    }
}

// MARK: - Today's question

/// The one question Memee has for you today. Option buttons when the engine
/// offers choices; a text field otherwise. "Later" and "Skip" are always one
/// click away — dismissing must never be a guess.
struct QuestionCard: View {
    let question: InterviewQuestion
    let busy: Bool
    let onAnswer: (String) -> Void
    let onLater: () -> Void
    let onSkip: () -> Void
    @State private var text = ""

    private var longOptions: Bool { question.options.contains { $0.count > 28 } }

    var body: some View {
        Card {
            VStack(alignment: .leading, spacing: Space.m) {
                HStack(spacing: Space.s) {
                    Image(systemName: "questionmark.bubble")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(Palette.accent)
                    SectionHeader(title: "Today's question")
                    Spacer()
                    Button("Later", action: onLater)
                        .buttonStyle(.plain)
                        .font(Typo.caption)
                        .foregroundStyle(Palette.secondary)
                        .help("Ask me again in a week")
                    Button("Skip", action: onSkip)
                        .buttonStyle(.plain)
                        .font(Typo.caption)
                        .foregroundStyle(Palette.secondary)
                        .help("Never ask this again")
                }

                Text(question.text)
                    .font(Typo.headline)
                    .foregroundStyle(Palette.text)
                    .fixedSize(horizontal: false, vertical: true)

                if let m = question.memory {
                    HStack(spacing: Space.xs) {
                        Image(systemName: "brain")
                            .font(.system(size: 10, weight: .semibold))
                        Text(m.title)
                            .lineLimit(1)
                    }
                    .font(Typo.caption)
                    .foregroundStyle(Palette.secondary)
                }

                if question.options.isEmpty {
                    HStack(spacing: Space.s) {
                        TextField((question.hint ?? "").isEmpty ? "Your answer…" : question.hint!,
                                  text: $text, axis: .vertical)
                            .textFieldStyle(.roundedBorder)
                            .lineLimit(1...4)
                            .onSubmit { send() }
                        Button("Answer") { send() }
                            .buttonStyle(AccentButtonStyle())
                            .disabled(busy || text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    }
                } else if longOptions {
                    VStack(alignment: .leading, spacing: Space.s) {
                        ForEach(question.options, id: \.self) { opt in
                            Button { onAnswer(opt) } label: {
                                Text(opt).multilineTextAlignment(.leading)
                            }
                            .buttonStyle(SoftButtonStyle())
                            .disabled(busy)
                        }
                    }
                } else {
                    HStack(spacing: Space.s) {
                        ForEach(question.options, id: \.self) { opt in
                            Button(opt) { onAnswer(opt) }
                                .buttonStyle(SoftButtonStyle())
                                .disabled(busy)
                        }
                    }
                }
            }
        }
        .overlay(
            RoundedRectangle(cornerRadius: Radius.card, style: .continuous)
                .strokeBorder(Palette.accent.opacity(0.35), lineWidth: 1)
        )
    }

    private func send() {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        onAnswer(t)
        text = ""
    }
}

// MARK: - Staged item card

/// One captured memory: title, where it came from, which realm, how old.
/// Click to expand and edit the text in place; Keep sends the edits along.
struct InboxCard: View {
    let item: InboxItem
    let busy: Bool
    /// (title if changed, content if changed)
    let onKeep: (String?, String?) -> Void
    let onDrop: () -> Void

    @State private var hovering = false
    @State private var expanded = false
    @State private var title: String
    @State private var content: String

    init(item: InboxItem, busy: Bool,
         onKeep: @escaping (String?, String?) -> Void,
         onDrop: @escaping () -> Void) {
        self.item = item
        self.busy = busy
        self.onKeep = onKeep
        self.onDrop = onDrop
        _title = State(initialValue: item.title)
        _content = State(initialValue: item.content)
    }

    private var accent: Color { realmColor(item.realm) }
    private var edited: Bool { title != item.title || content != item.content }

    var body: some View {
        HStack(spacing: 0) {
            Rectangle()
                .fill(accent)
                .frame(width: 3)
            VStack(alignment: .leading, spacing: Space.s) {
                // Header: chevron · title · Keep / Drop
                HStack(alignment: .top, spacing: Space.s) {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(Palette.secondary)
                        .rotationEffect(.degrees(expanded ? 90 : 0))
                        .padding(.top, 3)
                    if expanded {
                        TextField("Title", text: $title)
                            .textFieldStyle(.roundedBorder)
                            .font(Typo.headline)
                    } else {
                        Text(item.title)
                            .font(Typo.headline)
                            .foregroundStyle(Palette.text)
                            .lineLimit(2)
                    }
                    Spacer(minLength: Space.m)
                    HStack(spacing: Space.xs) {
                        Button(edited ? "Keep edits" : "Keep") {
                            onKeep(title != item.title ? title : nil,
                                   content != item.content ? content : nil)
                        }
                        .buttonStyle(AccentButtonStyle())
                        .disabled(busy || title.count < 10 || content.count < 15)
                        .help("Put it into your memory")
                        Button("Drop", action: onDrop)
                            .buttonStyle(SoftButtonStyle())
                            .disabled(busy)
                            .help("Delete it — this can't be undone")
                    }
                }

                // Body: preview, or an editor when expanded.
                if expanded {
                    TextEditor(text: $content)
                        .font(Typo.body)
                        .foregroundStyle(Palette.text)
                        .scrollContentBackground(.hidden)
                        .padding(Space.s)
                        .frame(minHeight: 110, maxHeight: 260)
                        .background(Palette.bg, in: RoundedRectangle(cornerRadius: Radius.chip, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                                .strokeBorder(Palette.hairline, lineWidth: 1)
                        )
                    if edited {
                        Button("Undo my changes") {
                            title = item.title
                            content = item.content
                        }
                        .buttonStyle(.plain)
                        .font(Typo.caption)
                        .foregroundStyle(Palette.secondary)
                    }
                } else if !item.content.isEmpty {
                    Text(item.content)
                        .font(Typo.body)
                        .foregroundStyle(Palette.secondary)
                        .lineLimit(2)
                        .textSelection(.enabled)
                }

                // Chips: source · realm · age
                HStack(spacing: Space.s) {
                    Tag(text: item.sourceLabel, tint: Palette.secondary, icon: item.sourceSymbol)
                    Tag(text: item.realmLabel, tint: accent)
                    if let s = item.sensitivity, s != "internal", !s.isEmpty {
                        Tag(text: s, tint: Palette.warn, icon: "lock.fill")
                    }
                    Spacer()
                    Text(relativeAge(item.created_at))
                        .font(Typo.caption)
                        .foregroundStyle(Palette.secondary)
                        .monospacedDigit()
                }
            }
            .padding(Space.l)
        }
        .background(
            (hovering ? Palette.cardHover : Palette.card),
            in: RoundedRectangle(cornerRadius: Radius.card, style: .continuous)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Radius.card, style: .continuous)
                .strokeBorder(Palette.hairline, lineWidth: 1)
        )
        .clipShape(RoundedRectangle(cornerRadius: Radius.card, style: .continuous))
        .shadow(color: .black.opacity(hovering ? 0.08 : 0.04), radius: hovering ? 8 : 5, y: 2)
        .contentShape(Rectangle())
        .onTapGesture {
            withAnimation(.easeOut(duration: 0.16)) { expanded.toggle() }
        }
        .onHover { hovering = $0 }
        .animation(.easeOut(duration: 0.12), value: hovering)
    }
}

// MARK: - Sources footer

/// One quiet line per capture path: set up or not, and when it last ran.
struct SourcesLine: View {
    let sources: [InboxSource]
    let openConnect: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            ForEach(sources) { s in
                HStack(spacing: Space.xs) {
                    Circle()
                        .fill(s.last_error != nil ? Palette.warn : (s.configured ? Palette.ok : Palette.hairline))
                        .frame(width: 6, height: 6)
                    Text(line(for: s))
                        .font(Typo.caption)
                        .foregroundStyle(Palette.secondary)
                    if !s.configured, s.name == "claude-ai" {
                        Button("Set it up in Connect", action: openConnect)
                            .buttonStyle(.plain)
                            .font(Typo.caption)
                            .foregroundStyle(Palette.accent)
                    }
                }
            }
        }
    }

    private func line(for s: InboxSource) -> String {
        var parts: [String] = []
        if let err = s.last_error, !err.isEmpty {
            parts.append("last run failed — \(err)")
        } else if !s.configured {
            parts.append("not configured")
        } else if let run = s.last_run, !run.isEmpty {
            parts.append("last ran \(relativeAge(run))")
        } else {
            parts.append("ready")
        }
        if s.staged > 0 {
            parts.append(s.staged == 1 ? "1 waiting" : "\(s.staged) waiting")
        }
        return "\(s.displayName): " + parts.joined(separator: " · ")
    }
}

// MARK: - Helpers

/// "2 hours ago" from an ISO-8601 string. Python's `isoformat()` may omit the
/// timezone (naive UTC) or carry fractional seconds; try each shape.
func relativeAge(_ iso: String?) -> String {
    guard let iso, !iso.isEmpty else { return "" }
    let f = ISO8601DateFormatter()
    for candidate in [iso, iso + "Z"] {
        for opts in [[.withInternetDateTime, .withFractionalSeconds],
                     [.withInternetDateTime]] as [ISO8601DateFormatter.Options] {
            f.formatOptions = opts
            if let d = f.date(from: candidate) {
                let r = RelativeDateTimeFormatter()
                r.unitsStyle = .short
                return r.localizedString(for: d, relativeTo: Date())
            }
        }
    }
    return String(iso.prefix(10))
}
