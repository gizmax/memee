import SwiftUI

struct TimelineView: View {
    @EnvironmentObject var store: Store

    var body: some View {
        DetailPage(
            title: "Timeline",
            subtitle: subtitle,
            icon: "clock",
            accent: Palette.project
        ) {
            IconButton(systemName: "arrow.clockwise", help: "Refresh") {
                Task { await store.reloadAll() }
            }
        } content: {
            if store.episodes.isEmpty {
                EmptyStateView(
                    icon: "clock",
                    title: "No activity yet",
                    message: "Episodes — what you worked on and when — appear here as your agents record them."
                )
                .frame(minHeight: 320)
            } else {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(store.episodes.enumerated()), id: \.element.id) { idx, ep in
                        EpisodeRow(episode: ep, isLast: idx == store.episodes.count - 1)
                    }
                }
            }
        }
    }

    private var subtitle: String {
        let n = store.episodes.count
        return n == 0 ? "No episodes" : "\(n) \(n == 1 ? "episode" : "episodes")"
    }
}

/// A timeline entry with a connective rail dot on the left.
struct EpisodeRow: View {
    let episode: Episode
    let isLast: Bool

    private var accent: Color { realmColor(episode.realm) }

    var body: some View {
        HStack(alignment: .top, spacing: Space.m) {
            // Rail.
            VStack(spacing: 0) {
                RealmDot(color: accent, size: 11)
                    .padding(.top, 6)
                if !isLast {
                    Rectangle()
                        .fill(Palette.hairline)
                        .frame(width: 1.5)
                        .frame(maxHeight: .infinity)
                }
            }
            .frame(width: 12)

            Card(padding: Space.m) {
                VStack(alignment: .leading, spacing: Space.s) {
                    HStack(alignment: .top) {
                        Text(episode.title).font(Typo.headline).foregroundStyle(Palette.text)
                        Spacer()
                        if let when = episode.occurred_at {
                            Text(shortDate(when))
                                .font(Typo.caption)
                                .foregroundStyle(Palette.secondary)
                                .monospacedDigit()
                        }
                    }
                    if let s = episode.summary, !s.isEmpty {
                        Text(s).font(Typo.body).foregroundStyle(Palette.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    HStack(spacing: Space.s) {
                        if let r = episode.realm, !r.isEmpty { Tag(text: r.capitalized, tint: accent) }
                        if let p = episode.project, !p.isEmpty { Tag(text: p, tint: Palette.accent, icon: "folder") }
                        if let o = episode.outcome, !o.isEmpty { Tag(text: o, tint: Palette.ok, icon: "checkmark") }
                    }
                }
            }
            .padding(.bottom, Space.m)
        }
    }

    private func shortDate(_ iso: String) -> String { String(iso.prefix(10)) }
}
