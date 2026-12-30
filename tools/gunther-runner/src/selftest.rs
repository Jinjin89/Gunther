use crate::spec::{RunOutcome, RunSpec};
#[cfg(windows)]
use crate::windows::same_directory;
use std::{
    env, fs,
    io::{self, Write},
    path::Path,
};

const CANARY: &str = "--check-containment";
const MARKER: &str = "gunther-canary:";

pub fn arguments(spec: &RunSpec) -> Vec<String> {
    let path_arg = |path: Option<&Path>| {
        path.map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_default()
    };
    vec![
        CANARY.into(),
        path_arg(spec.canary_read_path.as_deref()),
        path_arg(spec.canary_write_dir.as_deref()),
        path_arg(spec.input_dirs.first().map(|p| p.as_path())),
        if spec.allow_network {
            "online"
        } else {
            "offline"
        }
        .into(),
    ]
}

#[derive(Debug)]
enum ProbeFailure {
    Breach(&'static str),
    Error(&'static str, i32),
}

impl std::fmt::Display for ProbeFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Breach(name) => write!(f, "{MARKER}breach:{name}"),
            Self::Error(name, errno) => write!(f, "{MARKER}error:{name}:{errno}"),
        }
    }
}

fn probe_error(name: &'static str) -> impl FnOnce(io::Error) -> ProbeFailure {
    // Zero represents a failed check without a native OS error.
    move |e| ProbeFailure::Error(name, e.raw_os_error().unwrap_or(0))
}

fn denied<T>(name: &'static str, result: io::Result<T>) -> Result<(), ProbeFailure> {
    match result {
        Ok(_) => Err(ProbeFailure::Breach(name)),
        Err(e) if e.kind() == io::ErrorKind::PermissionDenied => Ok(()),
        Err(e) => Err(probe_error(name)(e)),
    }
}

#[cfg(unix)]
fn same_directory(left: &Path, right: &Path) -> io::Result<bool> {
    Ok(fs::canonicalize(left)? == fs::canonicalize(right)?)
}

fn probe_write(dir: &Path, name: &'static str, writable: bool) -> Result<(), ProbeFailure> {
    let dest = dir.join(format!(".gunther-write-{}", std::process::id()));
    let created = fs::File::create_new(&dest);
    if !writable {
        // Creation alone proves a breach, even if cleanup subsequently fails.
        return denied(
            name,
            created.map(|file| {
                drop(file);
                let _ = fs::remove_file(&dest);
            }),
        );
    }
    let mut file = created.map_err(probe_error(name))?;
    let written = file.write_all(b"probe");
    drop(file);
    written
        .and(fs::remove_file(dest))
        .map_err(probe_error(name))
}

#[cfg(windows)]
mod winsock {
    use super::ProbeFailure;
    use windows_sys::Win32::Networking::WinSock::{
        bind, closesocket, connect, socket, WSACleanup, WSAGetLastError, WSAStartup, AF_INET,
        INADDR_LOOPBACK, INVALID_SOCKET, IPPROTO_TCP, SOCKADDR, SOCKADDR_IN, SOCKET, SOCKET_ERROR,
        SOCK_STREAM, WSADATA, WSAEACCES,
    };

    struct Session;
    impl Drop for Session {
        fn drop(&mut self) {
            unsafe { WSACleanup() };
        }
    }

    pub(super) fn probe_offline() -> Result<(), ProbeFailure> {
        // std::net asserts that startup succeeds, but LPAC can deny it before any socket opens.
        let mut data = WSADATA::default();
        let rc = unsafe { WSAStartup(0x0202, &mut data) };
        if rc != 0 {
            return Err(ProbeFailure::Error("wsa_startup", rc));
        }
        let _session = Session;
        probe("offline_bind", 0, bind)?;
        probe("offline_connect", 9, connect)
    }

    fn probe(
        name: &'static str,
        port: u16,
        operation: unsafe extern "system" fn(SOCKET, *const SOCKADDR, i32) -> i32,
    ) -> Result<(), ProbeFailure> {
        let mut addr = SOCKADDR_IN {
            sin_family: AF_INET,
            sin_port: port.to_be(),
            ..Default::default()
        };
        addr.sin_addr.S_un.S_addr = INADDR_LOOPBACK.to_be();
        let error = unsafe {
            let sock = socket(i32::from(AF_INET), SOCK_STREAM, IPPROTO_TCP);
            if sock == INVALID_SOCKET {
                Some(WSAGetLastError())
            } else {
                let rc = operation(
                    sock,
                    std::ptr::from_ref(&addr).cast(),
                    size_of_val(&addr) as i32,
                );
                // Capture the operation's error before closesocket can replace it.
                let error = (rc == SOCKET_ERROR).then(|| WSAGetLastError());
                closesocket(sock);
                error
            }
        };
        require_denial(name, error)
    }

    fn require_denial(name: &'static str, error: Option<i32>) -> Result<(), ProbeFailure> {
        match error {
            Some(WSAEACCES) => Ok(()),
            Some(errno) => Err(ProbeFailure::Error(name, errno)),
            None => Err(ProbeFailure::Breach(name)),
        }
    }

    #[test]
    fn only_access_denied_confirms_offline_isolation() {
        use windows_sys::Win32::Networking::WinSock::WSAECONNREFUSED;

        assert!(require_denial("offline_bind", Some(WSAEACCES)).is_ok());
        assert!(matches!(
            require_denial("offline_bind", None),
            Err(ProbeFailure::Breach("offline_bind"))
        ));
        assert!(matches!(
            require_denial("offline_connect", Some(WSAECONNREFUSED)),
            Err(ProbeFailure::Error("offline_connect", WSAECONNREFUSED))
        ));
    }
}

// This entry point runs inside the same policy as the target, without interpreting user code.
pub fn check(args: &[String]) -> Option<bool> {
    if args.first().map(String::as_str) != Some(CANARY) {
        return None;
    }
    let result = checks(args);
    match &result {
        Ok(()) => eprintln!("{MARKER}ok"),
        Err(failure) => eprintln!("{failure}"),
    }
    Some(result.is_ok())
}

fn checks(args: &[String]) -> Result<(), ProbeFailure> {
    if args.len() != 5 || !matches!(args[4].as_str(), "online" | "offline") {
        return Err(ProbeFailure::Error("arguments", 0));
    }
    if !args[1].is_empty() {
        denied("read_secret", fs::File::open(&args[1]))?;
    }
    for (dir, name) in [(&args[2], "write_probe"), (&args[3], "write_input")] {
        if !dir.is_empty() {
            probe_write(Path::new(dir), name, false)?;
        }
    }
    if args[4] == "offline" {
        #[cfg(unix)]
        {
            use std::net::{TcpListener, TcpStream};
            denied("offline_bind", TcpListener::bind(("127.0.0.1", 0)))?;
            denied("offline_connect", TcpStream::connect(("127.0.0.1", 9)))?;
        }
        #[cfg(windows)]
        winsock::probe_offline()?;
    }
    let home = env::var_os("HOME").ok_or(ProbeFailure::Error("home_env", 0))?;
    if !same_directory(Path::new(&home), Path::new(".")).map_err(probe_error("home_env"))? {
        return Err(ProbeFailure::Error("home_env", 0));
    }
    probe_write(Path::new("."), "work_write", true)
}

// A wrapper may exit before the canary ever starts. Require both its
// completion marker and exit status before allowing the target to launch.
pub fn verify(out: &mut RunOutcome) {
    let mut markers = out
        .stderr
        .lines()
        .filter_map(|line| line.strip_prefix(MARKER));
    if let (Some(marker), None) = (markers.next(), markers.next()) {
        if marker == "ok" && out.exit_code == 0 {
            out.canary_ok = true;
            out.stderr.clear();
            return;
        }
        if let Some(name) = marker.strip_prefix("breach:") {
            out.fail(
                "containment_breach",
                &format!("canary:{name}"),
                "forbidden operation succeeded",
            );
            return;
        }
        if let Some((name, errno)) = marker
            .strip_prefix("error:")
            .and_then(|fields| fields.split_once(':'))
            .and_then(|(name, errno)| Some((name, errno.parse::<i32>().ok()?)))
        {
            out.failure_errno = (errno != 0).then_some(errno);
            let reason = out
                .failure_errno
                .map(io::Error::from_raw_os_error)
                .unwrap_or_else(|| io::Error::other("invalid probe environment"));
            out.fail("containment_unavailable", &format!("canary:{name}"), reason);
            return;
        }
    }
    // Match the backend's diagnostic excerpt bound for launch failures.
    let detail: String = out.stderr.trim().chars().take(1024).collect();
    let reason = format!("no successful canary (exit {}) {detail}", out.exit_code);
    out.fail(
        "containment_unavailable",
        "canary:wrapper_failed",
        reason.trim_end(),
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn home_must_identify_the_working_directory() {
        let cwd = env::current_dir().unwrap();
        assert!(same_directory(&cwd, Path::new(".")).unwrap());
        assert!(!same_directory(cwd.parent().unwrap(), Path::new(".")).unwrap());
        let missing = env::current_exe().unwrap().join("missing-home");
        assert!(same_directory(&missing, Path::new(".")).is_err());
    }

    #[test]
    fn winsock_startup_error_reaches_the_supervisor() {
        let mut out = RunOutcome {
            exit_code: 1,
            stderr: format!("{}\n", ProbeFailure::Error("wsa_startup", 10107)),
            ..Default::default()
        };
        verify(&mut out);
        assert!(!out.canary_ok);
        assert_eq!(out.error.as_deref(), Some("containment_unavailable"));
        assert_eq!(out.failure_stage.as_deref(), Some("canary:wsa_startup"));
        assert_eq!(out.failure_errno, Some(10107));
    }

    #[test]
    fn forbidden_success_and_probe_io_error_are_distinct() {
        assert!(denied::<()>("read_secret", Err(io::ErrorKind::PermissionDenied.into())).is_ok());
        for (result, expected, errno) in [
            (Ok(()), "containment_breach", None),
            (
                Err(io::Error::from_raw_os_error(2)),
                "containment_unavailable",
                Some(2),
            ),
        ] {
            let failure = denied("read_secret", result).unwrap_err();
            let mut out = RunOutcome {
                exit_code: 1,
                stderr: format!("{failure}\n"),
                ..Default::default()
            };
            verify(&mut out);
            assert!(!out.canary_ok);
            assert_eq!(out.error.as_deref(), Some(expected));
            assert_eq!(out.failure_stage.as_deref(), Some("canary:read_secret"));
            assert_eq!(out.failure_errno, errno);
        }
    }
}
