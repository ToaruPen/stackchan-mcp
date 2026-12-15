//! Child-process helpers shared by the gateway manager and the firmware flasher.
//!
//! GUI apps on macOS do not inherit the login shell's PATH, so tools that a
//! terminal user can run (`uv`, `stackchan-mcp`) are often invisible to a
//! Finder-launched app. [`augmented_path`] appends the usual install
//! locations so the same commands work from the desktop app.

use std::ffi::OsString;
use std::path::{Path, PathBuf};

use tokio::io::{AsyncRead, AsyncReadExt};
use tokio::process::Command;

/// PATH for child processes: the inherited PATH plus common tool locations.
pub fn augmented_path() -> OsString {
    let mut dirs: Vec<PathBuf> = std::env::var_os("PATH")
        .map(|p| std::env::split_paths(&p).collect())
        .unwrap_or_default();
    let mut extra: Vec<PathBuf> = Vec::new();
    if let Some(home) = dirs::home_dir() {
        extra.push(home.join(".local").join("bin"));
        extra.push(home.join(".cargo").join("bin"));
        extra.push(home.join(".t3").join("bin"));
    }
    if cfg!(target_os = "macos") {
        extra.push(PathBuf::from("/opt/homebrew/bin"));
        extra.push(PathBuf::from("/usr/local/bin"));
    }
    if cfg!(windows) {
        if let Some(local) = dirs::data_local_dir() {
            extra.push(local.join("Microsoft").join("WinGet").join("Links"));
        }
    }
    for dir in extra {
        if !dirs.contains(&dir) {
            dirs.push(dir);
        }
    }
    std::env::join_paths(dirs).unwrap_or_default()
}

/// Resolve `program` against [`augmented_path`]. Absolute paths are returned
/// as-is when they exist.
pub fn which(program: &str) -> Option<PathBuf> {
    let candidate = Path::new(program);
    if candidate.is_absolute() || program.contains('/') || program.contains('\\') {
        return candidate.exists().then(|| candidate.to_path_buf());
    }
    let exts: Vec<String> = if cfg!(windows) {
        vec![".exe".into(), ".cmd".into(), ".bat".into(), String::new()]
    } else {
        vec![String::new()]
    };
    for dir in std::env::split_paths(&augmented_path()) {
        for ext in &exts {
            let path = dir.join(format!("{program}{ext}"));
            if path.is_file() {
                return Some(path);
            }
        }
    }
    None
}

/// Build a command that does not flash a console window on Windows and runs
/// in its own process group on Unix (so the whole tree can be stopped).
pub fn background_command(program: &Path) -> Command {
    let mut cmd = Command::new(program);
    cmd.env("PATH", augmented_path());
    cmd.stdin(std::process::Stdio::null());
    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(unix)]
    {
        cmd.process_group(0);
    }
    cmd
}

/// On Windows, put `child` (and everything it later spawns) into a Job Object
/// that is killed when Studio exits for any reason, including a crash or a
/// Task Manager kill. Otherwise `uv run` -> python would keep the gateway's
/// ports and ownership lock after Studio is gone. On Unix the gateway runs in
/// its own process group and is stopped on normal exit only.
#[cfg(windows)]
pub fn bind_to_app_lifetime(child: &tokio::process::Child) {
    use std::sync::OnceLock;
    use windows_sys::Win32::Foundation::HANDLE;
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    // The job handle is intentionally never closed: the OS closes it when
    // Studio's process ends, which kills every process in the job.
    static JOB: OnceLock<usize> = OnceLock::new();
    let job = *JOB.get_or_init(|| unsafe {
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return 0;
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let ok = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const core::ffi::c_void,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        );
        if ok == 0 {
            return 0;
        }
        job as usize
    });
    if job == 0 {
        return;
    }
    if let Some(handle) = child.raw_handle() {
        unsafe {
            AssignProcessToJobObject(job as HANDLE, handle as HANDLE);
        }
    }
}

#[cfg(not(windows))]
pub fn bind_to_app_lifetime(_child: &tokio::process::Child) {}

/// Stop a process and every child it spawned (`uv run` → python).
pub async fn kill_tree(pid: u32, graceful_timeout: std::time::Duration, is_alive: impl Fn() -> bool) {
    #[cfg(windows)]
    {
        let _ = graceful_timeout;
        let _ = &is_alive;
        if let Some(taskkill) = which("taskkill") {
            let _ = background_command(&taskkill)
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status()
                .await;
        }
    }
    #[cfg(unix)]
    {
        let group = format!("-{pid}");
        let _ = Command::new("kill").args(["-TERM", "--", &group]).status().await;
        let deadline = tokio::time::Instant::now() + graceful_timeout;
        while is_alive() && tokio::time::Instant::now() < deadline {
            tokio::time::sleep(std::time::Duration::from_millis(100)).await;
        }
        if is_alive() {
            let _ = Command::new("kill").args(["-KILL", "--", &group]).status().await;
        }
    }
}

/// Read `reader` until EOF and call `on_line` for every line. Both `\n` and
/// `\r` end a line so progress output (esptool) shows up incrementally.
pub async fn read_lines<R, F>(mut reader: R, mut on_line: F)
where
    R: AsyncRead + Unpin,
    F: FnMut(String),
{
    let mut buf = [0u8; 4096];
    let mut pending: Vec<u8> = Vec::new();
    loop {
        let n = match reader.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => n,
        };
        for &b in &buf[..n] {
            if b == b'\n' || b == b'\r' {
                if !pending.is_empty() {
                    on_line(String::from_utf8_lossy(&pending).into_owned());
                    pending.clear();
                }
            } else {
                pending.push(b);
            }
        }
    }
    if !pending.is_empty() {
        on_line(String::from_utf8_lossy(&pending).into_owned());
    }
}
