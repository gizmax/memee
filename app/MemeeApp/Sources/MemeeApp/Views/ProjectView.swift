import SwiftUI

/// One project's memories — the knowledge linked to it via ProjectMemory.
/// Mirrors `RealmView`'s card layout so a project reads like a realm bucket,
/// only scoped to a single project instead of a realm.
struct ProjectView: View {
    @EnvironmentObject var store: Store
    let projectID: String
    let projectName: String

    private var project: Project? { store.selectedProject }
    private var accent: Color { Palette.project }

    var body: some View {
        DetailPage(
            title: projectName,
            subtitle: subtitle,
            icon: "folder.fill",
            accent: accent
        ) {
            IconButton(systemName: "arrow.clockwise", help: "Refresh") {
                Task { await store.reloadAll() }
            }
        } content: {
            if let stack = project?.stack, !stack.isEmpty {
                stackRow(stack)
            }
            if store.projectMemories.isEmpty {
                EmptyStateView(
                    icon: "folder",
                    title: "No memories linked yet",
                    message: "Memories your agents record while working on \(projectName) will collect here."
                )
                .frame(minHeight: 300)
            } else {
                LazyVStack(spacing: Space.m) {
                    ForEach(store.projectMemories) { m in
                        MemoryCard(memory: m, realm: .project) {
                            Task {
                                await store.forget(m.id)
                                try? await store.loadSelection()
                            }
                        }
                    }
                }
            }
        }
    }

    // The project's tech stack as a row of chips — surfaces "what this is".
    private func stackRow(_ stack: [String]) -> some View {
        HStack(spacing: Space.s) {
            ForEach(stack, id: \.self) { Tag(text: $0, tint: accent) }
            Spacer()
        }
        .padding(.bottom, Space.s)
    }

    private var subtitle: String {
        let n = store.projectMemories.count
        return n == 0 ? "No memories" : "\(n) \(n == 1 ? "memory" : "memories")"
    }
}
