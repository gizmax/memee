import SwiftUI
import UniformTypeIdentifiers

/// Import historical memory from an agent export. Flow mirrors the CLI:
/// pick a source + file → Preview (dry-run, counts only) → Import (staged) →
/// review under the realms. Answers "can I import JSON?": yes — the file picker
/// accepts .json (ChatGPT/Claude exports) and folders (generic).
struct ImportView: View {
    @EnvironmentObject var store: Store

    @State private var source = "chatgpt"
    @State private var path = ""
    @State private var summary: ImportSummary?
    @State private var busy = false
    @State private var error: String?
    @State private var committed = false

    var body: some View {
        DetailPage(
            title: "Import history",
            subtitle: "Bring your past conversations in",
            icon: "square.and.arrow.down"
        ) {
            content
        }
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: Space.l) {
            Text("Bring what you already have in ChatGPT, Claude, or Claude Code into Memee. Nothing goes live until you review it.")
                .font(Typo.body)
                .foregroundStyle(Palette.secondary)
                .fixedSize(horizontal: false, vertical: true)

            Card {
                VStack(alignment: .leading, spacing: Space.m) {
                    Text("Source").font(Typo.caption).foregroundStyle(Palette.secondary)
                    Picker("From", selection: $source) {
                        Text("ChatGPT export").tag("chatgpt")
                        Text("Claude export").tag("claude")
                        Text("Claude Code").tag("claude-code")
                        Text("Folder of notes").tag("generic")
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .onChange(of: source) { _, _ in summary = nil; committed = false; error = nil }

                    if source != "claude-code" {
                        HStack(spacing: Space.s) {
                            TextField(source == "generic" ? "Pick a folder…" : "Pick the export folder…",
                                      text: $path)
                                .textFieldStyle(.roundedBorder)
                            Button("Choose…") { pickFile() }
                                .buttonStyle(SoftButtonStyle())
                        }
                    }

                    HStack(alignment: .top, spacing: Space.s) {
                        Image(systemName: "info.circle")
                            .font(.system(size: 12))
                            .foregroundStyle(Palette.secondary)
                        Text(hint).font(Typo.caption).foregroundStyle(Palette.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }

            HStack(spacing: Space.s) {
                Button {
                    Task { await run(commit: false) }
                } label: { Label("Preview", systemImage: "eye") }
                    .buttonStyle(SoftButtonStyle())
                    .disabled(busy || (source != "claude-code" && path.isEmpty))

                Button {
                    Task { await run(commit: true) }
                } label: { Label("Import for review", systemImage: "square.and.arrow.down") }
                    .buttonStyle(AccentButtonStyle())
                    .disabled(busy || summary == nil)

                if busy { ProgressView().controlSize(.small) }
                Spacer()
            }

            if let s = summary {
                ResultCard(summary: s, committed: committed)
            }
            if let e = error {
                Label(e, systemImage: "exclamationmark.triangle.fill")
                    .font(Typo.body).foregroundStyle(Palette.warn)
            }
        }
    }

    private var hint: String {
        switch source {
        case "chatgpt":
            return "ChatGPT → Settings → Data controls → Export data. Unzip, then choose the whole folder (it may hold conversations-000.json … shards) or a single conversations.json."
        case "claude":
            return "claude.ai → Settings → Privacy → Export data. Unzip, then choose the folder or conversations.json."
        case "claude-code":
            return "Reads your Claude Code transcripts from ~/.claude automatically — no file needed."
        default:
            return "Choose a folder of .md / .txt / .json notes."
        }
    }

    private func run(commit: Bool) async {
        busy = true; error = nil
        defer { busy = false }
        do {
            let s = try await store.backend.client().runImport(
                source: source, path: path, commit: commit, active: false)
            summary = s
            committed = commit
            if commit { await store.reloadAll() }
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func pickFile() {
        let panel = NSOpenPanel()
        // Exports can be a single conversations.json OR a folder of sharded
        // conversations-NNN.json — so allow both a file and a directory.
        panel.canChooseFiles = source != "generic"
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.message = source == "generic"
            ? "Choose a folder of notes"
            : "Choose the unzipped export folder, or a conversations.json"
        if source == "chatgpt" || source == "claude" {
            panel.allowedContentTypes = [.json, .folder]
        }
        if panel.runModal() == .OK, let url = panel.url {
            path = url.path
            summary = nil; committed = false
        }
    }
}

private struct ResultCard: View {
    let summary: ImportSummary
    let committed: Bool

    var body: some View {
        Card {
            VStack(alignment: .leading, spacing: Space.m) {
                HStack(spacing: Space.s) {
                    Image(systemName: committed ? "tray.and.arrow.down.fill" : "eye")
                        .foregroundStyle(committed ? Palette.ok : Palette.accent)
                    Text(committed ? "Imported — staged for review" : "Preview")
                        .font(Typo.headline).foregroundStyle(Palette.text)
                }
                HStack(spacing: Space.s) {
                    StatTile(value: "\(summary.lessons)", label: "Lessons", tint: Palette.professional)
                    StatTile(value: "\(summary.episodes)", label: "Episodes", tint: Palette.project)
                    StatTile(value: "\(summary.profile_facts)", label: "About you", tint: Palette.personal)
                }
                Text("\(summary.conversations) conversations · \(summary.skipped_noise) skipped · \(summary.deduped) already known")
                    .font(Typo.caption).foregroundStyle(Palette.secondary)
                if committed {
                    calloutText("Staged and invisible until you approve it. Review it under the realms in the sidebar; roll the whole import back any time.")
                } else if summary.lessons + summary.episodes + summary.profile_facts > 0 {
                    calloutText("Nothing written yet. Click “Import for review” to bring these in.")
                }
                if !summary.notes.isEmpty {
                    VStack(alignment: .leading, spacing: Space.xs) {
                        ForEach(summary.notes, id: \.self) {
                            Text($0).font(Typo.caption).foregroundStyle(Palette.secondary)
                        }
                    }
                }
            }
        }
    }

    private func calloutText(_ s: String) -> some View {
        Text(s)
            .font(Typo.caption)
            .foregroundStyle(Palette.secondary)
            .fixedSize(horizontal: false, vertical: true)
            .padding(Space.s)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Palette.bg, in: RoundedRectangle(cornerRadius: Radius.chip))
    }
}
