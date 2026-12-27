use crate::spec::RunSpec;
use std::{
    env, fs,
    io::{self, Write},
    net::{TcpListener, TcpStream},
    path::Path,
};

const CANARY: &str = "--check-containment";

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

fn denied<T>(result: io::Result<T>) -> bool {
    matches!(result, Err(e) if e.kind() == io::ErrorKind::PermissionDenied)
}

fn probe_write(dir: &Path, writable: bool) -> bool {
    let dest = dir.join(format!(".gunther-write-{}", std::process::id()));
    match fs::File::create_new(&dest) {
        Ok(mut file) => {
            let written = file.write_all(b"probe").is_ok();
            drop(file);
            let removed = fs::remove_file(dest).is_ok();
            writable && written && removed
        }
        Err(e) => !writable && e.kind() == io::ErrorKind::PermissionDenied,
    }
}

// This entry point runs inside the same policy as the target, without interpreting user code.
pub fn check(args: &[String]) -> Option<bool> {
    if args.first().map(String::as_str) != Some(CANARY) {
        return None;
    }
    if args.len() != 5 || !matches!(args[4].as_str(), "online" | "offline") {
        return Some(false);
    }
    if !args[1].is_empty() && !denied(fs::File::open(&args[1])) {
        return Some(false);
    }
    for dir in &args[2..=3] {
        if !dir.is_empty() && !probe_write(Path::new(dir), false) {
            return Some(false);
        }
    }
    if args[4] == "offline" {
        let bind_denied = denied(TcpListener::bind(("127.0.0.1", 0)));
        let connect_denied = denied(TcpStream::connect(("127.0.0.1", 9)));
        if !bind_denied || !connect_denied {
            return Some(false);
        }
    }
    // All platforms launch the child in work_dir with HOME set to that directory.
    Some(env::var_os("HOME").is_some() && probe_write(Path::new("."), true))
}
