# Desktop app (Windows)

A Tauri window around the existing web UI. You do not start a server: the app starts it when it opens and stops it when it closes.

## Architecture

- `desktop/src-tauri/` is the Tauri 2 shell (Rust). It picks a free loopback port, starts the frozen server `novel-review-server.exe serve --host 127.0.0.1 --port N --exit-with-parent` as a child process, waits until it answers, then shows it in a window.
- The server is the normal Python app frozen with PyInstaller (`desktop/server.spec`, entry `desktop/server_entry.py`). The UI is the existing one, served by it.
- The shell holds the server's stdin open. If the shell exits or crashes, the pipe closes and the server stops by itself. The server also runs in a Windows job object that kills its whole process tree (the PyInstaller bootloader, the real server, lncrawl) when the shell goes away, so a hung server or a download cannot outlive the app.
- Single instance: starting the app a second time focuses the first window. External links open in the default browser. Closing the window while a run is active asks for confirmation.
- `desktop/ui/` holds the start-up and error pages shown by the shell.

## Install

Run the installer from `desktop\src-tauri\target\release\bundle\nsis\` (produced by the build below). Prerequisites that remain:

- `lightnovel-crawler` installed with pipx and on `PATH`.
- `ANTHROPIC_API_KEY` set as a user environment variable (without it, runs download books with no AI review). The app inherits the environment of the process that launched it, so after setting a user variable, sign out and in (or restart Explorer) before launching from the Start menu.

## Data folder

Everything lives in `%APPDATA%\novel-review`, or in the folder named by `NOVEL_REVIEW_HOME` if that is set: `config.yaml`, `config.ru.yaml`, `novel_review.db`, `desktop.log` (shell) and `novel_review.log` (server). On first start, if `config.yaml` or `config.ru.yaml` is missing, each is created from `desktop/default-config.yaml` and `desktop/default-config.ru.yaml` with the library set to `<Documents>\novel-review-library`.

### Moving existing data

Close every instance (app, `novel-review serve`, running jobs), then copy from the old repo folder into the data folder:

```powershell
$dst = "$env:APPDATA\novel-review"
New-Item -ItemType Directory -Force $dst | Out-Null
Copy-Item config.yaml, novel_review.db, novel_review.db-wal, novel_review.db-shm $dst
```

(The `-wal` and `-shm` files may not exist; skip them if so.) Check the library paths in the copied `config.yaml`.

The Task Scheduler job (`docs/scheduling.md`) must use the same folder, for example `.\scripts\schedule-task.ps1 -WorkingDirectory "$env:APPDATA\novel-review"`. Otherwise scheduled runs and the app use different databases.

## Building

Prerequisites:

- Rust with the MSVC toolchain, and Visual Studio Build Tools (C++ workload).
- WebView2 runtime (present on current Windows 10/11).
- The Python venv in `.venv` with the desktop extra: `pip install -e ".[desktop]"`.
- The Tauri CLI: `cargo install tauri-cli --version "^2" --locked`.

```powershell
.\scripts\build-desktop.ps1                # release build + NSIS installer
.\scripts\build-desktop.ps1 -Debug         # debug exe only, no installer (fast)
.\scripts\build-desktop.ps1 -SkipServer    # reuse desktop\dist\novel-review-server.exe
```

If Windows answers `running scripts is disabled on this system`, run it this way. The bypass applies to that one run and changes no setting:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build-desktop.ps1
```

The script checks the prerequisites first, freezes the server with PyInstaller (about 80 s), copies it to `desktop\src-tauri\binaries\novel-review-server-x86_64-pc-windows-msvc.exe` (git-ignored), runs `cargo tauri build` and prints the output paths and sizes. Rebuild the server whenever Python code, templates or dependencies change.

## Debugging

Layers, from the outside in: the Tauri window, the shell (Rust), the frozen server, the Python app.

- Logs: `desktop.log` in the data folder records each start (time, port, server path) and the server's console output; `novel_review.log` is the app's own log.
- Reproduce outside the shell: run `novel-review serve` from the venv in a terminal and open it in a browser. By default it uses the config and database of the current folder, not the app's; to look at the app's data add `--config "$env:APPDATA\novel-review\config.yaml" --db "$env:APPDATA\novel-review\novel_review.db"` (before `serve`), or `cd` into the data folder. Most bugs are in the Python app or UI and show up there with a normal traceback.
- Dev mode with DevTools: from `desktop\src-tauri`, run `cargo tauri dev` (uses `binaries\...exe` if no installed server sits next to the exe). `cargo tauri dev`, `cargo build` and `cargo test` all need `desktop\src-tauri\binaries\novel-review-server-x86_64-pc-windows-msvc.exe` to exist (the build fails on a missing external binary). The build script creates it; without the script, freeze the server (the PyInstaller command in `scripts\build-desktop.ps1`) and copy `desktop\dist\novel-review-server.exe` there by hand.
- Inspecting a built app: start it with `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9333` set, then browse to http://127.0.0.1:9333/json and open the page's `devtoolsFrontendUrl`.
- Error page: shown when the server could not be started or did not answer within 30 s. It names the log file; read the end of `desktop.log`.
- Frozen-only problems: a missing template, data file or module appears only in the packaged server (the venv has it). Rebuild with the script and read `desktop.log` for the traceback; fix `desktop/server.spec` (hidden imports, data files).
- Closing the window during a run stops the server and its downloads; the server leaves the run paused, to be continued from the dashboard, and removes its lock as it exits (the next start does so too if it was killed).
- Shell-side failures (data folder, seed config, server did not start or answer) are also written to `desktop.log`, as lines starting `shell:`.

## Known limits

- Windows only; no tray icon.
- The confirm-on-close dialog and the external-link handling were not exercised by an automated test.
- The NSIS installer builds, installs per user (silent `/S` install checked) and starts the app with the frozen server (checked on 0.12.0). The uninstaller was not exercised.
- The confirm-on-close dialog asks "A run is in progress" whenever the run lock is held by a live process. A run started by Task Scheduler (`novel-review run`) holds the same lock, but closing the app does not stop it, so the wording is wrong in that case.
- If the server dies after start-up, the window shows a failed page, not the error page.
