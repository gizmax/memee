#!/usr/bin/env bash
#
# build-app.sh — package the MemeeApp SwiftPM executable into a clickable
# macOS .app bundle (dist/Memee.app), ad-hoc signed so it launches locally
# without a Gatekeeper block.
#
# Usage:
#   ./build-app.sh                 # release build + ad-hoc sign
#   SIGN_ID="Developer ID Application: NAME (TEAMID)" ./build-app.sh
#                                  # real Developer-ID sign (for notarization)
#
# Idempotent: wipes dist/ on every run. Never commits anything.
#
set -euo pipefail

# ── Paths ────────────────────────────────────────────────────────────
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

APP_NAME="Memee"
EXECUTABLE="MemeeApp"                       # matches CFBundleExecutable + target
DIST="$HERE/dist"
APP="$DIST/$APP_NAME.app"
CONTENTS="$APP/Contents"
MACOS="$CONTENTS/MacOS"
RESOURCES="$CONTENTS/Resources"
INFO_PLIST="$HERE/Info.plist"
ENTITLEMENTS="$HERE/MemeeApp.entitlements"

# Ad-hoc ("-") by default; override with a Developer ID for notarization.
SIGN_ID="${SIGN_ID:--}"

echo "==> Building release binary (swift build -c release)…"
swift build -c release

BIN_PATH="$(swift build -c release --show-bin-path)"
SRC_BIN="$BIN_PATH/$EXECUTABLE"
if [[ ! -x "$SRC_BIN" ]]; then
	echo "ERROR: release binary not found at $SRC_BIN" >&2
	exit 1
fi

echo "==> Assembling bundle at $APP …"
rm -rf "$DIST"
mkdir -p "$MACOS" "$RESOURCES"

cp "$SRC_BIN" "$MACOS/$EXECUTABLE"
chmod +x "$MACOS/$EXECUTABLE"
cp "$INFO_PLIST" "$CONTENTS/Info.plist"

# PkgInfo (optional but conventional: APPL + no signature).
printf 'APPL????' > "$CONTENTS/PkgInfo"

# ── Icon ─────────────────────────────────────────────────────────────
# AppIcon.icns is committed in this directory (regenerate with
# `swift generate-icon.swift`). Info.plist references it via
# CFBundleIconFile/CFBundleIconName = "AppIcon".
if [[ ! -f "$HERE/AppIcon.icns" ]]; then
	echo "==> AppIcon.icns missing — regenerating with generate-icon.swift…"
	( cd "$HERE" && swift generate-icon.swift )
fi
if [[ -f "$HERE/AppIcon.icns" ]]; then
	cp "$HERE/AppIcon.icns" "$RESOURCES/AppIcon.icns"
	echo "==> Bundled AppIcon.icns"
else
	echo "==> WARNING: AppIcon.icns still missing — bundle ships with the generic icon."
fi

# ── Code signing ─────────────────────────────────────────────────────
if [[ "$SIGN_ID" == "-" ]]; then
	echo "==> Ad-hoc signing (no Developer ID; local use only)…"
	codesign --force --deep --sign - "$APP"
else
	# ---- Notarization path (Developer ID + hardened runtime) ----------
	# Requires a "Developer ID Application" cert in the login keychain.
	echo "==> Signing with '$SIGN_ID' + hardened runtime…"
	codesign --force --deep \
		--options runtime \
		--entitlements "$ENTITLEMENTS" \
		--timestamp \
		--sign "$SIGN_ID" \
		"$APP"

	# ---- Then (run manually, see PACKAGING.md): ----------------------
	#   ditto -c -k --keepParent "$APP" "$DIST/$APP_NAME.zip"
	#   xcrun notarytool submit "$DIST/$APP_NAME.zip" \
	#       --keychain-profile "memee-notary" --wait
	#   xcrun stapler staple "$APP"
	#   spctl -a -vvv --type execute "$APP"     # should say: accepted, Notarized
fi

echo "==> Verifying signature…"
codesign --verify --deep --strict --verbose=2 "$APP"

echo
echo "✅ Built: $APP"
echo "   Run locally:   open \"$APP\""
echo "   Install:       cp -R \"$APP\" /Applications/"
