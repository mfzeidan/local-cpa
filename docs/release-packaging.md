# LocalCPA Desktop Release & Packaging Guide (`v0.5.0`)

LocalCPA has **zero third-party core runtime dependencies** (`pyproject.toml` keeps `dependencies = []`), which makes producing small, deterministic, `IRC § 7216`-safe desktop bundles for macOS and Windows straightforward.

## Privacy & Licensing Checklist Before Every Binary Release

1. **Zero AGPL / Copyleft Dependencies:** Core LocalCPA is Apache-2.0 stdlib-only. Do **not** bundle `pymupdf` (AGPL) inside binary releases. If optional digital-PDF bank-statement parsing is included in a custom firm build, bundle only MIT-licensed `pdfplumber`.
2. **Strict `127.0.0.1` Binding:** `packaging/desktop_launcher.py` binds exclusively to `127.0.0.1` (default port `8742`, automatically falling back to an ephemeral loopback port if `8742` is occupied) and opens `http://127.0.0.1:<port>/` in the user's system browser.
3. **Zero Telemetry / Zero CDN:** All HTML/CSS/JS assets live inside `src/local_cpa/static/` and are served under a strict CSP with zero `'unsafe-inline'` and zero external network requests.
4. **Path-Confined `0600` Storage:** Client workspaces remain in `~/.local-cpa/books/<slug>/books.sqlite` (overridable via `LOCAL_CPA_HOME` or `--data-dir`).

---

## Reproducible Build (PyInstaller)

Install PyInstaller in an isolated **build-only** virtual environment (never add PyInstaller to `pyproject.toml` runtime dependencies):

```bash
python3 -m venv .venv-build
.venv-build/bin/pip install -e . pyinstaller>=6.10
```

### macOS (`.app` & optional `.dmg`)

```bash
PYTHON_BIN=.venv-build/bin/python bash packaging/build_macos.sh
```

- Output: `dist/LocalCPA.app` (Apple Silicon or Intel matching the build host; build on `arm64` and `x86_64` runners for separate arch artifacts or lipo universal2).
- Smoke test: `dist/LocalCPA.app/Contents/MacOS/LocalCPA --check-only` verifies server startup on `127.0.0.1` and exits cleanly.
- Optional signing & DMG:
  ```bash
  CODESIGN_IDENTITY="Developer ID Application: Your Firm (TEAMID)" \
  BUILD_DMG=1 \
  PYTHON_BIN=.venv-build/bin/python bash packaging/build_macos.sh
  ```
- Notarization (Apple Developer account):
  ```bash
  xcrun notarytool submit dist/LocalCPA-0.5.0-macos.dmg --keychain-profile "AC_PASSWORD" --wait
  xcrun stapler staple dist/LocalCPA-0.5.0-macos.dmg
  ```

### Windows (`.exe`)

```powershell
$env:PYTHON_BIN = ".\.venv-build\Scripts\python.exe"
.\packaging\build_windows.ps1
```

- Output: `dist\LocalCPA\LocalCPA.exe` (one-directory bundle avoiding antivirus false positives common with self-extracting `--onefile` archives).
- Smoke test: `dist\LocalCPA\LocalCPA.exe --check-only`.
- Optional Authenticode signing: set `WINDOWS_SIGN_CERT` and `WINDOWS_SIGN_PASSWORD` before running `build_windows.ps1`.

---

## Optional: BeeWare Briefcase Alternative

If you prefer native OS installers (`.pkg` / `.msi`) generated via BeeWare Briefcase, point Briefcase's app entrypoint to `packaging/desktop_launcher.py:main`, include `src/local_cpa/{static,prompts,merchant_pack.json}`, and keep `requires = []` empty so the bundle remains 100% pure-stdlib.
