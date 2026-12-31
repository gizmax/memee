import SwiftUI

// MARK: - Card

/// A raised surface: card background, hairline border, subtle shadow, 12pt radius.
struct Card<Content: View>: View {
    var padding: CGFloat = Space.l
    @ViewBuilder var content: Content

    var body: some View {
        content
            .padding(padding)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Palette.card, in: RoundedRectangle(cornerRadius: Radius.card, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: Radius.card, style: .continuous)
                    .strokeBorder(Palette.hairline, lineWidth: 1)
            )
            .shadow(color: .black.opacity(0.05), radius: 6, x: 0, y: 2)
    }
}

/// Convenience modifier form of `Card` for wrapping arbitrary views.
extension View {
    func cardSurface(padding: CGFloat = Space.l) -> some View {
        Card(padding: padding) { self }
    }
}

// MARK: - Tag / Chip

/// A capsule chip tinted with a semantic or realm colour. Doubles as the
/// project's `Tag` — one component for maturity, sensitivity, realm and tags.
struct Tag: View {
    let text: String
    var tint: Color = Palette.secondary
    var icon: String? = nil

    var body: some View {
        HStack(spacing: Space.xs) {
            if let icon { Image(systemName: icon).font(.system(size: 9, weight: .semibold)) }
            Text(text)
        }
        .font(.system(size: 10.5, weight: .medium))
        .padding(.horizontal, Space.s)
        .padding(.vertical, 3)
        .background(tint.opacity(0.14), in: Capsule())
        .foregroundStyle(tint)
    }
}

// MARK: - RealmDot

/// The signature realm indicator: a filled dot in the realm colour.
struct RealmDot: View {
    let color: Color
    var size: CGFloat = 9
    var body: some View {
        Circle()
            .fill(color)
            .frame(width: size, height: size)
            .overlay(Circle().strokeBorder(.black.opacity(0.06), lineWidth: 0.5))
    }
}

// MARK: - PillCount

/// A compact count badge used beside sidebar rows and realm chips.
struct PillCount: View {
    let value: Int
    var tint: Color = Palette.secondary
    var body: some View {
        Text("\(value)")
            .font(.system(size: 11, weight: .semibold, design: .rounded))
            .monospacedDigit()
            .padding(.horizontal, 7)
            .padding(.vertical, 1)
            .background(tint.opacity(0.16), in: Capsule())
            .foregroundStyle(tint)
    }
}

// MARK: - StatTile

/// A number-over-label tile for lightweight overviews (menubar, cards).
struct StatTile: View {
    let value: String
    let label: String
    var tint: Color = Palette.accent

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(value)
                .font(Typo.stat)
                .foregroundStyle(tint)
                .monospacedDigit()
            Text(label)
                .font(Typo.caption)
                .foregroundStyle(Palette.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, Space.m)
        .padding(.vertical, Space.s)
        .background(Palette.bg, in: RoundedRectangle(cornerRadius: Radius.chip, style: .continuous))
    }
}

// MARK: - SectionHeader

/// An all-caps, rounded, tracked section label.
struct SectionHeader: View {
    let title: String
    var body: some View {
        Text(title.uppercased())
            .font(Typo.section)
            .tracking(0.6)
            .foregroundStyle(Palette.secondary)
    }
}

// MARK: - EmptyStateView

/// A calm empty state: glyph, title, description, optional call to action.
/// Used wherever "earned silence" means there's simply nothing to show yet.
struct EmptyStateView: View {
    let icon: String
    let title: String
    let message: String
    var actionTitle: String? = nil
    var action: (() -> Void)? = nil

    var body: some View {
        VStack(spacing: Space.m) {
            Image(systemName: icon)
                .font(.system(size: 34, weight: .regular))
                .foregroundStyle(Palette.accent.opacity(0.55))
                .padding(.bottom, Space.xs)
            Text(title)
                .font(Typo.headline)
                .foregroundStyle(Palette.text)
            Text(message)
                .font(Typo.body)
                .foregroundStyle(Palette.secondary)
                .multilineTextAlignment(.center)
                .lineSpacing(2)
                .frame(maxWidth: 340)
            if let actionTitle, let action {
                Button(action: action) { Text(actionTitle) }
                    .buttonStyle(AccentButtonStyle())
                    .padding(.top, Space.xs)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(Space.xl)
    }
}

// MARK: - Button styles

/// Prominent accent button — the primary call to action.
struct AccentButtonStyle: ButtonStyle {
    var fullWidth = false
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(Typo.bodyMed)
            .foregroundStyle(.white)
            .padding(.horizontal, Space.l)
            .padding(.vertical, Space.s)
            .frame(maxWidth: fullWidth ? .infinity : nil)
            .background(
                Palette.accent.opacity(configuration.isPressed ? 0.82 : 1),
                in: RoundedRectangle(cornerRadius: Radius.control, style: .continuous)
            )
            .contentShape(Rectangle())
            .animation(.easeOut(duration: 0.12), value: configuration.isPressed)
    }
}

/// Secondary button — card-toned with a hairline border.
struct SoftButtonStyle: ButtonStyle {
    var fullWidth = false
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(Typo.bodyMed)
            .foregroundStyle(Palette.text)
            .padding(.horizontal, Space.l)
            .padding(.vertical, Space.s)
            .frame(maxWidth: fullWidth ? .infinity : nil)
            .background(
                (configuration.isPressed ? Palette.cardHover : Palette.card),
                in: RoundedRectangle(cornerRadius: Radius.control, style: .continuous)
            )
            .overlay(
                RoundedRectangle(cornerRadius: Radius.control, style: .continuous)
                    .strokeBorder(Palette.hairline, lineWidth: 1)
            )
            .contentShape(Rectangle())
    }
}

// MARK: - Brand mark

/// The wordmark lockup: brain glyph in accent + "Memee".
struct BrandMark: View {
    var size: CGFloat = 17
    var body: some View {
        HStack(spacing: Space.s) {
            Image(systemName: "brain")
                .font(.system(size: size, weight: .semibold))
                .foregroundStyle(Palette.accent)
            Text("Memee")
                .font(.system(size: size, weight: .bold, design: .rounded))
                .foregroundStyle(Palette.text)
        }
    }
}

// MARK: - DetailPage

/// The shared detail-pane scaffold: a titled header (realm dot or SF Symbol,
/// title, optional subtitle, trailing toolbar), a hairline, and a scrolling
/// body over the app background. Keeps every detail view visually identical.
struct DetailPage<Toolbar: View, Content: View>: View {
    let title: String
    var subtitle: String? = nil
    var icon: String? = nil
    var dot: Color? = nil
    var accent: Color = Palette.accent
    @ViewBuilder var toolbar: Toolbar
    @ViewBuilder var content: Content

    init(title: String,
         subtitle: String? = nil,
         icon: String? = nil,
         dot: Color? = nil,
         accent: Color = Palette.accent,
         @ViewBuilder toolbar: () -> Toolbar = { EmptyView() },
         @ViewBuilder content: () -> Content) {
        self.title = title
        self.subtitle = subtitle
        self.icon = icon
        self.dot = dot
        self.accent = accent
        self.toolbar = toolbar()
        self.content = content()
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .center, spacing: Space.m) {
                if let dot {
                    RealmDot(color: dot, size: 13)
                } else if let icon {
                    Image(systemName: icon)
                        .font(.system(size: 18, weight: .medium))
                        .foregroundStyle(accent)
                }
                VStack(alignment: .leading, spacing: 1) {
                    Text(title).font(Typo.title).foregroundStyle(Palette.text)
                    if let subtitle {
                        Text(subtitle).font(Typo.caption).foregroundStyle(Palette.secondary)
                    }
                }
                Spacer()
                toolbar
            }
            .padding(.horizontal, Space.xl)
            .padding(.vertical, Space.l)

            Divider().overlay(Palette.hairline)

            ScrollView {
                content
                    .padding(Space.xl)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .background(Palette.bg)
    }
}

/// A circular, hairline-bordered toolbar button used in detail headers.
struct IconButton: View {
    let systemName: String
    var help: String = ""
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Image(systemName: systemName)
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Palette.text)
                .frame(width: 30, height: 30)
                .background(
                    Circle().fill(hovering ? Palette.cardHover : Palette.card)
                )
                .overlay(Circle().strokeBorder(Palette.hairline, lineWidth: 1))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .help(help)
    }
}

/// A small "On / Starting…" status pill with a state dot.
struct StatusPill: View {
    let running: Bool
    let edition: String
    var body: some View {
        HStack(spacing: Space.xs) {
            Circle()
                .fill(running ? Palette.ok : Palette.warn)
                .frame(width: 7, height: 7)
            Text(running ? "On" : "Starting…")
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(Palette.text)
            if !edition.isEmpty {
                Text(edition.capitalized)
                    .font(Typo.caption)
                    .foregroundStyle(Palette.secondary)
            }
        }
        .padding(.horizontal, Space.s)
        .padding(.vertical, 4)
        .background(Palette.bg, in: Capsule())
    }
}
