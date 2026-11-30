#!/usr/bin/env bash
set -euo pipefail

# Build reproducible macOS LocalCPA.app (and optional signed .dmg) using PyInstaller.
# Requires a build-only venv with PyInstaller installed (never added to runtime deps).
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-python3}"
"$PYTHON_BIN" -m PyInstaller --clean --noconfirm packaging/local_cpa.spec

APP_PATH="dist/LocalCPA.app"
echo "Built $APP_PATH"

# Smoke-test loopback startup without opening a browser
"$APP_PATH/Contents/MacOS/LocalCPA" --check-only

if [[ -n "${CODESIGN_IDENTITY:-}" ]]; then
  codesign --deep --force --options runtime --timestamp \
    --sign "$CODESIGN_IDENTITY" "$APP_PATH"
  codesign --verify --deep --strict --verbose=2 "$APP_PATH"
fi

if [[ "${BUILD_DMG:-0}" == "1" ]]; then
  DMG_PATH="dist/LocalCPA-0.5.0-macos.dmg"
  hdiutil create -volname "LocalCPA" -srcfolder "$APP_PATH" -ov -format UDZO "$DMG_PATH"
  shasum -a 256 "$DMG_PATH"
fi
