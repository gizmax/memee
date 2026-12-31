# Packaging MemeeApp into a `.app` bundle

`MemeeApp` is a SwiftPM executable. `swift run` works for development, but it
launches without a Dock icon and its window doesn't come forward cleanly. For a
real, clickable app we wrap the release binary in a `Memee.app` bundle.

## TL;DR — build a local app

```bash
cd app/MemeeApp
./build-app.sh
open dist/Memee.app          # or: cp -R dist/Memee.app /Applications/
```

`build-app.sh` does:

1. `swift build -c release`
2. Creates `dist/Memee.app/Contents/{MacOS,Resources}`
3. Copies the release binary to `Contents/MacOS/MemeeApp`
4. Copies `Info.plist` into `Contents/`, writes `Contents/PkgInfo`
5. Copies `AppIcon.icns` into `Resources/` **if it exists** (none yet — see TODO)
6. **Ad-hoc code-signs** (`codesign --sign -`) so Gatekeeper lets it run locally
7. Verifies the signature and prints the run/install hints

The script is idempotent — it wipes `dist/` each run — and never commits.

## Bundle layout

```
dist/Memee.app/
  Contents/
    Info.plist          # CFBundleIdentifier=eu.memee.app, version 2.6.0, …
    PkgInfo             # "APPL????"
    MacOS/MemeeApp      # release binary (executable)
    Resources/          # AppIcon.icns once one exists
```

## Info.plist keys

| Key | Value |
|---|---|
| `CFBundleName` / `CFBundleDisplayName` | `Memee` |
| `CFBundleIdentifier` | `eu.memee.app` (matches the memee.eu product domain) |
| `CFBundleExecutable` | `MemeeApp` |
| `CFBundlePackageType` | `APPL` |
| `CFBundleShortVersionString` / `CFBundleVersion` | `2.6.0` (from `pyproject.toml`) |
| `LSMinimumSystemVersion` | `14.0` |
| `NSHighResolutionCapable` | `true` |
| `LSUIElement` | `false` — full app with a Dock icon **and** a menubar item |

`LSUIElement=false` (not an agent/accessory app): the app has a real window
(`WindowGroup`) plus a `MenuBarExtra`, and `AppDelegate` already forces
`NSApp.setActivationPolicy(.regular)`, so the Dock icon is expected. Setting
`LSUIElement=true` would hide the Dock icon and make it a menubar-only app —
not what we want here.

## Why ad-hoc signing is fine for local use

Ad-hoc (`codesign --sign -`) produces a valid signature with **no identity**.
It satisfies the code-signing requirement so the app launches on the machine
that built it (and after a manual "Open anyway" on machines that received it via
AirDrop/USB). It does **not** pass notarization and will be blocked by Gatekeeper
on other Macs that download it from the internet (quarantine bit).

For your own machine and internal testing, ad-hoc is all that's needed. For
distributing to other people, notarize (below).

## Why the app is NOT App-Sandboxed

`Backend.swift` launches `memee api` as a **child process** (`Process`), and the
`memee` binary lives **outside** the app bundle (installed via pipx / homebrew /
found on `PATH`). App Sandbox forbids executing arbitrary binaries outside the
container, so a sandboxed build would break the whole point of the app.

Consequences:

- **Mac App Store is out** — MAS requires App Sandbox. We target **Developer-ID
  distribution outside the App Store** instead.
- For notarization we use the **hardened runtime** (`--options runtime`) with the
  entitlements in `MemeeApp.entitlements` (network client; sandbox key absent).

## From ad-hoc → notarized (Developer-ID distribution)

Prerequisites:

- Apple Developer Program membership (individual or org).
- A **"Developer ID Application"** certificate in the login keychain
  (Xcode → Settings → Accounts → Manage Certificates → +, or from the
  developer portal).
- A notarization credential stored once as a keychain profile:

  ```bash
  xcrun notarytool store-credentials "memee-notary" \
      --apple-id "you@example.com" \
      --team-id "TEAMID" \
      --password "app-specific-password"   # from appleid.apple.com
  ```

Then build + notarize:

```bash
cd app/MemeeApp

# 1) Build + sign with Developer ID and the hardened runtime.
#    build-app.sh takes the identity from $SIGN_ID and signs with
#    --options runtime --entitlements MemeeApp.entitlements --timestamp.
SIGN_ID="Developer ID Application: Your Name (TEAMID)" ./build-app.sh

# 2) Zip the .app for submission (notarytool wants a zip/pkg/dmg).
ditto -c -k --keepParent dist/Memee.app dist/Memee.zip

# 3) Submit and wait for the result.
xcrun notarytool submit dist/Memee.zip \
    --keychain-profile "memee-notary" --wait

# 4) Staple the ticket to the .app so it validates offline.
xcrun stapler staple dist/Memee.app

# 5) Verify Gatekeeper acceptance.
spctl -a -vvv --type execute dist/Memee.app   # → "accepted", "source=Notarized Developer ID"
codesign --verify --deep --strict --verbose=2 dist/Memee.app
```

Ship `dist/Memee.app` (or wrap it in a `.dmg`). The stapled ticket means it
runs on any Mac without a network round-trip to Apple.

### Entitlements & hardened runtime notes

- `com.apple.security.network.client` — required; the app calls the local
  `memee api` over loopback via `URLSession`.
- **No** `com.apple.security.app-sandbox` — see the sandbox section above.
- If notarization or launch fails on child-process execution, uncomment the
  `allow-unsigned-executable-memory` / `disable-library-validation` keys in
  `MemeeApp.entitlements` and re-sign. Try without them first — they weaken the
  hardened runtime and are usually unnecessary since we spawn an external binary
  rather than loading foreign code into our own process.

## App icon (TODO)

No Memee `.icns` exists in the repo yet. To add one:

1. Create `AppIcon.iconset/` with the standard sizes (16–1024, @1x/@2x).
2. `iconutil -c icns AppIcon.iconset -o app/MemeeApp/AppIcon.icns`
3. `build-app.sh` will copy it into `Resources/` automatically; uncomment the
   `CFBundleIconFile` (`AppIcon`) block in `Info.plist`.

Until then the bundle ships with the generic macOS app icon.

## Runtime dependency: the `memee` binary

The app does **not** bundle the `memee` Python CLI. `Backend.resolveMemeeBinary()`
looks for it via, in order: `$MEMEE_BINARY`, `/opt/homebrew/bin/memee`,
`/usr/local/bin/memee`, `~/.local/bin/memee`, then `command -v memee` in a login
shell. For the app to actually start its backend on another machine, `memee`
must be installed there (e.g. `pipx install memee`) or bundled separately. That
bundling is out of scope for this packaging step.
