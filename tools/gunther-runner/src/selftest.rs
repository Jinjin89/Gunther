use crate::spec::{RunOutcome, RunSpec};
use std::{
    env, fs,
    io::{self, Write},
    net::{TcpListener, TcpStream},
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
        denied("offline_bind", TcpListener::bind(("127.0.0.1", 0)))?;
        denied("offline_connect", TcpStream::connect(("127.0.0.1", 9)))?;
    }
    let home = env::var_os("HOME").ok_or(ProbeFailure::Error("home_env", 0))?;
    if fs::canonicalize(home).map_err(probe_error("home_env"))?
        != fs::canonicalize(".").map_err(probe_error("home_env"))?
    {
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
