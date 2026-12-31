import SwiftUI

/// Guides the user to connect an AI app (Claude / ChatGPT) to their local
/// Memee. The connector link + setup code come from `memee connector`; here we
/// show the steps and let the user copy them.
struct ConnectView: View {
    @EnvironmentObject var store: Store
    @State private var info = ConnectorInfo()
    @State private var adoption: [AdoptionAgent] = []

    var body: some View {
        DetailPage(
            title: "Connect an app",
            subtitle: "Your memory, everywhere you work",
            icon: "app.connected.to.app.below.fill"
        ) {
            content
        }
        .task {
            info = ConnectorInfo.load()
            adoption = (try? await store.backend.client().adoption())?.agents ?? []
        }
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: Space.l) {
            if !adoption.isEmpty {
                AdoptionPanel(agents: adoption)
            }
            Text("Give one link to the Claude or ChatGPT app and your memory follows you everywhere — phone included.")
                .font(Typo.body)
                .foregroundStyle(Palette.secondary)
                .fixedSize(horizontal: false, vertical: true)

            Card {
                VStack(alignment: .leading, spacing: Space.l) {
                    StepRow(1, "Turn on the connector",
                            "Run once in Terminal:", code: "memee connector up")
                    Divider().overlay(Palette.hairline)
                    StepRow(2, "Add it in the app",
                            "claude.ai → Settings → Connectors → Add custom connector")
                    Divider().overlay(Palette.hairline)
                    StepRow(3, "Paste the setup code when asked",
                            "It proves it's you. Never share it.")
                }
            }

            CopyField(label: "Connection link",
                      value: info.url,
                      placeholder: "Run `memee connector up` first",
                      icon: "link")
            CopyField(label: "Setup code",
                      value: info.code,
                      placeholder: "—",
                      icon: "key.fill")
        }
    }
}

/// A numbered step with an accent badge, title, detail, and optional code line.
private struct StepRow: View {
    let n: Int; let title: String; let detail: String; let code: String?
    init(_ n: Int, _ title: String, _ detail: String, code: String? = nil) {
        self.n = n; self.title = title; self.detail = detail; self.code = code
    }
    var body: some View {
        HStack(alignment: .top, spacing: Space.m) {
            Text("\(n)")
                .font(.system(size: 13, weight: .bold, design: .rounded))
                .foregroundStyle(.white)
                .frame(width: 26, height: 26)
                .background(Circle().fill(Palette.accent))
            VStack(alignment: .leading, spacing: Space.xs) {
                Text(title).font(Typo.bodyMed).foregroundStyle(Palette.text)
                Text(detail).font(Typo.body).foregroundStyle(Palette.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if let code {
                    Text(code)
                        .font(Typo.mono)
                        .foregroundStyle(Palette.accent)
                        .padding(.horizontal, Space.s)
                        .padding(.vertical, Space.xs)
                        .background(Palette.accentSoft, in: RoundedRectangle(cornerRadius: 6))
                        .textSelection(.enabled)
                }
            }
            Spacer()
        }
    }
}

/// A labelled, copyable value row (link / code) in a card.
private struct CopyField: View {
    let label: String
    let value: String
    let placeholder: String
    let icon: String
    @State private var copied = false

    var body: some View {
        Card(padding: Space.m) {
            VStack(alignment: .leading, spacing: Space.s) {
                Label(label, systemImage: icon)
                    .font(Typo.caption)
                    .foregroundStyle(Palette.secondary)
                HStack(spacing: Space.s) {
                    Text(value.isEmpty ? placeholder : value)
                        .font(Typo.mono)
                        .foregroundStyle(value.isEmpty ? Palette.secondary : Palette.text)
                        .textSelection(.enabled)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    Spacer()
                    if !value.isEmpty {
                        Button {
                            copy(value)
                            copied = true
                            DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { copied = false }
                        } label: {
                            Label(copied ? "Copied" : "Copy",
                                  systemImage: copied ? "checkmark" : "doc.on.doc")
                                .font(Typo.caption)
                        }
                        .buttonStyle(SoftButtonStyle())
                    }
                }
            }
        }
    }

    private func copy(_ s: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(s, forType: .string)
    }
}

/// Reads the connector URL + owner code the CLI wrote under ~/.memee.
struct ConnectorInfo {
    var url = ""
    var code = ""

    static func load() -> ConnectorInfo {
        var info = ConnectorInfo()
        let home = NSHomeDirectory()
        if let secret = try? String(contentsOfFile: home + "/.memee/serve-path-secret", encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines), !secret.isEmpty {
            // Best-effort: the funnel host isn't stored, so show the path shape.
            info.url = "https://<your-tailnet-host>/\(secret)/mcp"
        }
        if let code = try? String(contentsOfFile: home + "/.memee/oauth-owner-code", encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines) {
            info.code = code
        }
        return info
    }
}

/// The adoption flywheel: per-agent, how much each agent actually USES the
/// shared memory (briefs + searches read, how many were used, records written).
/// The number that matters isn't how much is stored — it's how much is used.
private struct AdoptionPanel: View {
    let agents: [AdoptionAgent]

    private var maxActivity: Int {
        max(agents.map(\.activity).max() ?? 0, 1)
    }

    var body: some View {
        Card {
            VStack(alignment: .leading, spacing: Space.m) {
                HStack(spacing: Space.s) {
                    Image(systemName: "arrow.triangle.2.circlepath")
                        .foregroundStyle(Palette.accent)
                    Text("How your agents use the memory")
                        .font(Typo.headline).foregroundStyle(Palette.text)
                    Spacer()
                    Text("last 30d").font(Typo.caption).foregroundStyle(Palette.secondary)
                }
                ForEach(agents) { a in
                    AdoptionRow(agent: a, fraction: Double(a.activity) / Double(maxActivity))
                }
                Text("Reads = briefings + searches an agent pulled. Used = search results it acted on. Records = what it wrote back for the others.")
                    .font(Typo.caption).foregroundStyle(Palette.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

private struct AdoptionRow: View {
    let agent: AdoptionAgent
    let fraction: Double

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            HStack(spacing: Space.s) {
                Text(agent.agent)
                    .font(Typo.bodyMed).foregroundStyle(Palette.text)
                    .lineLimit(1)
                Spacer()
                Text("\(agent.reads) reads · \(agent.acceptancePct) used · \(agent.records) recorded")
                    .font(Typo.caption).foregroundStyle(Palette.secondary)
                    .monospacedDigit()
            }
            ZStack(alignment: .leading) {
                Capsule().fill(Palette.hairline).frame(height: 6)
                GeometryReader { geo in
                    Capsule().fill(agent.activity > 0 ? Palette.accent : Palette.hairline)
                        .frame(width: max(4, geo.size.width * fraction), height: 6)
                }
                .frame(height: 6)
            }
        }
    }
}
