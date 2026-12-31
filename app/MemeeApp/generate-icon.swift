#!/usr/bin/env swift
//
// generate-icon.swift — draws the Memee app icon (brain glyph in the brand
// accent on a soft lavender tile) and writes AppIcon.icns next to this file.
//
// Run:  swift generate-icon.swift
// Requires macOS (AppKit + iconutil + sips). Idempotent; safe to re-run.
//
import AppKit
import Foundation

let here = URL(fileURLWithPath: CommandLine.arguments[0]).deletingLastPathComponent()
let masterPath = here.appendingPathComponent("icon-master.png")
let iconset = here.appendingPathComponent("AppIcon.iconset")
let icns = here.appendingPathComponent("AppIcon.icns")

func color(_ hex: UInt32) -> NSColor {
    NSColor(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255,
            green: CGFloat((hex >> 8) & 0xFF) / 255,
            blue: CGFloat(hex & 0xFF) / 255, alpha: 1)
}

let accent = color(0x5B5BD6)
let bgTop  = color(0xEEEEFC)
let bgBot  = color(0xFFFFFF)

let S: CGFloat = 1024
let img = NSImage(size: NSSize(width: S, height: S))
img.lockFocus()
guard let ctx = NSGraphicsContext.current?.cgContext else { fatalError("no context") }

// Big Sur-style tile: inset squircle with a soft drop shadow.
let inset: CGFloat = 100
let tile = NSRect(x: inset, y: inset, width: S - inset * 2, height: S - inset * 2)
let radius = tile.width * 0.2237
let tilePath = NSBezierPath(roundedRect: tile, xRadius: radius, yRadius: radius)

// Drop shadow.
ctx.saveGState()
let shadow = NSShadow()
shadow.shadowColor = NSColor.black.withAlphaComponent(0.18)
shadow.shadowOffset = NSSize(width: 0, height: -18)
shadow.shadowBlurRadius = 40
shadow.set()
NSColor.white.setFill()
tilePath.fill()
ctx.restoreGState()

// Background gradient.
tilePath.addClip()
let grad = NSGradient(starting: bgTop, ending: bgBot)!
grad.draw(in: tile, angle: -90)

// Subtle inner hairline.
NSColor.black.withAlphaComponent(0.06).setStroke()
let strokePath = NSBezierPath(roundedRect: tile.insetBy(dx: 1, dy: 1),
                              xRadius: radius, yRadius: radius)
strokePath.lineWidth = 2
strokePath.stroke()

// Tint a template image into its own transparent canvas (source-atop against a
// clear destination only paints the glyph's own pixels — not the whole rect).
func tinted(_ image: NSImage, _ tint: NSColor) -> NSImage {
    let out = NSImage(size: image.size)
    out.lockFocus()
    image.draw(at: .zero, from: .zero, operation: .sourceOver, fraction: 1)
    tint.set()
    NSRect(origin: .zero, size: image.size).fill(using: .sourceAtop)
    out.unlockFocus()
    out.isTemplate = false
    return out
}

// Brain glyph, tinted accent, centred.
let glyphSize: CGFloat = tile.width * 0.56
let cfg = NSImage.SymbolConfiguration(pointSize: glyphSize, weight: .semibold)
if let raw = NSImage(systemSymbolName: "brain", accessibilityDescription: nil)?
    .withSymbolConfiguration(cfg) {
    raw.isTemplate = true
    let glyph = tinted(raw, accent)
    let gs = glyph.size
    let scale = min(glyphSize / gs.width, glyphSize / gs.height)
    let dw = gs.width * scale, dh = gs.height * scale
    let rect = NSRect(x: (S - dw) / 2, y: (S - dh) / 2 + S * 0.01, width: dw, height: dh)
    glyph.draw(in: rect, from: .zero, operation: .sourceOver, fraction: 1)
}

img.unlockFocus()

// Write master PNG.
guard let tiff = img.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff),
      let png = rep.representation(using: .png, properties: [:]) else {
    fatalError("failed to render PNG")
}
try? png.write(to: masterPath)
print("wrote \(masterPath.lastPathComponent)")

// Build the iconset via sips downscaling from the master.
try? FileManager.default.removeItem(at: iconset)
try? FileManager.default.createDirectory(at: iconset, withIntermediateDirectories: true)

let variants: [(String, Int)] = [
    ("icon_16x16", 16), ("icon_16x16@2x", 32),
    ("icon_32x32", 32), ("icon_32x32@2x", 64),
    ("icon_128x128", 128), ("icon_128x128@2x", 256),
    ("icon_256x256", 256), ("icon_256x256@2x", 512),
    ("icon_512x512", 512), ("icon_512x512@2x", 1024),
]
for (name, px) in variants {
    let out = iconset.appendingPathComponent("\(name).png")
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/sips")
    p.arguments = ["-z", "\(px)", "\(px)", masterPath.path, "--out", out.path]
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    try? p.run(); p.waitUntilExit()
}

// iconutil -> .icns
let iu = Process()
iu.executableURL = URL(fileURLWithPath: "/usr/bin/iconutil")
iu.arguments = ["-c", "icns", iconset.path, "-o", icns.path]
try? iu.run(); iu.waitUntilExit()
print("wrote \(icns.lastPathComponent) (status \(iu.terminationStatus))")

// Tidy intermediates, keep the .icns.
try? FileManager.default.removeItem(at: iconset)
try? FileManager.default.removeItem(at: masterPath)
