import SwiftUI

struct ProfileView: View {
    @EnvironmentObject var store: Store
    @State private var showAdd = false

    var body: some View {
        DetailPage(
            title: "About you",
            subtitle: subtitle,
            icon: "person.text.rectangle",
            accent: Palette.personal
        ) {
            IconButton(systemName: "plus", help: "Add a fact") { showAdd = true }
        } content: {
            VStack(alignment: .leading, spacing: Space.m) {
                Card {
                    HStack(alignment: .top, spacing: Space.s) {
                        Image(systemName: "hand.raised.fill")
                            .font(.system(size: 13))
                            .foregroundStyle(Palette.personal)
                        Text("What Memee remembers about you. This is your personal realm — kept private, and shared with your agents only if you pin a fact.")
                            .font(Typo.body)
                            .foregroundStyle(Palette.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }

                if store.profile.isEmpty {
                    EmptyStateView(
                        icon: "person.text.rectangle",
                        title: "Tell Memee about you",
                        message: "Add facts like your name, timezone, or how you like answers. Pinned facts are shared with every agent.",
                        actionTitle: "Add a fact",
                        action: { showAdd = true }
                    )
                    .frame(minHeight: 240)
                } else {
                    ForEach(store.profile) { fact in
                        FactCard(fact: fact) {
                            Task { await store.removeFact(fact.topic) }
                        }
                    }
                }
            }
        }
        .sheet(isPresented: $showAdd) { AddFactSheet() }
    }

    private var subtitle: String {
        let n = store.profile.count
        return n == 0 ? "Nothing yet" : "\(n) \(n == 1 ? "fact" : "facts")"
    }
}

struct FactCard: View {
    let fact: ProfileFact
    let onRemove: () -> Void
    @State private var hovering = false

    var body: some View {
        Card(padding: Space.m) {
            HStack(alignment: .top, spacing: Space.m) {
                Image(systemName: fact.pinned ? "pin.fill" : "circle.dashed")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(fact.pinned ? Palette.personal : Palette.secondary)
                    .frame(width: 16)
                VStack(alignment: .leading, spacing: 2) {
                    Text(fact.topic).font(Typo.bodyMed).foregroundStyle(Palette.text)
                    Text(fact.content).font(Typo.body).foregroundStyle(Palette.secondary)
                }
                Spacer()
                if fact.pinned {
                    Tag(text: "Shared", tint: Palette.personal)
                }
                if hovering {
                    Button(action: onRemove) {
                        Image(systemName: "trash")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(Palette.secondary)
                    }
                    .buttonStyle(.plain)
                    .help("Forget this fact")
                }
            }
        }
        .onHover { hovering = $0 }
    }
}

struct AddFactSheet: View {
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    @State private var topic = ""
    @State private var content = ""
    @State private var pinned = true

    var body: some View {
        VStack(alignment: .leading, spacing: Space.l) {
            Text("Tell Memee about you").font(Typo.headline).foregroundStyle(Palette.text)

            VStack(alignment: .leading, spacing: Space.s) {
                Text("Topic").font(Typo.caption).foregroundStyle(Palette.secondary)
                TextField("e.g. name, timezone", text: $topic)
                    .textFieldStyle(.roundedBorder)
                Text("Value").font(Typo.caption).foregroundStyle(Palette.secondary)
                TextField("The detail to remember", text: $content)
                    .textFieldStyle(.roundedBorder)
            }

            Toggle(isOn: $pinned) {
                Text("Pin — always share with agents")
                    .font(Typo.body).foregroundStyle(Palette.text)
            }
            .toggleStyle(.switch)
            .tint(Palette.personal)

            HStack {
                Spacer()
                Button("Cancel") { dismiss() }
                    .buttonStyle(SoftButtonStyle())
                Button("Save") {
                    Task {
                        await store.addFact(topic: topic, content: content, pinned: pinned)
                        dismiss()
                    }
                }
                .buttonStyle(AccentButtonStyle())
                .disabled(topic.isEmpty || content.isEmpty)
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(Space.xl)
        .frame(width: 420)
        .background(Palette.card)
    }
}
