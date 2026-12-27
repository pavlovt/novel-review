//! Desktop shell for Novel Review.
//!
//! Starts the frozen Python server (`novel-review-server.exe serve ...`) as a child process, waits
//! until it answers, then shows its web UI in a window. The child gets a stdin pipe that this process
//! holds open for its whole life: when the shell exits, even by crashing, the pipe closes and the
//! server (started with `--exit-with-parent`) stops by itself. As a backstop the child also lives in a
//! job object that kills its whole process tree when this process goes away or the app closes it:
//! the PyInstaller bootloader, the real server and the lncrawl processes a run starts.

use std::ffi::OsString;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use tauri::webview::{NewWindowResponse, PageLoadEvent};
use tauri::{Manager, RunEvent, Url, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_opener::OpenerExt;

const WINDOW_LABEL: &str = "main";
const SIDECAR_NAME: &str = "novel-review-server.exe";
/// Name of the sidecar in `binaries/` (Tauri's `externalBin` naming), used by dev runs.
const SIDECAR_DEV_NAME: &str = "novel-review-server-x86_64-pc-windows-msvc.exe";
const SEED_NAME: &str = "default-config.yaml";
const SEED_RU_NAME: &str = "default-config.ru.yaml";
const LIBRARY_PLACEHOLDER: &str = "@LIBRARY_DIR@";
const START_TIMEOUT: Duration = Duration::from_secs(30);
const STOP_GRACE: Duration = Duration::from_secs(5);
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

// ---------------------------------------------------------------------------------------------
// Pure helpers (unit tested)
// ---------------------------------------------------------------------------------------------

/// `NOVEL_REVIEW_HOME` if set and non-empty, else `%APPDATA%\novel-review`.
fn data_dir_from(home_env: Option<OsString>, appdata: Option<OsString>) -> Option<PathBuf> {
    match home_env.filter(|v| !v.is_empty()) {
        Some(home) => Some(PathBuf::from(home)),
        None => appdata
            .filter(|v| !v.is_empty())
            .map(|a| PathBuf::from(a).join("novel-review")),
    }
}

/// Binds a loopback port, reads it and releases it again.
fn pick_free_port() -> std::io::Result<u16> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
    Ok(listener.local_addr()?.port())
}

/// `{"active": true}` -> true; anything else (false, other JSON, garbage) -> false.
fn parse_run_active(body: &str) -> bool {
    serde_json::from_str::<serde_json::Value>(body)
        .ok()
        .and_then(|v| v.get("active").and_then(|a| a.as_bool()))
        .unwrap_or(false)
}

/// Unix seconds, 0 if the clock is before 1970.
fn now_secs() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// Appends one line to the log file. Best effort: the log is for debugging, so a failure to write
/// it must not turn into another error.
fn append_log(log_path: &Path, line: &str) {
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(log_path) {
        let _ = writeln!(f, "{} | shell: {line}", format_utc(now_secs()));
    }
}

/// Splits a raw HTTP response into its status code and body.
fn parse_http_response(raw: &str) -> Option<(u16, &str)> {
    let (head, body) = raw.split_once("\r\n\r\n")?;
    let status = head.lines().next()?.split_whitespace().nth(1)?.parse().ok()?;
    Some((status, body))
}

#[derive(Debug, PartialEq, Eq)]
enum Nav {
    /// Navigate inside the window.
    Allow,
    /// Block, and open in the default browser instead.
    External,
    /// Block silently.
    Deny,
}

/// Decides what to do with a navigation. Only the local server and the app's own pages stay inside
/// the window; other web links go to the default browser.
fn nav_decision(url: &Url, port: u16) -> Nav {
    match url.scheme() {
        "tauri" => Nav::Allow,
        "about" => {
            if url.as_str() == "about:blank" {
                Nav::Allow
            } else {
                Nav::Deny
            }
        }
        "http" | "https" => {
            let host = url.host_str().unwrap_or("");
            let plain_http = url.scheme() == "http";
            // WebView2 serves the app's own pages only for exactly http://tauri.localhost/ (default
            // port); another port or https would reach whatever listens on loopback.
            let own_page = plain_http && host == "tauri.localhost" && url.port().is_none();
            let own_server = plain_http && host == "127.0.0.1" && url.port() == Some(port);
            if own_page || own_server {
                Nav::Allow
            } else {
                Nav::External
            }
        }
        _ => Nav::Deny,
    }
}

/// Builds the absolute URL for the bundled error page with escaped `msg` and `log` parameters.
fn error_page_url(message: &str, log_path: &Path) -> Url {
    let base = if cfg!(windows) {
        "http://tauri.localhost/error.html"
    } else {
        "tauri://localhost/error.html"
    };
    let mut url = Url::parse(base).expect("static error page URL is valid");
    url.query_pairs_mut()
        .append_pair("msg", message)
        .append_pair("log", &log_path.display().to_string());
    url
}

/// Copies the bundled seed config to `dest` unless `dest` exists. Returns whether it was written.
/// `@LIBRARY_DIR@` in the seed is replaced by `library_dir` (the seed quotes it with single quotes).
fn seed_config(dest: &Path, seed: &Path, library_dir: &str) -> std::io::Result<bool> {
    if dest.exists() {
        return Ok(false);
    }
    let text = fs::read_to_string(seed)?.replace(LIBRARY_PLACEHOLDER, &library_dir.replace('\'', "''"));
    // create_new: never overwrite, even if the file appeared in the meantime.
    match OpenOptions::new().write(true).create_new(true).open(dest) {
        Ok(mut f) => {
            f.write_all(text.as_bytes())?;
            Ok(true)
        }
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => Ok(false),
        Err(e) => Err(e),
    }
}

/// The server executable: the sibling of the app executable (installed layout); in dev runs from the
/// source tree, `binaries/` as a fallback.
fn sidecar_path(exe_dir: &Path, manifest_dir: &Path) -> PathBuf {
    let sibling = exe_dir.join(SIDECAR_NAME);
    if !sibling.exists() && exe_dir.starts_with(manifest_dir) {
        let dev = manifest_dir.join("binaries").join(SIDECAR_DEV_NAME);
        if dev.exists() {
            return dev;
        }
    }
    sibling
}

/// `YYYY-MM-DD HH:MM:SS UTC` from Unix seconds.
fn format_utc(secs: u64) -> String {
    let (days, rem) = (secs / 86_400, secs % 86_400);
    // Civil-from-days (Howard Hinnant), valid for dates after 1970.
    let z = days as i64 + 719_468;
    let era = z / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02} {:02}:{:02}:{:02} UTC",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

// ---------------------------------------------------------------------------------------------
// Server process
// ---------------------------------------------------------------------------------------------

/// A Windows job object that kills every process in it when its last handle closes (when this
/// process dies, or when the `Job` is dropped).
#[cfg(windows)]
mod job {
    use std::ffi::c_void;
    use std::io;
    use std::os::windows::io::AsRawHandle;
    use std::process::Child;
    use std::ptr::null;

    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    #[derive(Debug)]
    pub struct Job(HANDLE);

    // SAFETY: a job handle is just a kernel object reference; any thread may use or close it.
    unsafe impl Send for Job {}
    unsafe impl Sync for Job {}

    impl Job {
        /// Creates a kill-on-close job and puts `child` (and so its future children) into it.
        pub fn for_child(child: &Child) -> Result<Job, String> {
            let err = |what: &str| format!("{what} failed: {}", io::Error::last_os_error());
            // SAFETY: plain Win32 calls with valid arguments; `info` outlives the call and its size
            // is passed with it; the child handle is valid while `child` is borrowed.
            unsafe {
                let handle = CreateJobObjectW(null(), null());
                if handle.is_null() {
                    return Err(err("CreateJobObject"));
                }
                let job = Job(handle); // from here on, Drop closes the handle on every error path
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                if SetInformationJobObject(
                    handle,
                    JobObjectExtendedLimitInformation,
                    std::ptr::from_ref(&info).cast::<c_void>(),
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                ) == 0
                {
                    return Err(err("SetInformationJobObject"));
                }
                if AssignProcessToJobObject(handle, child.as_raw_handle() as HANDLE) == 0 {
                    return Err(err("AssignProcessToJobObject"));
                }
                Ok(job)
            }
        }

        /// How many processes are alive in the job.
        #[cfg(test)]
        pub fn active_processes(&self) -> u32 {
            use windows_sys::Win32::System::JobObjects::{
                JobObjectBasicAccountingInformation, QueryInformationJobObject,
                JOBOBJECT_BASIC_ACCOUNTING_INFORMATION,
            };
            // SAFETY: the buffer is a correctly sized, zeroed output struct.
            unsafe {
                let mut info: JOBOBJECT_BASIC_ACCOUNTING_INFORMATION = std::mem::zeroed();
                let ok = QueryInformationJobObject(
                    self.0,
                    JobObjectBasicAccountingInformation,
                    std::ptr::from_mut(&mut info).cast::<c_void>(),
                    std::mem::size_of::<JOBOBJECT_BASIC_ACCOUNTING_INFORMATION>() as u32,
                    std::ptr::null_mut(),
                );
                assert!(ok != 0, "QueryInformationJobObject failed");
                info.ActiveProcesses
            }
        }
    }

    impl Drop for Job {
        fn drop(&mut self) {
            // SAFETY: we own the handle and close it once; this kills what is still in the job.
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

/// Without job objects (not Windows) the shell relies on the stdin pipe alone.
#[cfg(not(windows))]
mod job {
    use std::process::Child;

    #[derive(Debug)]
    pub struct Job;

    impl Job {
        pub fn for_child(_child: &Child) -> Result<Job, String> {
            Err("job objects exist only on Windows".to_string())
        }
    }
}

use job::Job;

/// State kept for the life of the app.
struct Server {
    port: u16,
    log_path: PathBuf,
    child: Mutex<Option<Child>>,
    /// Kills the server's whole process tree when dropped; the backstop behind the graceful stop.
    job: Mutex<Option<Job>>,
    /// Held open on purpose; dropping it tells the server to exit.
    stdin: Mutex<Option<ChildStdin>>,
    closing: AtomicBool,
    /// Set once the splash page has finished loading; navigating earlier is overridden by that load.
    splash_loaded: AtomicBool,
}

/// Minimal HTTP/1.0 GET on loopback. Returns the status code and the body.
fn http_get(port: u16, path: &str, timeout: Duration) -> std::io::Result<(u16, String)> {
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let mut stream = TcpStream::connect_timeout(&addr, timeout)?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;
    let request = format!("GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
    stream.write_all(request.as_bytes())?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw)?;
    let text = String::from_utf8_lossy(&raw);
    parse_http_response(&text)
        .map(|(status, body)| (status, body.to_string()))
        .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::InvalidData, "not an HTTP response"))
}

/// Starts the server child. Its output is appended to the log file.
fn spawn_server(
    sidecar: &Path,
    data_dir: &Path,
    log_path: &Path,
    port: u16,
) -> Result<(Child, ChildStdin, Option<Job>), String> {
    let mut log = OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_path)
        .map_err(|e| format!("Cannot open the log file {}: {e}", log_path.display()))?;
    let _ = writeln!(log, "=== {} | port {port} | server {} ===", format_utc(now_secs()), sidecar.display());
    let log_err = log.try_clone().map_err(|e| format!("Cannot use the log file: {e}"))?;

    let mut cmd = Command::new(sidecar);
    cmd.args(["serve", "--host", "127.0.0.1", "--port", &port.to_string(), "--exit-with-parent"])
        .current_dir(data_dir)
        // The log is a file, so Python would otherwise fall back to a legacy code page.
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .stdin(Stdio::piped())
        .stdout(Stdio::from(log))
        .stderr(Stdio::from(log_err));
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Could not start the server {}: {e}", sidecar.display()))?;
    // Put it in the job right away. The PyInstaller bootloader needs over a second to unpack before it
    // starts the real server, so nothing of the tree has escaped yet. Not fatal if it fails: the stdin
    // pipe still stops a healthy server.
    let job = match Job::for_child(&child) {
        Ok(job) => Some(job),
        Err(e) => {
            append_log(log_path, &format!("warning: the server is not in a job object ({e}); a hung server would outlive the app"));
            None
        }
    };
    let stdin = child.stdin.take().ok_or("The server's stdin pipe is missing")?;
    Ok((child, stdin, job))
}

/// Waits until `GET /` answers, the child dies, or the timeout passes.
fn wait_until_ready(server: &Server) -> Result<(), String> {
    let deadline = Instant::now() + START_TIMEOUT;
    loop {
        if let Some(child) = server.child.lock().unwrap().as_mut() {
            if let Ok(Some(status)) = child.try_wait() {
                return Err(format!("The server exited during start-up ({status})."));
            }
        }
        if let Ok((status, _)) = http_get(server.port, "/", Duration::from_secs(2)) {
            if (200..400).contains(&status) {
                return Ok(());
            }
        }
        if Instant::now() >= deadline {
            return Err(format!("The server did not answer within {} seconds.", START_TIMEOUT.as_secs()));
        }
        thread::sleep(Duration::from_millis(200));
    }
}

/// Stops the child: close its stdin, give it a moment to exit, then kill it, then close the job so
/// anything that survived (the real server behind the bootloader, lncrawl) dies too. Only touches
/// what this process spawned.
fn stop_server(server: &Server) {
    drop(server.stdin.lock().unwrap().take());
    if let Some(mut child) = server.child.lock().unwrap().take() {
        let deadline = Instant::now() + STOP_GRACE;
        let mut exited = false;
        while Instant::now() < deadline {
            if !matches!(child.try_wait(), Ok(None)) {
                exited = true;
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }
        if !exited {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
    drop(server.job.lock().unwrap().take());
}

// ---------------------------------------------------------------------------------------------
// App wiring
// ---------------------------------------------------------------------------------------------

fn resolve_seed(app: &tauri::AppHandle, name: &str) -> PathBuf {
    app.path()
        .resource_dir()
        .map(|d| d.join(name))
        .ok()
        .filter(|p| p.exists())
        .unwrap_or_else(|| Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join(name))
}

fn show_error_page(app: &tauri::AppHandle, message: &str, log_path: &Path) {
    // The page says the details are in the log, and a release build has no console for eprintln.
    append_log(log_path, &format!("error: {message}"));
    let Some(win) = app.get_webview_window(WINDOW_LABEL) else { return };
    let url = error_page_url(message, log_path);
    if let Err(e) = win.navigate(url) {
        eprintln!("cannot show the error page: {e}");
    }
}

fn focus_main(app: &tauri::AppHandle) {
    if let Some(w) = app.get_webview_window(WINDOW_LABEL) {
        let _ = w.unminimize();
        let _ = w.show();
        let _ = w.set_focus();
    }
}

/// Closing asks first when a run is in progress. Runs on its own thread: it blocks on the network
/// and on a dialog.
fn request_close(window: tauri::Window) {
    let server = window.state::<Server>();
    if server.closing.swap(true, Ordering::SeqCst) {
        return; // a close is already being handled
    }
    let port = server.port;
    thread::spawn(move || {
        let active = http_get(port, "/run-active", Duration::from_secs(2))
            .map(|(status, body)| status == 200 && parse_run_active(&body))
            .unwrap_or(false);
        let proceed = !active
            || window
                .dialog()
                .message(
                    "A run is in progress. Closing pauses it; press Continue on the dashboard to go on \
                     the next time. Close anyway?",
                )
                .title("Novel Review")
                .kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::YesNo)
                .parent(&window)
                .blocking_show();
        if proceed {
            let _ = window.destroy(); // ends the app; the server is stopped on RunEvent::Exit
        } else {
            window.state::<Server>().closing.store(false, Ordering::SeqCst);
        }
    });
}

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| focus_main(app)))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == WINDOW_LABEL {
                    api.prevent_close();
                    request_close(window.clone());
                }
            }
        })
        .setup(|app| {
            let handle = app.handle().clone();

            // 1. Data folder and seed config.
            let data_dir = data_dir_from(std::env::var_os("NOVEL_REVIEW_HOME"), std::env::var_os("APPDATA"))
                .unwrap_or_else(|| std::env::temp_dir().join("novel-review"));
            let log_path = data_dir.join("desktop.log");
            let mut problem: Option<String> = fs::create_dir_all(&data_dir)
                .err()
                .map(|e| format!("Cannot create the data folder {}: {e}", data_dir.display()));

            if problem.is_none() {
                let library = app
                    .path()
                    .document_dir()
                    .unwrap_or_else(|_| data_dir.clone())
                    .join("novel-review-library");
                let library_str = library.display().to_string();
                for (dest_name, seed_name) in [("config.yaml", SEED_NAME), ("config.ru.yaml", SEED_RU_NAME)] {
                    let seed = resolve_seed(&handle, seed_name);
                    if let Err(e) = seed_config(&data_dir.join(dest_name), &seed, &library_str) {
                        problem = Some(format!("Cannot create {dest_name} from {}: {e}", seed.display()));
                        break;
                    }
                }
            }

            // 2. Server child.
            let port = pick_free_port().unwrap_or_else(|e| {
                problem.get_or_insert(format!("Cannot find a free local port: {e}"));
                0
            });
            let (mut child, mut stdin, mut job) = (None, None, None);
            if problem.is_none() {
                let exe_dir = std::env::current_exe()
                    .ok()
                    .and_then(|p| p.parent().map(Path::to_path_buf))
                    .unwrap_or_default();
                let sidecar = sidecar_path(&exe_dir, Path::new(env!("CARGO_MANIFEST_DIR")));
                match spawn_server(&sidecar, &data_dir, &log_path, port) {
                    Ok((c, s, j)) => (child, stdin, job) = (Some(c), Some(s), j),
                    Err(e) => problem = Some(e),
                }
            }
            app.manage(Server {
                port,
                log_path: log_path.clone(),
                child: Mutex::new(child),
                job: Mutex::new(job),
                stdin: Mutex::new(stdin),
                closing: AtomicBool::new(false),
                splash_loaded: AtomicBool::new(false),
            });

            // 3. Window: splash first, the server's UI once it answers.
            let nav_handle = handle.clone();
            let new_window_handle = handle.clone();
            WebviewWindowBuilder::new(app, WINDOW_LABEL, WebviewUrl::App("index.html".into()))
                .title("Novel Review")
                .inner_size(1280.0, 860.0)
                .min_inner_size(900.0, 600.0)
                .on_page_load(|win, payload| {
                    let splash = payload.url().host_str() == Some("tauri.localhost");
                    if splash && matches!(payload.event(), PageLoadEvent::Finished) {
                        if let Some(server) = win.try_state::<Server>() {
                            server.splash_loaded.store(true, Ordering::SeqCst);
                        }
                    }
                })
                .on_navigation(move |url| match nav_decision(url, port) {
                    Nav::Allow => true,
                    Nav::External => {
                        let _ = nav_handle.opener().open_url(url.as_str(), None::<&str>);
                        false
                    }
                    Nav::Deny => false,
                })
                // Links with target=_blank / window.open never get a window of their own.
                .on_new_window(move |url, _features| {
                    match nav_decision(&url, port) {
                        Nav::Allow => {
                            if let Some(win) = new_window_handle.get_webview_window(WINDOW_LABEL) {
                                let _ = win.navigate(url);
                            }
                        }
                        Nav::External => {
                            let _ = new_window_handle.opener().open_url(url.as_str(), None::<&str>);
                        }
                        Nav::Deny => {}
                    }
                    NewWindowResponse::Deny
                })
                .build()?;

            thread::spawn(move || {
                let server = handle.state::<Server>();
                let result = match problem {
                    Some(p) => Err(p),
                    None => wait_until_ready(&server),
                };
                let splash_deadline = Instant::now() + Duration::from_secs(5);
                while !server.splash_loaded.load(Ordering::SeqCst) && Instant::now() < splash_deadline {
                    thread::sleep(Duration::from_millis(20));
                }
                match result {
                    Ok(()) => {
                        if let Some(win) = handle.get_webview_window(WINDOW_LABEL) {
                            let url: Url = format!("http://127.0.0.1:{}/", server.port).parse().unwrap();
                            if let Err(e) = win.navigate(url) {
                                show_error_page(&handle, &format!("Cannot open the UI: {e}"), &server.log_path);
                            }
                        }
                    }
                    Err(message) => show_error_page(&handle, &message, &server.log_path),
                }
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building the application");

    app.run(|handle, event| {
        if let RunEvent::Exit = event {
            if let Some(server) = handle.try_state::<Server>() {
                stop_server(&server);
            }
        }
    });
}

// ---------------------------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("nr-test-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn url(s: &str) -> Url {
        s.parse().unwrap()
    }

    #[test]
    fn data_dir_prefers_the_env_override() {
        let got = data_dir_from(Some("D:\\data".into()), Some("C:\\Users\\x\\AppData\\Roaming".into()));
        assert_eq!(got, Some(PathBuf::from("D:\\data")));
    }

    #[test]
    fn data_dir_defaults_to_appdata() {
        let got = data_dir_from(None, Some("C:\\Roaming".into()));
        assert_eq!(got, Some(PathBuf::from("C:\\Roaming").join("novel-review")));
        // an empty override counts as unset
        let got = data_dir_from(Some("".into()), Some("C:\\Roaming".into()));
        assert_eq!(got, Some(PathBuf::from("C:\\Roaming").join("novel-review")));
        assert_eq!(data_dir_from(None, None), None);
    }

    #[test]
    fn free_port_is_usable() {
        let port = pick_free_port().unwrap();
        assert!(port > 0);
        TcpListener::bind((Ipv4Addr::LOCALHOST, port)).unwrap();
    }

    #[test]
    fn run_active_body_is_parsed() {
        assert!(parse_run_active("{\"active\": true}"));
        assert!(parse_run_active("{\"active\":true}"));
        assert!(!parse_run_active("{\"active\": false}"));
        assert!(!parse_run_active("{\"active\": \"yes\"}"));
        assert!(!parse_run_active("{}"));
        assert!(!parse_run_active("garbage"));
        assert!(!parse_run_active(""));
    }

    #[test]
    fn http_response_is_split() {
        let raw = "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\r\n{\"active\":true}";
        assert_eq!(parse_http_response(raw), Some((200, "{\"active\":true}")));
        assert_eq!(parse_http_response("HTTP/1.0 503 Busy\r\n\r\n"), Some((503, "")));
        assert_eq!(parse_http_response("nonsense"), None);
    }

    #[test]
    fn http_get_talks_to_a_local_server() {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let t = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let mut request = Vec::new();
            let mut buf = [0u8; 512];
            while !request.ends_with(b"\r\n\r\n") {
                let n = s.read(&mut buf).unwrap();
                assert!(n > 0, "client closed before finishing the request");
                request.extend_from_slice(&buf[..n]);
            }
            assert!(String::from_utf8_lossy(&request).starts_with("GET /run-active HTTP/1.0"));
            s.write_all(b"HTTP/1.0 200 OK\r\n\r\n{\"active\": true}").unwrap();
        });
        let (status, body) = http_get(port, "/run-active", Duration::from_secs(2)).unwrap();
        t.join().unwrap();
        assert_eq!(status, 200);
        assert!(parse_run_active(&body));
    }

    #[test]
    fn navigation_stays_local_or_goes_to_the_browser() {
        let port = 5555;
        assert_eq!(nav_decision(&url("http://127.0.0.1:5555/"), port), Nav::Allow);
        assert_eq!(nav_decision(&url("http://127.0.0.1:5555/candidates?x=1"), port), Nav::Allow);
        assert_eq!(nav_decision(&url("tauri://localhost/index.html"), port), Nav::Allow);
        assert_eq!(nav_decision(&url("http://tauri.localhost/error.html?msg=a"), port), Nav::Allow);
        // WebView2 maps only the default-port http origin to the app's pages
        assert_eq!(nav_decision(&url("https://tauri.localhost/"), port), Nav::External);
        assert_eq!(nav_decision(&url("http://tauri.localhost:9999/"), port), Nav::External);
        assert_eq!(nav_decision(&url("http://tauri.localhost:5555/"), port), Nav::External);
        assert_eq!(nav_decision(&url("about:blank"), port), Nav::Allow);
        // another port or host on loopback is not our server
        assert_eq!(nav_decision(&url("http://127.0.0.1:6000/"), port), Nav::External);
        assert_eq!(nav_decision(&url("http://localhost:5555/"), port), Nav::External);
        assert_eq!(nav_decision(&url("https://127.0.0.1:5555/"), port), Nav::External);
        assert_eq!(nav_decision(&url("https://example.com/novel/1"), port), Nav::External);
        assert_eq!(nav_decision(&url("http://example.com/"), port), Nav::External);
        // a lookalike host must not pass
        assert_eq!(nav_decision(&url("http://tauri.localhost.evil.com/"), port), Nav::External);
        assert_eq!(nav_decision(&url("file:///C:/Windows/win.ini"), port), Nav::Deny);
        assert_eq!(nav_decision(&url("javascript:alert(1)"), port), Nav::Deny);
        assert_eq!(nav_decision(&url("about:srcdoc"), port), Nav::Deny);
    }

    #[test]
    fn seed_config_copies_once_and_never_overwrites() {
        let dir = scratch("seed");
        let seed = dir.join("default-config.yaml");
        fs::write(&seed, "download:\n  library_dir: '@LIBRARY_DIR@'\n").unwrap();
        let dest = dir.join("config.yaml");

        assert!(seed_config(&dest, &seed, "C:\\Docs\\it's").unwrap());
        assert_eq!(fs::read_to_string(&dest).unwrap(), "download:\n  library_dir: 'C:\\Docs\\it''s'\n");

        fs::write(&dest, "mine").unwrap();
        assert!(!seed_config(&dest, &seed, "C:\\Docs").unwrap());
        assert_eq!(fs::read_to_string(&dest).unwrap(), "mine");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn seed_config_reports_a_missing_seed() {
        let dir = scratch("noseed");
        assert!(seed_config(&dir.join("config.yaml"), &dir.join("absent.yaml"), "x").is_err());
        assert!(!dir.join("config.yaml").exists());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn seed_config_seeds_en_and_ru_independently() {
        let dir = scratch("seed-both");
        let seed_en = dir.join(SEED_NAME);
        let seed_ru = dir.join(SEED_RU_NAME);
        fs::write(&seed_en, "language: en\nlibrary_dir: '@LIBRARY_DIR@'\n").unwrap();
        fs::write(&seed_ru, "language: ru\nlibrary_dir: '@LIBRARY_DIR@'\n").unwrap();

        let data = dir.join("data");
        fs::create_dir_all(&data).unwrap();
        let dest_en = data.join("config.yaml");
        let dest_ru = data.join("config.ru.yaml");

        // Pre-existing config.yaml must stay untouched while config.ru.yaml gets seeded.
        fs::write(&dest_en, "existing-en").unwrap();
        assert!(!seed_config(&dest_en, &seed_en, "C:\\Lib").unwrap());
        assert!(seed_config(&dest_ru, &seed_ru, "C:\\Lib").unwrap());
        assert_eq!(fs::read_to_string(&dest_en).unwrap(), "existing-en");
        assert_eq!(fs::read_to_string(&dest_ru).unwrap(), "language: ru\nlibrary_dir: 'C:\\Lib'\n");

        // Second pass leaves both files untouched.
        assert!(!seed_config(&dest_en, &seed_en, "C:\\Other").unwrap());
        assert!(!seed_config(&dest_ru, &seed_ru, "C:\\Other").unwrap());
        assert_eq!(fs::read_to_string(&dest_ru).unwrap(), "language: ru\nlibrary_dir: 'C:\\Lib'\n");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn error_page_url_builds_allowed_absolute_url_with_escaped_query() {
        let msg = "bad & broken = \"quoted\" 100%";
        let log = Path::new("C:\\Users\\test user\\AppData\\novel-review\\desktop.log");
        let url = error_page_url(msg, log);
        if cfg!(windows) {
            assert_eq!(url.scheme(), "http");
            assert_eq!(url.host_str(), Some("tauri.localhost"));
        } else {
            assert_eq!(url.scheme(), "tauri");
            assert_eq!(url.host_str(), Some("localhost"));
        }
        assert_eq!(url.path(), "/error.html");
        let pairs: std::collections::HashMap<String, String> = url.query_pairs().into_owned().collect();
        assert_eq!(pairs.get("msg").map(String::as_str), Some(msg));
        assert_eq!(pairs.get("log").map(String::as_str), Some(log.to_str().unwrap()));
        assert_eq!(nav_decision(&url, 5555), Nav::Allow);
    }

    #[test]
    fn sidecar_is_the_sibling_or_the_dev_binary() {
        let manifest = scratch("manifest");
        let target = manifest.join("target").join("debug");
        fs::create_dir_all(&target).unwrap();
        fs::create_dir_all(manifest.join("binaries")).unwrap();
        fs::write(manifest.join("binaries").join(SIDECAR_DEV_NAME), "x").unwrap();

        // inside the source tree, no sibling: dev fallback
        assert_eq!(sidecar_path(&target, &manifest), manifest.join("binaries").join(SIDECAR_DEV_NAME));
        // the sibling wins when present
        fs::write(target.join(SIDECAR_NAME), "x").unwrap();
        assert_eq!(sidecar_path(&target, &manifest), target.join(SIDECAR_NAME));
        // outside the source tree: never the dev binary
        let elsewhere = scratch("elsewhere");
        assert_eq!(sidecar_path(&elsewhere, &manifest), elsewhere.join(SIDECAR_NAME));
        let _ = fs::remove_dir_all(&manifest);
        let _ = fs::remove_dir_all(&elsewhere);
    }

    #[test]
    fn utc_timestamp_format() {
        assert_eq!(format_utc(0), "1970-01-01 00:00:00 UTC");
        assert_eq!(format_utc(1_709_210_096), "2024-02-29 12:34:56 UTC");
    }

    #[test]
    fn spawn_failure_names_the_missing_sidecar() {
        let dir = scratch("spawn");
        let err = spawn_server(&dir.join("missing.exe"), &dir, &dir.join("desktop.log"), 1).unwrap_err();
        assert!(err.contains("missing.exe"), "{err}");
        let log = fs::read_to_string(dir.join("desktop.log")).unwrap();
        assert!(log.contains("port 1"), "{log}");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn append_log_adds_a_timestamped_line_and_ignores_failures() {
        let dir = scratch("log");
        let log = dir.join("desktop.log");
        append_log(&log, "first");
        append_log(&log, "second");
        let text = fs::read_to_string(&log).unwrap();
        let lines: Vec<&str> = text.lines().collect();
        assert_eq!(lines.len(), 2, "{text}");
        assert!(lines[0].contains("UTC | shell: first"), "{text}");
        assert!(lines[1].ends_with("shell: second"), "{text}");
        // an unwritable path must not panic
        append_log(&dir.join("no-such-dir").join("desktop.log"), "lost");
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    fn sleeper() -> Child {
        // ping -n 60 runs for about a minute and ignores stdin
        let mut cmd = Command::new("cmd");
        cmd.args(["/C", "ping -n 60 127.0.0.1 > nul"]).stdin(Stdio::null()).stdout(Stdio::null());
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        cmd.spawn().unwrap()
    }

    #[cfg(windows)]
    fn wait_for_exit(child: &mut Child, limit: Duration) -> bool {
        let deadline = Instant::now() + limit;
        while Instant::now() < deadline {
            if child.try_wait().unwrap().is_some() {
                return true;
            }
            thread::sleep(Duration::from_millis(50));
        }
        false
    }

    #[cfg(windows)]
    #[test]
    fn closing_the_job_kills_the_child_and_its_children() {
        let mut child = sleeper();
        let job = Job::for_child(&child).expect("job");
        // cmd.exe plus the ping it starts; give the grandchild a moment to appear
        let deadline = Instant::now() + Duration::from_secs(5);
        while job.active_processes() < 2 && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(50));
        }
        assert!(job.active_processes() >= 2, "the grandchild must be in the job too");
        assert!(child.try_wait().unwrap().is_none(), "still running while the job is open");
        drop(job);
        assert!(wait_for_exit(&mut child, Duration::from_secs(5)), "closing the job must kill the child");
    }

    #[cfg(windows)]
    #[test]
    fn stop_server_kills_a_child_that_ignores_stdin_and_drops_the_job() {
        let child = sleeper();
        let job = Job::for_child(&child).expect("job");
        let server = Server {
            port: 0,
            log_path: PathBuf::new(),
            child: Mutex::new(Some(child)),
            job: Mutex::new(Some(job)),
            stdin: Mutex::new(None),
            closing: AtomicBool::new(false),
            splash_loaded: AtomicBool::new(false),
        };
        let started = Instant::now();
        stop_server(&server);
        assert!(started.elapsed() >= STOP_GRACE, "it waits the grace period before killing");
        assert!(server.child.lock().unwrap().is_none());
        assert!(server.job.lock().unwrap().is_none());
    }
}
