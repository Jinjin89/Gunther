use crate::spec::RunSpec;
use std::{
    env, fs,
    io::{self, Write},
    path::{Path, PathBuf},
    process::Command,
};
pub const MODE: &str = "seatbelt";

pub fn init() -> io::Result<()> {
    fs::metadata("/usr/bin/sandbox-exec").map(|_| ())
}

pub struct Sandbox {
    profile: PathBuf,
    max_fd: i32,
}
impl Drop for Sandbox {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.profile);
    }
}
impl Sandbox {
    pub unsafe fn apply(&self) -> io::Result<()> {
        // Mark the exec-error descriptor too, retaining it until exec succeeds.
        for fd in 3..self.max_fd {
            if libc::fcntl(fd, libc::F_GETFD) >= 0
                && libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) < 0
            {
                return Err(io::Error::last_os_error());
            }
        }
        Ok(())
    }
}

pub fn prepare(spec: &RunSpec, exe: &Path) -> io::Result<(Command, Sandbox)> {
    use std::os::unix::fs::OpenOptionsExt;
    let runner = env::current_exe()?;
    let mut profile = String::from(
        r#"(version 1)
(deny default)
(deny process-fork)
(allow sysctl-read)
(allow file-read-metadata (literal "/"))
(allow file-read* file-map-executable process-exec
    (subpath "/System/Library") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/usr/bin") (subpath "/bin") (subpath "/Library/Apple/System/Library"))
(allow file-read* (literal "/dev/urandom") (literal "/dev/random")
    (literal "/private/etc/localtime") (subpath "/private/var/db/timezone"))
(allow file-read* file-write* (literal "/dev/null"))
"#,
    );
    if spec.allow_network {
        profile.push_str("(allow network*)\n");
    }
    for p in spec.runtime_dirs.iter().chain([&runner, &spec.executable]) {
        let path = p.canonicalize()?;
        spec.check_allowed(&path)?;
        let kind = if path.is_dir() { "subpath" } else { "literal" };
        profile.push_str(&format!(
            "(allow file-read* file-map-executable process-exec ({kind} {}))\n",
            serde_json::to_string(&path)?
        ));
    }
    for input in &spec.input_dirs {
        profile.push_str(&format!(
            "(allow file-read* (subpath {}))\n",
            serde_json::to_string(input)?
        ));
    }
    profile.push_str(&format!(
        "(allow file-read* file-write* (subpath {}))\n",
        serde_json::to_string(&spec.work_dir)?
    ));
    for forbidden in &spec.forbidden_paths {
        profile.push_str(&format!(
            "(deny file-read* file-write* (subpath {}))\n",
            serde_json::to_string(forbidden)?
        ));
    }
    let path = env::temp_dir().join(format!("gunther-policy-{}.sb", std::process::id()));
    let mut file = fs::OpenOptions::new()
        .mode(0o600)
        .create_new(true)
        .write(true)
        .open(&path)?;
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    if unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) } < 0 {
        return Err(io::Error::last_os_error());
    }
    let sandbox = Sandbox {
        profile: path,
        max_fd: limit.rlim_cur.min(i32::MAX as u64) as i32,
    };
    file.write_all(profile.as_bytes())?;
    let mut cmd = Command::new("/usr/bin/sandbox-exec");
    cmd.arg("-f").arg(&sandbox.profile).arg(exe);
    Ok((cmd, sandbox))
}
