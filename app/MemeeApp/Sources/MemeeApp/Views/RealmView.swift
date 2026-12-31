import SwiftUI

struct RealmView: View {
    @EnvironmentObject var store: Store
    let realm: Realm
    @State private var showAdd = false

    var body: some View {
        DetailPage(
            title: realm.display,
            subtitle: subtitle,
            dot: realm.color
        ) {
            HStack(spacing: Space.s) {
                IconButton(systemName: "arrow.clockwise", help: "Refresh") {
                    Task { await store.reloadAll() }
                }
                IconButton(systemName: "plus", help: "Add a memory") {
                    showAdd = true
                }
            }
        } content: {
            if store.memories.isEmpty {
                EmptyStateView(
                    icon: realm.symbol,
                    title: "Nothing here yet",
                    message: "Memories your agents record in the \(realm.display.lowercased()) realm will show up here.",
                    actionTitle: "Add a memory",
                    action: { showAdd = true }
                )
                .frame(minHeight: 320)
            } else {
                LazyVStack(spacing: Space.m) {
                    ForEach(store.memories) { m in
                        MemoryCard(memory: m, realm: realm) {
                            Task { await store.forget(m.id) }
                        }
                    }
                }
            }
        }
        .sheet(isPresented: $showAdd) { AddMemorySheet(realm: realm) }
    }

    private var subtitle: String {
        let n = store.memories.count
        return n == 0 ? "No memories" : "\(n) \(n == 1 ? "memory" : "memories")"
    }
}

// MARK: - Memory card

struct MemoryCard: View {
    let memory: MemoryItem
    let realm: Realm
    let onForget: () -> Void
    @State private var hovering = false
    @State private var expanded = false

    private var accent: Color { realmColor(memory.realm) }

    /// Whether there's more content than the collapsed 2-line preview shows.
    private var hasMore: Bool {
        (memory.content?.count ?? 0) > 140
    }

    var body: some View {
        HStack(spacing: 0) {
            Rectangle()
                .fill(accent)
                .frame(width: 3)
            VStack(alignment: .leading, spacing: Space.s) {
                HStack(alignment: .top, spacing: Space.s) {
                    if hasMore {
                        Image(systemName: "chevron.right")
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(Palette.secondary)
                            .rotationEffect(.degrees(expanded ? 90 : 0))
                            .padding(.top, 3)
                    }
                    Text(memory.title)
                        .font(Typo.headline)
                        .foregroundStyle(Palette.text)
                        .lineLimit(expanded ? nil : 2)
                    Spacer()
                    if hovering {
                        Button(action: onForget) {
                            Image(systemName: "trash")
                                .font(.system(size: 12, weight: .medium))
                                .foregroundStyle(Palette.secondary)
                        }
                        .buttonStyle(.plain)
                        .help("Forget this memory")
                    }
                }
                if let c = memory.content, !c.isEmpty {
                    Text(c)
                        .font(Typo.body)
                        .foregroundStyle(Palette.secondary)
                        .lineLimit(expanded ? nil : 2)
                        .lineSpacing(expanded ? 3 : 1)
                        .textSelection(.enabled)
                }
                HStack(spacing: Space.s) {
                    if let mat = memory.maturity, !mat.isEmpty {
                        Tag(text: memory.maturityPlain.isEmpty ? mat : memory.maturityPlain,
                            tint: Palette.secondary)
                    }
                    Tag(text: memory.realmLabel, tint: accent)
                    if let s = memory.sensitivity, s != "internal", !s.isEmpty {
                        Tag(text: s, tint: Palette.warn, icon: "lock.fill")
                    }
                    // A memory the quality pass flagged: amber, lifted to the
                    // front, so "needs a look" reads at a glance.
                    if (memory.tags ?? []).contains("needs-review") {
                        Tag(text: "needs review", tint: Palette.warn,
                            icon: "exclamationmark.triangle.fill")
                    }
                    ForEach((memory.tags ?? []).filter { $0 != "needs-review" },
                            id: \.self) { Tag(text: $0, tint: accent) }
                    Spacer()
                    if let conf = memory.confidence_score {
                        ConfidenceMeter(value: conf, tint: accent)
                    }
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
            guard hasMore else { return }
            withAnimation(.easeOut(duration: 0.16)) { expanded.toggle() }
        }
        .onHover { hovering = $0 }
        .animation(.easeOut(duration: 0.12), value: hovering)
    }
}

/// A compact confidence indicator: a short filled track + percentage.
struct ConfidenceMeter: View {
    let value: Double
    var tint: Color = Palette.accent

    var body: some View {
        HStack(spacing: Space.xs) {
            ZStack(alignment: .leading) {
                Capsule().fill(Palette.hairline).frame(width: 36, height: 5)
                Capsule().fill(tint).frame(width: max(3, 36 * value), height: 5)
            }
            Text("\(Int((value * 100).rounded()))%")
                .font(.system(size: 10.5, weight: .semibold, design: .rounded))
                .foregroundStyle(Palette.secondary)
                .monospacedDigit()
        }
        .help("Confidence")
    }
}

// MARK: - Add memory sheet

struct AddMemorySheet: View {
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    let realm: Realm
    @State private var title = ""
    @State private var content = ""
    @State private var tags = ""

    var body: some View {
        VStack(alignment: .leading, spacing: Space.l) {
            HStack(spacing: Space.s) {
                RealmDot(color: realm.color, size: 11)
                Text("Add a memory").font(Typo.headline).foregroundStyle(Palette.text)
                Spacer()
                Text(realm.display).font(Typo.caption).foregroundStyle(Palette.secondary)
            }

            VStack(alignment: .leading, spacing: Space.s) {
                fieldLabel("Title")
                TextField("What did you learn?", text: $title)
                    .textFieldStyle(.roundedBorder)
                fieldLabel("Content")
                TextField("Add the WHY and WHEN…", text: $content, axis: .vertical)
                    .textFieldStyle(.roundedBorder)
                    .lineLimit(3...6)
                fieldLabel("Tags")
                TextField("comma, separated", text: $tags)
                    .textFieldStyle(.roundedBorder)
            }

            HStack {
                if title.count < 10 {
                    Text("Title needs at least 10 characters")
                        .font(Typo.caption).foregroundStyle(Palette.secondary)
                }
                Spacer()
                Button("Cancel") { dismiss() }
                    .buttonStyle(SoftButtonStyle())
                Button("Save") { save() }
                    .buttonStyle(AccentButtonStyle())
                    .disabled(title.count < 10)
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(Space.xl)
        .frame(width: 440)
        .background(Palette.card)
    }

    private func fieldLabel(_ s: String) -> some View {
        Text(s).font(Typo.caption).foregroundStyle(Palette.secondary)
    }

    private func save() {
        let tagList = tags.split(separator: ",").map {
            $0.trimmingCharacters(in: .whitespaces)
        }.filter { !$0.isEmpty }
        Task {
            try? await store.backend.client().recordMemory(
                type: "pattern", title: title,
                content: content.isEmpty ? title : content, tags: tagList)
            await store.reloadAll()
            dismiss()
        }
    }
}
