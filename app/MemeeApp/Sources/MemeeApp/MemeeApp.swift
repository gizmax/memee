import AppKit
import SwiftUI

/// Unbundled SwiftPM executables launch without a Dock presence and their
/// windows don't come forward. Force a normal app so the window shows and
/// activates, while still offering the menubar item.
final class AppDelegate: NSObject, NSApplicationDelegate {
    /// "Send to Memee" — the macOS Services entry point (see Info.plist
    /// `NSServices` + `Services/ServicesProvider.swift`). Kept alive here
    /// because `NSApp.servicesProvider` is an unretained reference. Created
    /// on the main actor in `applicationDidFinishLaunching`, not as a stored
    /// default (the delegate class itself is not actor-isolated).
    private var servicesProvider: ServicesProvider?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)

        // Zero-friction capture: register the Services provider and tell the
        // Services menu to re-read our Info.plist entry now, not on next login.
        let provider = ServicesProvider()
        servicesProvider = provider
        NSApp.servicesProvider = provider
        NSUpdateDynamicServices()
        CaptureService.shared.startTrackingFrontmostApp()
    }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag { NSApp.windows.first?.makeKeyAndOrderFront(nil) }
        NSApp.activate(ignoringOtherApps: true)
        return true
    }
}

@main
struct MemeeApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @StateObject private var backend = Backend()
    @StateObject private var store: Store

    init() {
        let be = Backend()
        _backend = StateObject(wrappedValue: be)
        _store = StateObject(wrappedValue: Store(backend: be))
    }

    var body: some Scene {
        // A singleton `Window` (not `WindowGroup`): there is exactly one main
        // window, created at launch and reopened by "Open Memee". With
        // `WindowGroup`, `openWindow(id:)` could spawn duplicates or fail to
        // reopen a closed window; `Window` guarantees the one instance the
        // menubar always brings forward.
        Window("Memee", id: "Memee") {
            ContentView()
                .environmentObject(store)
                .frame(minWidth: 820, minHeight: 520)
                .task { await store.start() }
                // memee://record?text=…&title=…&realm=…&tags=… — what
                // Shortcuts / Raycast / Alfred call. Handled off-window;
                // the capture only shows a HUD or a notification.
                .onOpenURL { url in CaptureService.shared.handle(url: url) }
        }
        .windowStyle(.titleBar)
        .windowToolbarStyle(.unified)
        .defaultSize(width: 940, height: 620)

        MenuBarExtra("Memee", systemImage: "brain") {
            MenuBarContent()
                .environmentObject(store)
        }
        .menuBarExtraStyle(.window)
    }
}

// MARK: - Menubar popover

/// A designed status popover, not a plain menu. Shows what Memee knows this
/// week, realm balance, and the quick actions — with the window as the place
/// for real management.
struct MenuBarContent: View {
    @EnvironmentObject var store: Store
    @Environment(\.openWindow) private var openWindow

    private var hasOverview: Bool {
        store.summary.total > 0 || !store.profile.isEmpty || !store.episodes.isEmpty
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            header

            if hasOverview {
                overview
                realmChips
            } else {
                idleNote
            }

            if showConnected {
                Divider().overlay(Palette.hairline)
                connectedSection
            }

            Divider().overlay(Palette.hairline)

            actions
        }
        .padding(Space.l)
        .frame(width: 320)
        .background(Palette.card)
        .task { await store.reloadClients() }
    }

    // "Connected": a compact dashboard of which agents/tools Memee is wired
    // into. Filled green dot = configured; hollow grey = detected but not yet
    // wired. Undetected tools are omitted — earned silence.
    private var detectedClients: [ClientTool] {
        store.clients.clients
            .filter { $0.detected }
            .sorted {
                ($0.configured ? 0 : 1, $0.name.lowercased())
                    < ($1.configured ? 0 : 1, $1.name.lowercased())
            }
    }

    private var showConnected: Bool {
        !detectedClients.isEmpty || (store.clients.connector?.installed ?? false)
    }

    private var connectedSection: some View {
        VStack(alignment: .leading, spacing: Space.s) {
            SectionHeader(title: "Connected")
            VStack(alignment: .leading, spacing: 6) {
                ForEach(detectedClients) { c in
                    clientRow(name: c.name, on: c.configured)
                }
                if let conn = store.clients.connector, conn.installed {
                    clientRow(name: "Connector · Claude · ChatGPT", on: conn.live)
                }
            }
        }
    }

    private func clientRow(name: String, on: Bool) -> some View {
        HStack(spacing: Space.s) {
            statusDot(on: on)
            Text(name)
                .font(Typo.caption)
                .foregroundStyle(on ? Palette.text : Palette.secondary)
                .lineLimit(1)
            Spacer()
        }
    }

    @ViewBuilder
    private func statusDot(on: Bool) -> some View {
        if on {
            Circle().fill(Palette.ok).frame(width: 7, height: 7)
        } else {
            Circle()
                .strokeBorder(Palette.secondary.opacity(0.5), lineWidth: 1)
                .frame(width: 7, height: 7)
        }
    }

    // Header: brand + live status.
    private var header: some View {
        HStack {
            BrandMark(size: 16)
            Spacer()
            StatusPill(running: store.backend.running, edition: store.summary.edition)
        }
    }

    // "This week"/overview — three honest counts from the store.
    private var overview: some View {
        VStack(alignment: .leading, spacing: Space.s) {
            SectionHeader(title: "Overview")
            HStack(spacing: Space.s) {
                StatTile(value: "\(store.summary.total)", label: "Memories",
                         tint: Palette.accent)
                StatTile(value: "\(store.profile.count)", label: "About you",
                         tint: Palette.personal)
                StatTile(value: "\(store.episodes.count)", label: "Activity",
                         tint: Palette.project)
            }
        }
    }

    // Realm balance chips.
    private var realmChips: some View {
        HStack(spacing: Space.s) {
            ForEach(Realm.allCases) { realm in
                HStack(spacing: Space.xs) {
                    RealmDot(color: realm.color, size: 7)
                    Text(realm.display).font(.system(size: 11, weight: .medium))
                        .foregroundStyle(Palette.text)
                    Text("\(count(realm))")
                        .font(.system(size: 11, weight: .semibold, design: .rounded))
                        .foregroundStyle(Palette.secondary)
                        .monospacedDigit()
                }
                .padding(.horizontal, Space.s)
                .padding(.vertical, 5)
                .background(realm.color.opacity(0.10), in: Capsule())
            }
        }
    }

    private var idleNote: some View {
        Text("Nothing recorded yet. Connect an app or import your history to start Memee's memory.")
            .font(Typo.body)
            .foregroundStyle(Palette.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }

    // Quick actions.
    private var actions: some View {
        VStack(spacing: Space.s) {
            Button { openMainWindow() } label: {
                Label("Open Memee", systemImage: "macwindow")
            }
            .buttonStyle(AccentButtonStyle(fullWidth: true))

            HStack(spacing: Space.s) {
                Button { openMainWindow(.connect) } label: {
                    Label("Connect", systemImage: "app.connected.to.app.below.fill")
                }
                .buttonStyle(SoftButtonStyle(fullWidth: true))
                Button { openMainWindow(.importHistory) } label: {
                    Label("Import", systemImage: "square.and.arrow.down")
                }
                .buttonStyle(SoftButtonStyle(fullWidth: true))
            }

            HStack {
                Button { Task { await store.reloadAll() } } label: {
                    Label("Refresh", systemImage: "arrow.clockwise")
                        .font(Typo.caption)
                        .foregroundStyle(Palette.secondary)
                }
                .buttonStyle(.plain)
                Spacer()
                Button { NSApp.terminate(nil) } label: {
                    Label("Quit", systemImage: "power")
                        .font(Typo.caption)
                        .foregroundStyle(Palette.secondary)
                }
                .buttonStyle(.plain)
            }
            .padding(.top, Space.xs)
        }
    }

    private func count(_ realm: Realm) -> Int {
        switch realm {
        case .professional: return store.summary.professional
        case .personal:     return store.summary.personal
        case .project:      return store.summary.project
        }
    }

    /// The real main window (titled, can become main) — never the menubar
    /// popover, which is a non-activating `NSPanel`.
    private func mainWindow() -> NSWindow? {
        NSApp.windows.first { win in
            win.canBecomeMain
                && win.styleMask.contains(.titled)
                && !win.isKind(of: NSPanel.self)
        }
    }

    private func openMainWindow(_ select: SidebarItem? = nil) {
        if let select { store.select(select) }
        NSApp.activate(ignoringOtherApps: true)
        if let win = mainWindow() {
            win.makeKeyAndOrderFront(nil)
        } else {
            // Window was closed/destroyed — recreate it from the scene.
            openWindow(id: "Memee")
        }
        // Win the race even when the window was just created this run loop:
        // re-activate and raise on the next tick.
        DispatchQueue.main.async {
            NSApp.activate(ignoringOtherApps: true)
            self.mainWindow()?.makeKeyAndOrderFront(nil)
        }
    }
}
