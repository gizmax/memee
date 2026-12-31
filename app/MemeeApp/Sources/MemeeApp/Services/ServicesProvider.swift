import AppKit

/// The macOS Services entry point for "Send to Memee".
///
/// Declared in `Info.plist` under `NSServices` (`NSMessage` = `sendToMemee`,
/// `NSPortName` = the bundle name) and registered from the app delegate with
/// `NSApp.servicesProvider = ServicesProvider()`. AppKit resolves the selector
/// `sendToMemee:userData:error:` on this object whenever the user picks the
/// menu item — or its keyboard shortcut — with text selected in any app.
@MainActor
final class ServicesProvider: NSObject {
    @objc func sendToMemee(
        _ pboard: NSPasteboard,
        userData: String,
        error: AutoreleasingUnsafeMutablePointer<NSString>
    ) {
        // The sending app is still frontmost at this instant; grab it before
        // any of our own UI (HUD, notification) can change that.
        let sourceApp = CaptureService.frontmostAppName()

        let utf8 = NSPasteboard.PasteboardType("public.utf8-plain-text")
        let text = pboard.string(forType: .string) ?? pboard.string(forType: utf8) ?? ""
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            error.pointee = "Send to Memee: no text was selected."
            return
        }
        CaptureService.shared.captureAndNotify(
            CaptureRequest(text: text, sourceApp: sourceApp)
        )
    }
}
