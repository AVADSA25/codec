#!/bin/bash
# CODEC / Sovereign AI Workstation — assemble the (unsigned) .app bundle (W5-2).
#
# Pure mkdir/cp assembly — no macOS-only tools required to build, so it runs in
# CI too. `--validate` (macOS only) runs plutil on the copied Info.plist.
#
# Scope (W5-2): produces the bundle skeleton from the repo + W5-1 metadata.
#   - Python.framework bundling   -> W5-4 (Frameworks/ is created empty here)
#   - code signing / hardened RT  -> W5-7 (bundle is unsigned)
#   - notarization / staple / DMG -> W5-8 / installer
# See docs/W5-2-APP-BUNDLE-DESIGN.md.
set -euo pipefail

APP_NAME="Sovereign AI Workstation"
OUT_DIR="dist"
CLEAN=0
VALIDATE=0
WITH_PYTHON=0
PY_ARCH=""

usage() {
    cat <<'USAGE'
Usage: build_app.sh [--out DIR] [--app-name NAME] [--clean] [--validate]
                    [--with-python] [--arch aarch64|x86_64]
  --out DIR        output directory for the .app (default: dist)
  --app-name NAME  bundle display name (default: "Sovereign AI Workstation")
  --clean          remove any existing <out>/<name>.app first
  --validate       run plutil on the copied Info.plist (macOS only)
  --with-python    bundle the relocatable Python runtime (W5-4) via bundle_python.sh
  --arch ARCH      target arch for --with-python (default: host arch)
USAGE
}

while [ $# -gt 0 ]; do
    case "$1" in
        --out) OUT_DIR="$2"; shift 2 ;;
        --app-name) APP_NAME="$2"; shift 2 ;;
        --clean) CLEAN=1; shift ;;
        --validate) VALIDATE=1; shift ;;
        --with-python) WITH_PYTHON=1; shift ;;
        --arch) PY_ARCH="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "build_app.sh: unknown arg: $1" >&2; usage; exit 2 ;;
    esac
done

# packaging/macos/build_app.sh  ->  repo root is two dirs up.
PKG_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$PKG_DIR/../.." && pwd)"

INFO_PLIST="$PKG_DIR/Info.plist"
LAUNCHER_SRC="$PKG_DIR/launcher/codec"
ENTRY_SRC="$PKG_DIR/launcher/codec_app_main.py"

for f in "$INFO_PLIST" "$LAUNCHER_SRC" "$ENTRY_SRC"; do
    [ -f "$f" ] || { echo "build_app.sh: required input missing: $f" >&2; exit 1; }
done

APP="$OUT_DIR/$APP_NAME.app"
CONTENTS="$APP/Contents"

if [ "$CLEAN" -eq 1 ] && [ -d "$APP" ]; then
    rm -rf "$APP"
fi

echo "==> assembling $APP"
mkdir -p "$CONTENTS/MacOS" "$CONTENTS/Resources/app" "$CONTENTS/Frameworks"

# --- bundle identity (from W5-1) ------------------------------------------
cp "$INFO_PLIST" "$CONTENTS/Info.plist"
# Inject the F-5 single source of truth (repo-root VERSION) into the bundle's
# CFBundleShortVersionString so it never drifts from VERSION. Sparkle's
# generate_appcast reads THIS value for the appcast's shortVersionString — a
# stale plist would publish an update under the wrong version number and users
# would never be offered it. macOS-only (plutil); on non-macOS the static plist
# value stands (real release builds run on macOS).
APP_VERSION="$(tr -d '[:space:]' < "$REPO/VERSION" 2>/dev/null || true)"
if [ -n "$APP_VERSION" ] && command -v plutil >/dev/null 2>&1; then
    plutil -replace CFBundleShortVersionString -string "$APP_VERSION" "$CONTENTS/Info.plist"
    echo "==> bundle CFBundleShortVersionString = $APP_VERSION (from VERSION)"
    # Sparkle decides "is this newer?" from CFBundleVersion (the appcast's sparkle:version),
    # not the short string. It stayed "1" on every build, so no installed copy was ever
    # offered an update. Use the same version.
    plutil -replace CFBundleVersion -string "$APP_VERSION" "$CONTENTS/Info.plist"
    echo "==> bundle CFBundleVersion = $APP_VERSION (from VERSION)"
fi
printf 'APPL????' > "$CONTENTS/PkgInfo"

# --- launcher + entry point -----------------------------------------------
# CFBundleExecutable MUST be a Mach-O binary, not a script. macOS attaches
# entitlements only to Mach-O executables, so signing a script-headed bundle is
# accepted and silently ignored — which left the app with hardened runtime and
# ZERO entitlements, and therefore no way to ever be granted a microphone.
# See launcher/codec_launcher.swift for the full account.
LAUNCHER_SWIFT="$PKG_DIR/launcher/codec_launcher.swift"
# Every .swift in launcher/ is compiled into the one binary — the window lives
# in DashboardWindow.swift, and omitting it would silently drop the app's UI.
LAUNCHER_SOURCES=("$PKG_DIR/launcher"/*.swift)
if [ -f "$LAUNCHER_SWIFT" ]; then
    echo "==> compiling Mach-O launcher"
    # Always build for the oldest macOS the app supports (Info.plist LSMinimumSystemVersion), not for
    # the build Mac's own OS: without -target the launcher got minos 26.0 on a macOS 26 build Mac and
    # would not start on macOS 14 (D-34). The arch defaults to this Mac's.
    MIN_MACOS="$(python3 -c 'import plistlib,sys; print(plistlib.load(open(sys.argv[1], "rb"))["LSMinimumSystemVersion"])' "$PKG_DIR/Info.plist")"
    LAUNCHER_ARCH="${PY_ARCH:-$(uname -m)}"
    case "$LAUNCHER_ARCH" in aarch64) LAUNCHER_ARCH=arm64 ;; esac
    SWIFTC_ARGS=(-O -target "${LAUNCHER_ARCH}-apple-macos${MIN_MACOS}" -o "$CONTENTS/MacOS/codec" "${LAUNCHER_SOURCES[@]}")
    swiftc "${SWIFTC_ARGS[@]}"
    # Fail loudly: a script here silently disables every entitlement.
    file "$CONTENTS/MacOS/codec" | grep -q "Mach-O" || {
        echo "build_app.sh: launcher is not Mach-O — entitlements would be ignored" >&2; exit 1; }
    echo "    ✓ Mach-O launcher (entitlements will apply)"
else
    echo "build_app.sh: launcher source missing: $LAUNCHER_SWIFT" >&2
    exit 1
fi
chmod +x "$CONTENTS/MacOS/codec"

# --- app icon ---------------------------------------------------------------
# There was no icon step at all, so Contents/Resources held no .icns and the
# Dock, Finder and Launchpad all showed a blank generic tile.
APP_ICON_SRC="$PKG_DIR/AppIcon.icns"
if [ -f "$APP_ICON_SRC" ]; then
    cp "$APP_ICON_SRC" "$CONTENTS/Resources/AppIcon.icns"
    echo "    ✓ AppIcon.icns embedded ($(du -h "$APP_ICON_SRC" | cut -f1))"
else
    echo "build_app.sh: no icon at $APP_ICON_SRC — refusing to ship a blank tile" >&2
    exit 1
fi
cp "$ENTRY_SRC" "$CONTENTS/Resources/codec_app_main.py"

# --- CODEC Python application surface --------------------------------------
# Curated source set copied into Resources/app/. (W5-4 refines exactly what
# ships alongside the bundled interpreter.)
echo "==> copying CODEC sources"
# top-level Python modules
find "$REPO" -maxdepth 1 -name '*.py' -exec cp {} "$CONTENTS/Resources/app/" \;
# package directories that exist (static/ = the dashboard's /static assets; vibe_playbooks/ = the shipped
# Vibe playbooks, P-071)
for d in routes skills static vibe_playbooks; do
    [ -d "$REPO/$d" ] && cp -R "$REPO/$d" "$CONTENTS/Resources/app/$d"
done
# The Cookbook package (P-012): codec_compare and the six skills/cookbook_*.py import it.
rm -rf "$CONTENTS/Resources/app/codec_cookbook"
cp -R "$REPO/codec_cookbook" "$CONTENTS/Resources/app/codec_cookbook"
rm -rf "$CONTENTS/Resources/app/codec_cookbook/__pycache__"
# The Touch ID helper (P-012): routes/_shared.AUTH_BINARY is Resources/app/codec_auth/codec_auth.
# Compiled here from main.swift for the app's macOS floor, like the launcher. The checked-in
# codec_auth/codec_auth is never shipped: it is built for the developer's own macOS and nothing ties it
# to the source. sign_app.sh signs it with the other Mach-O files before the outer seal.
AUTH_SRC="$REPO/codec_auth/main.swift"
AUTH_OUT="$CONTENTS/Resources/app/codec_auth/codec_auth"
[ -f "$AUTH_SRC" ] || { echo "build_app.sh: Touch ID helper source missing: $AUTH_SRC" >&2; exit 1; }
echo "==> compiling the Touch ID helper"
rm -rf "$CONTENTS/Resources/app/codec_auth"
mkdir -p "$CONTENTS/Resources/app/codec_auth"
swiftc -O -target "${LAUNCHER_ARCH}-apple-macos${MIN_MACOS}" -o "$AUTH_OUT" "$AUTH_SRC" \
    -framework LocalAuthentication -framework Foundation
file "$AUTH_OUT" | grep -q "Mach-O" || {
    echo "build_app.sh: the Touch ID helper is not Mach-O" >&2; exit 1; }
chmod 755 "$AUTH_OUT"
echo "    ✓ Touch ID helper (macOS ${MIN_MACOS}+)"
# The model-server launcher. services.json runs `bash scripts/start_model_server.sh`
# from Resources/app; without this copy the qwen3.6 service has nothing to run.
mkdir -p "$CONTENTS/Resources/app/scripts"
cp "$REPO/scripts/start_model_server.sh" "$CONTENTS/Resources/app/scripts/"
chmod +x "$CONTENTS/Resources/app/scripts/start_model_server.sh"
# The model pin it starts the server through (docs/MODEL-MEMORY-GUARD-DESIGN.md).
cp "$REPO/scripts/mlx_pinned_server.py" "$CONTENTS/Resources/app/scripts/"
# The UI-TARS server mouse control starts on demand (docs/UI-TARS-SERVER-DESIGN.md).
cp "$REPO/scripts/ui_tars_server.py" "$CONTENTS/Resources/app/scripts/"
# The speech server's launcher (docs/BUYER-SPEECH-SERVER-DESIGN.md).
cp "$REPO/scripts/tts_server.py" "$CONTENTS/Resources/app/scripts/"
# runtime assets the app needs
for f in requirements.txt ecosystem.config.js codec_dashboard.html VERSION; do
    [ -f "$REPO/$f" ] && cp "$REPO/$f" "$CONTENTS/Resources/app/$f"
done
# any other top-level dashboard/PWA html
find "$REPO" -maxdepth 1 -name '*.html' -exec cp {} "$CONTENTS/Resources/app/" \; 2>/dev/null || true

# --- first-run + launchd fleet (W5-3 / W5-6) --------------------------------
# Without these the shipped app has nothing to start: codec_app_main.py calls
# Resources/first_run.py, which calls Resources/launchd/install_launchagents.sh.
# Both were designed, built and tested — and then never copied into the bundle,
# which is why a buyer's app opened and immediately exited.
echo "==> copying first-run + launchd fleet installer"
cp "$PKG_DIR/first_run.py"    "$CONTENTS/Resources/first_run.py"
cp "$PKG_DIR/quick_actions.py" "$CONTENTS/Resources/quick_actions.py"   # first_run writes the 8 Quick Actions with it (P-029)
cp "$PKG_DIR/fetch_models.py" "$CONTENTS/Resources/fetch_models.py"
cp "$PKG_DIR/models.json"     "$CONTENTS/Resources/models.json"
# The notices the LGPL and attribution licences ask for (P-056); the app is sold, so a build without them fails.
[ -f "$REPO/THIRD-PARTY-NOTICES.md" ] || { echo "THIRD-PARTY-NOTICES.md is missing: run tools/gen_third_party_notices.py" >&2; exit 1; }
cp "$REPO/THIRD-PARTY-NOTICES.md" "$CONTENTS/Resources/THIRD-PARTY-NOTICES.md"
cp -R "$PKG_DIR/launchd"      "$CONTENTS/Resources/launchd"
rm -rf "$CONTENTS/Resources/launchd/__pycache__"
chmod +x "$CONTENTS/Resources/launchd/"*.sh

# --- services.json: the fleet definition, resolved at BUILD time ------------
# ecosystem.config.js is a JS module, so reading it requires node. The build
# machine has node; a BUYER'S MAC DOES NOT (no node, no PM2). Dump the service
# list to plain JSON now, so install_launchagents.sh can read it on the buyer's
# machine with stdlib Python alone.
if command -v node >/dev/null 2>&1; then
    # Every service in ecosystem.config.js has cwd = the DEVELOPER'S repo path.
    # Baking that into a buyer's LaunchAgents makes all 15 services fail to start
    # (the directory doesn't exist on their Mac). Drop the repo-root cwd so the
    # generator substitutes the bundle's own Resources/app via --workdir.
    # Dev-only services never ship to a buyer: codec-watchdog is a developer
    # RAM guard for the PM2 fleet (a buyer Mac has no PM2 to exempt its PIDs).
    # codec-service-watchdog restarts through PM2; on a buyer Mac launchd does that.
    # codec-mcp is the stdio MCP server: the MCP client that uses it starts it. As a
    # LaunchAgent it reads end of file at once, exits, and launchd restarts it for
    # ever (P-012). codec-mcp-http, the claude.ai connector, still ships.
    node -e '
      const [eco, repo] = process.argv.slice(1);
      const DEV_ONLY = new Set(["codec-watchdog", "codec-service-watchdog", "codec-mcp"]);
      const apps = require(eco).apps.filter(a => !DEV_ONLY.has(a.name)).map(a => {
        if (a.cwd === repo) delete a.cwd;   // -> --workdir applies
        return a;
      });
      console.log(JSON.stringify(apps, null, 2));
    ' "$REPO/ecosystem.config.js" "$REPO" > "$CONTENTS/Resources/services.json"

    # Guard: no developer path may ever reach a buyer.
    if grep -q "$REPO" "$CONTENTS/Resources/services.json"; then
        echo "FATAL: services.json still contains the build machine's path ($REPO)." >&2
        echo "       Those services would not start on a buyer's Mac." >&2
        exit 1
    fi
    SVC_COUNT="$(python3 -c 'import json,sys;print(len(json.load(open(sys.argv[1]))))' "$CONTENTS/Resources/services.json" 2>/dev/null || echo '?')"
    echo "==> services.json written ($SVC_COUNT services, no build-machine paths)"
else
    echo "FATAL: node not found — cannot generate Resources/services.json." >&2
    echo "       The shipped app would have no fleet to start on a buyer's Mac." >&2
    exit 1
fi

# --- optional validation ---------------------------------------------------
if [ "$VALIDATE" -eq 1 ]; then
    if command -v plutil >/dev/null 2>&1; then
        plutil -lint "$CONTENTS/Info.plist"
    else
        echo "build_app.sh: --validate requested but plutil not available (non-macOS); skipping" >&2
    fi
fi

# --- bundle the relocatable Python runtime (W5-4) --------------------------
if [ "$WITH_PYTHON" -eq 1 ]; then
    echo "==> bundling Python runtime (W5-4)"
    BP_ARGS=(--app "$APP")
    [ -n "$PY_ARCH" ] && BP_ARGS+=(--arch "$PY_ARCH")
    bash "$PKG_DIR/bundle_python.sh" "${BP_ARGS[@]}"
fi

# --- no file in the app may need a newer macOS than the floor (D-34) -------
if [ "$WITH_PYTHON" -eq 1 ]; then
    echo "==> checking the macOS minimum of every Mach-O file"
    python3 "$PKG_DIR/verify/macho_minos.py" --app "$APP" || {
        echo "build_app.sh: the app needs a newer macOS than Info.plist promises (see the list above)" >&2; exit 1; }
fi

echo "==> done: $APP"
if [ "$WITH_PYTHON" -eq 1 ]; then
    echo "    NOTE: Python bundled. codesign=W5-7, notarize=W5-8."
else
    echo "    NOTE: unsigned skeleton, no Python (use --with-python for W5-4). codesign=W5-7, notarize=W5-8."
fi
