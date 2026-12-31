import SwiftUI

struct ContentView: View {
    @EnvironmentObject var store: Store

    var body: some View {
        NavigationSplitView {
            Sidebar()
                .navigationSplitViewColumnWidth(min: 232, ideal: 248, max: 300)
        } detail: {
            Detail()
                .background(Palette.bg)
        }
        .background(Palette.bg)
        .overlay(alignment: .bottom) {
            if let err = store.errorText {
                Label(err, systemImage: "exclamationmark.triangle.fill")
                    .font(Typo.caption)
                    .foregroundStyle(Palette.warn)
                    .padding(.horizontal, Space.m)
                    .padding(.vertical, Space.s)
                    .background(Palette.card, in: Capsule())
                    .overlay(Capsule().strokeBorder(Palette.hairline, lineWidth: 1))
                    .shadow(color: .black.opacity(0.08), radius: 6, y: 2)
                    .padding(.bottom, Space.l)
            }
        }
    }
}

// MARK: - Sidebar

struct Sidebar: View {
    @EnvironmentObject var store: Store
    @ObservedObject private var inbox = InboxModel.shared

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Brand header.
            BrandMark(size: 18)
                .padding(.horizontal, Space.l)
                .padding(.top, Space.l)
                .padding(.bottom, Space.m)

            ScrollView {
                VStack(alignment: .leading, spacing: Space.l) {
                    group(title: "Today") {
                        SidebarRow(item: .inbox, title: "Inbox",
                                   icon: "tray", count: inbox.count,
                                   badgeTint: Palette.accent)
                    }
                    group(title: "Memory") {
                        ForEach(Realm.allCases) { realm in
                            SidebarRow(
                                item: .realm(realm),
                                title: realm.display,
                                dot: realm.color,
                                count: count(realm)
                            )
                        }
                    }
                    if !store.projects.isEmpty {
                        group(title: "Projects") {
                            ForEach(store.projects) { project in
                                SidebarRow(
                                    item: .project(id: project.id, name: project.name),
                                    title: project.name,
                                    icon: "folder",
                                    count: project.memories
                                )
                            }
                        }
                    }
                    group(title: "You") {
                        SidebarRow(item: .profile, title: "About you",
                                   icon: "person.text.rectangle", count: store.profile.count)
                        SidebarRow(item: .timeline, title: "Timeline",
                                   icon: "clock", count: store.episodes.count)
                    }
                    group(title: "Setup") {
                        SidebarRow(item: .connect, title: "Connect an app",
                                   icon: "app.connected.to.app.below.fill")
                        SidebarRow(item: .importHistory, title: "Import history",
                                   icon: "square.and.arrow.down")
                    }
                }
                .padding(.horizontal, Space.m)
                .padding(.bottom, Space.l)
            }

            Divider().overlay(Palette.hairline)

            // Status row.
            HStack(spacing: Space.s) {
                Circle()
                    .fill(store.backend.running ? Palette.ok : Palette.warn)
                    .frame(width: 8, height: 8)
                Text(store.backend.running ? "Memee is on" : "Starting…")
                    .font(Typo.caption)
                    .foregroundStyle(Palette.secondary)
                Spacer()
                Text(store.summary.edition.capitalized)
                    .font(Typo.caption)
                    .foregroundStyle(Palette.secondary)
            }
            .padding(.horizontal, Space.l)
            .padding(.vertical, Space.m)
        }
        .background(Palette.bg)
        // The unread badge: refresh whenever the store finishes a reload, so a
        // keep/drop elsewhere (or a fresh sync) shows up in the sidebar count.
        .task { await inbox.refresh(client: store.backend.client()) }
        .onChange(of: store.loading) { _, loading in
            if !loading { Task { await inbox.refresh(client: store.backend.client()) } }
        }
    }

    @ViewBuilder
    private func group<Content: View>(title: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            SectionHeader(title: title)
                .padding(.horizontal, Space.s)
                .padding(.bottom, 2)
            content()
        }
    }

    private func count(_ realm: Realm) -> Int {
        switch realm {
        case .professional: return store.summary.professional
        case .personal:     return store.summary.personal
        case .project:      return store.summary.project
        }
    }
}

/// A single selectable sidebar row: realm rows carry a `RealmDot`, others an
/// SF Symbol. Selected rows highlight with the accent tint.
struct SidebarRow: View {
    @EnvironmentObject var store: Store
    @State private var hovering = false

    let item: SidebarItem
    let title: String
    var icon: String? = nil
    var dot: Color? = nil
    var count: Int? = nil
    /// Tint for the count pill when *not* selected (the Inbox uses the accent
    /// so a non-zero count reads as "new", not as a plain tally).
    var badgeTint: Color? = nil

    private var selected: Bool { store.selection == item }

    var body: some View {
        Button {
            store.select(item)
        } label: {
            HStack(spacing: Space.s) {
                if let dot {
                    RealmDot(color: dot, size: 9)
                        .frame(width: 18)
                } else if let icon {
                    Image(systemName: icon)
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(selected ? Palette.accent : Palette.secondary)
                        .frame(width: 18)
                }
                Text(title)
                    .font(selected ? Typo.bodyMed : Typo.body)
                    .foregroundStyle(selected ? Palette.accent : Palette.text)
                Spacer()
                if let count, count > 0 {
                    PillCount(value: count,
                              tint: selected ? Palette.accent : (badgeTint ?? Palette.secondary))
                }
            }
            .padding(.horizontal, Space.s)
            .padding(.vertical, 7)
            .background(
                RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                    .fill(selected ? Palette.accentSoft
                          : (hovering ? Palette.cardHover : .clear))
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

// MARK: - Detail router

struct Detail: View {
    @EnvironmentObject var store: Store

    var body: some View {
        switch store.selection {
        case .inbox:            InboxView()
        case .realm(let r):     RealmView(realm: r)
        case .project(let id, let name):
            ProjectView(projectID: id, projectName: name)
        case .profile:          ProfileView()
        case .timeline:         TimelineView()
        case .connect:          ConnectView()
        case .importHistory:    ImportView()
        }
    }
}
