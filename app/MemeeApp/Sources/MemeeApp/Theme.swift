import AppKit
import SwiftUI

// MARK: - Color plumbing

extension NSColor {
    /// Build an sRGB colour from a `RRGGBB` (or `#RRGGBB`) hex string.
    fileprivate convenience init(hexString: String) {
        var s = hexString
        if s.hasPrefix("#") { s.removeFirst() }
        var v: UInt64 = 0
        Scanner(string: s).scanHexInt64(&v)
        let r = CGFloat((v >> 16) & 0xFF) / 255
        let g = CGFloat((v >> 8) & 0xFF) / 255
        let b = CGFloat(v & 0xFF) / 255
        self.init(srgbRed: r, green: g, blue: b, alpha: 1)
    }
}

extension Color {
    /// A flat, appearance-independent colour from hex (used for realm accents,
    /// which stay identical in light and dark for cross-surface consistency).
    init(hex: String) { self.init(nsColor: NSColor(hexString: hex)) }

    /// A theme-aware colour that resolves per the *current* appearance via a
    /// dynamic NSColor. One definition serves light, dark, and system-default.
    static func dynamic(_ light: String, _ dark: String) -> Color {
        Color(nsColor: NSColor(name: nil, dynamicProvider: { appearance in
            let match = appearance.bestMatch(from: [.aqua, .darkAqua])
            return NSColor(hexString: match == .darkAqua ? dark : light)
        }))
    }
}

// MARK: - Palette

/// The single source of truth for colour. Every surface pulls from here, so
/// light/dark stay in lock-step and realm colours are consistent everywhere.
enum Palette {
    // Brand accent — "memory / mind".
    static let accent      = Color.dynamic("5B5BD6", "8A8AF0")
    static let accentSoft  = Color.dynamic("EAEAFB", "2A2A44")

    // Neutrals.
    static let bg          = Color.dynamic("F6F6F4", "161619")
    static let card        = Color.dynamic("FFFFFF", "1F1F24")
    static let cardHover   = Color.dynamic("F3F3FB", "26262E")
    static let text        = Color.dynamic("1C1C1E", "ECECEE")
    static let secondary   = Color.dynamic("6B6B70", "9A9AA0")
    static let hairline    = Color.dynamic("E6E6E3", "2C2C31")

    // Semantic.
    static let ok          = Color.dynamic("2F9E64", "45C185")
    static let warn        = Color.dynamic("D9932B", "E5AC4E")

    // Realm accents — identical in both appearances (dot · chip · card accent).
    static let professional = Color(hex: "3B82F6")   // blue
    static let personal     = Color(hex: "E0A458")   // amber = private
    static let project      = Color(hex: "14B8A6")   // teal
}

extension Realm {
    /// The one realm colour used across dots, chips, and card accents.
    var color: Color {
        switch self {
        case .professional: return Palette.professional
        case .personal:     return Palette.personal
        case .project:      return Palette.project
        }
    }
}

/// Resolve any realm string (from wire models) to its colour, defaulting to
/// professional blue when unknown/absent.
func realmColor(_ raw: String?) -> Color {
    switch (raw ?? "").lowercased() {
    case "personal": return Palette.personal
    case "project":  return Palette.project
    default:         return Palette.professional
    }
}

// MARK: - Typography

/// SF Pro throughout; headings use the rounded design as the brand touch.
enum Typo {
    static let brand    = Font.system(size: 17, weight: .bold,     design: .rounded)
    static let title    = Font.system(size: 20, weight: .semibold, design: .rounded)
    static let section  = Font.system(size: 12, weight: .semibold, design: .rounded)
    static let headline = Font.system(size: 15, weight: .semibold)
    static let body     = Font.system(size: 13, weight: .regular)
    static let bodyMed  = Font.system(size: 13, weight: .medium)
    static let caption  = Font.system(size: 11, weight: .regular)
    static let mono     = Font.system(size: 12, weight: .regular, design: .monospaced)
    static let stat     = Font.system(size: 22, weight: .semibold, design: .rounded)
}

// MARK: - Spacing & radii

enum Space {
    static let xs: CGFloat = 4
    static let s:  CGFloat = 8
    static let m:  CGFloat = 12
    static let l:  CGFloat = 16
    static let xl: CGFloat = 20
}

enum Radius {
    static let card: CGFloat = 12
    static let chip: CGFloat = 8
    static let control: CGFloat = 8
}
