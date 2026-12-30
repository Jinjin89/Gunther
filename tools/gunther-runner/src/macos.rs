use crate::spec::RunSpec;
use std::{
    collections::BTreeSet,
    io,
    path::{Path, PathBuf},
};

// Keep profile generation independent of the Darwin system calls so that
// the policy itself can be tested on other Unix build hosts.
fn metadata_ancestors(spec: &RunSpec, executables: &BTreeSet<PathBuf>) -> BTreeSet<PathBuf> {
    let roots = std::iter::once(&spec.work_dir)
        .chain(&spec.input_dirs)
        .chain(&spec.runtime_dirs)
        .chain(executables);
    #[cfg(target_os = "macos")]
    let roots = roots.chain(&spec.directory_aliases);

    let mut parents = BTreeSet::new();
    for root in roots {
        for parent in root.ancestors().skip(1) {
            // The backend may already have resolved these system symlinks.
            let canonical = if parent.starts_with("/var") || parent.starts_with("/tmp") {
                Path::new("/private").join(parent.strip_prefix("/").unwrap())
            } else {
                parent.to_owned()
            };
            // A literal permits stat on the shared parent alone. Its children
            // still need their own grants and vault denials remain last.
            if spec.forbidden_literal(&canonical) {
                continue;
            }
            if canonical.starts_with("/private/var") || canonical.starts_with("/private/tmp") {
                let alias = Path::new("/").join(canonical.strip_prefix("/private").unwrap());
                if !spec.forbidden_literal(&alias) {
                    parents.insert(alias);
                }
            }
            parents.insert(canonical);
        }
    }
    parents
}

fn profile(spec: &RunSpec, exe: &Path, runner: &Path) -> io::Result<String> {
    // The loader reads the root directory during startup. Keep that grant literal.
    let mut profile = String::from(
        r#"(version 1)
(deny default)
(deny process-fork)
(allow sysctl-read)
(allow file-read-data (literal "/"))
(allow file-read* file-map-executable process-exec
    (subpath "/System/Library") (subpath "/System/Volumes/Preboot/Cryptexes")
    (subpath "/System/Cryptexes") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/usr/bin") (subpath "/bin") (subpath "/Library/Apple/System/Library")
    (subpath "/Library/Apple/usr"))
(allow file-read* (subpath "/Library/Fonts")
    (literal "/dev/urandom") (literal "/dev/random") (literal "/dev/zero")
    (literal "/dev/dtracehelper") (literal "/private/etc/localtime")
    (subpath "/private/var/db/timezone") (literal "/private/etc/passwd")
    (literal "/private/etc/group"))
(allow file-read* file-write* file-ioctl (literal "/dev/null"))
(allow mach-lookup (global-name "com.apple.system.logger"))
"#,
    );
    if spec.allow_network {
        profile.push_str("(allow network*)\n");
    }

    let mut executables = BTreeSet::new();
    for path in [runner, &spec.executable, exe] {
        executables.insert(path.to_owned());
        executables.insert(path.canonicalize()?);
    }
    for parent in metadata_ancestors(spec, &executables) {
        profile.push_str(&format!(
            "(allow file-read-metadata (literal {}))\n",
            serde_json::to_string(&parent)?
        ));
    }
    for (path, kind) in spec
        .runtime_dirs
        .iter()
        .map(|p| (p, "subpath"))
        .chain(executables.iter().map(|p| (p, "literal")))
    {
        spec.check_allowed(path)?;
        profile.push_str(&format!(
            "(allow file-read* file-map-executable process-exec ({kind} {}))\n",
            serde_json::to_string(path)?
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
    // Seatbelt resolves matching rules in order. Exclusions must come last.
    for forbidden in &spec.forbidden_paths {
        profile.push_str(&format!(
            "(deny file-read* file-write* (subpath {}))\n",
            serde_json::to_string(forbidden)?
        ));
    }
    Ok(profile)
}

#[cfg(target_os = "macos")]
pub use native::*;

#[cfg(target_os = "macos")]
mod native {
    use super::*;
    use std::{
        env, fs,
        io::Write,
        mem::{offset_of, size_of, size_of_val},
        os::unix::fs::OpenOptionsExt,
        process::Command,
        sync::atomic::{AtomicU64, Ordering},
    };

    pub const MODE: &str = "seatbelt";

    pub fn init() -> io::Result<()> {
        fs::metadata("/usr/bin/sandbox-exec")?;
        // Enumerate while still single-threaded. New runner pipes and files
        // are close-on-exec, including those created after the stdin watcher.
        let pid = unsafe { libc::getpid() };
        let mut fds = vec![
            libc::proc_fdinfo {
                proc_fd: 0,
                proc_fdtype: 0
            };
            32
        ];
        loop {
            let bytes = i32::try_from(size_of_val(fds.as_slice()))
                .map_err(|_| io::Error::other("descriptor list too large"))?;
            let used = unsafe {
                libc::proc_pidinfo(
                    pid,
                    libc::PROC_PIDLISTFDS,
                    0,
                    fds.as_mut_ptr().cast(),
                    bytes,
                )
            };
            if used <= 0 {
                return Err(io::Error::last_os_error());
            }
            if used > bytes || !(used as usize).is_multiple_of(size_of::<libc::proc_fdinfo>()) {
                return Err(io::Error::other("invalid descriptor list"));
            }
            if used == bytes {
                fds.resize(fds.len() * 2, fds[0]);
                continue;
            }
            for info in &fds[..used as usize / size_of::<libc::proc_fdinfo>()] {
                let fd = info.proc_fd;
                if fd > libc::STDERR_FILENO {
                    unsafe {
                        let flags = libc::fcntl(fd, libc::F_GETFD);
                        if flags < 0 || libc::fcntl(fd, libc::F_SETFD, flags | libc::FD_CLOEXEC) < 0
                        {
                            return Err(io::Error::last_os_error());
                        }
                    }
                }
            }
            return Ok(());
        }
    }

    // libc's extern "C" binding uses the XNU <sys/resource.h> layout on
    // both Darwin LP64 targets. V4 has a 16-byte UUID then 35 uint64_t fields.
    const _: () = {
        assert!(size_of::<libc::rusage_info_v4>() == 296);
        assert!(offset_of!(libc::rusage_info_v4, ri_phys_footprint) == 72);
    };

    pub fn memory_bytes(pid: libc::pid_t) -> io::Result<Option<u64>> {
        let mut info: libc::rusage_info_v4 = unsafe { std::mem::zeroed() };
        // libproc takes an opaque rusage_info_t * pointing at the selected struct.
        let rc = unsafe {
            libc::proc_pid_rusage(
                pid,
                libc::RUSAGE_INFO_V4,
                std::ptr::from_mut(&mut info).cast(),
            )
        };
        if rc == 0 {
            return Ok(Some(info.ri_phys_footprint));
        }
        let error = io::Error::last_os_error();
        if error.raw_os_error() == Some(libc::ESRCH) {
            Ok(None)
        } else {
            Err(error)
        }
    }

    pub struct Sandbox {
        profile: PathBuf,
    }
    impl Drop for Sandbox {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.profile);
        }
    }
    impl Sandbox {
        pub unsafe fn apply(&self) -> io::Result<()> {
            Ok(())
        }
    }

    pub fn prepare(spec: &RunSpec, exe: &Path) -> io::Result<(Command, Sandbox)> {
        static NEXT_PROFILE: AtomicU64 = AtomicU64::new(0);
        let rules = profile(spec, exe, &env::current_exe()?)?;
        // The backend gives the runner a private probe directory outside work_dir.
        let path = env::current_dir()?.join(format!(
            "gunther-policy-{}-{}.sb",
            std::process::id(),
            NEXT_PROFILE.fetch_add(1, Ordering::Relaxed)
        ));
        let mut file = fs::OpenOptions::new()
            .mode(0o600)
            .create_new(true)
            .write(true)
            .open(&path)?;
        let sandbox = Sandbox { profile: path };
        file.write_all(rules.as_bytes())?;
        let mut cmd = Command::new("/usr/bin/sandbox-exec");
        // CPython locates pyvenv.cfg relative to the original executable name.
        cmd.arg("-f").arg(&sandbox.profile).arg(exe);
        Ok((cmd, sandbox))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{env, fs, os::unix::fs::symlink};

    #[test]
    fn metadata_is_limited_to_unique_unprotected_ancestors() {
        let spec: RunSpec = serde_json::from_value(serde_json::json!({
            "work_dir": "/private/var/folders/job",
            "input_dirs": ["/tmp/stage/in"],
            "runtime_dirs": ["/Users/local/Library/Application Support/runtime"],
            "executable": "/Users/local/Library/Application Support/runtime/bin/python",
            "forbidden_paths": ["/protected/vault"]
        }))
        .unwrap();
        let files = BTreeSet::from([
            spec.executable.clone(),
            PathBuf::from("/apps/bin/runner"),
            PathBuf::from("/protected/vault/other/file"),
        ]);
        let parents = metadata_ancestors(&spec, &files);
        let expected = [
            "/",
            "/private",
            "/var",
            "/private/var",
            "/var/folders",
            "/private/var/folders",
            "/tmp",
            "/private/tmp",
            "/tmp/stage",
            "/private/tmp/stage",
            "/Users",
            "/Users/local",
            "/Users/local/Library",
            "/Users/local/Library/Application Support",
            "/Users/local/Library/Application Support/runtime",
            "/Users/local/Library/Application Support/runtime/bin",
            "/apps",
            "/apps/bin",
            "/protected",
        ];
        assert_eq!(parents, expected.into_iter().map(PathBuf::from).collect());
    }

    #[test]
    fn sibling_vault_allows_only_literal_metadata_on_shared_parents() {
        let spec: RunSpec = serde_json::from_value(serde_json::json!({
            "work_dir": "/Users/u/Library/Application Support/runtime/staging/work",
            "input_dirs": ["/private/var/folders/stage/input"],
            "executable": "/apps/runner",
            "forbidden_paths": ["/Users/u/Documents/library/.gunther", "/private/var/folders/vault"]
        }))
        .unwrap();
        let paths = BTreeSet::from([
            spec.executable.clone(),
            PathBuf::from("/var/folders/stage/bin/python"),
            PathBuf::from("/var/folders/vault/private/file"),
            PathBuf::from("/Users/u/.Gunther/file"),
        ]);
        let parents = metadata_ancestors(&spec, &paths);
        for parent in ["/Users", "/Users/u", "/private/var/folders", "/var/folders"] {
            assert!(parents.contains(Path::new(parent)));
        }
        for shared in ["/Users/u", "/private/var/folders"] {
            assert!(spec.check_allowed(Path::new(shared)).is_err());
        }
        for excluded in [
            "/Users/u/Documents",
            "/Users/u/.Gunther",
            "/private/var/folders/vault",
            "/var/folders/vault",
        ] {
            assert!(!parents.iter().any(|p| p.starts_with(excluded)));
        }
    }

    #[test]
    fn profile_preserves_venv_link_and_puts_exclusions_last() {
        let dir = env::temp_dir().join(format!("gunther-venv-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let link = dir.join("python");
        let target = env::current_exe().unwrap().canonicalize().unwrap();
        symlink(&target, &link).unwrap();
        let spec: RunSpec = serde_json::from_value(serde_json::json!({
            "work_dir": "/work", "executable": link, "runtime_dirs": [dir],
            "forbidden_paths": ["/protected/vault"]
        }))
        .unwrap();
        let rules = profile(&spec, &link, &link).unwrap();
        fs::remove_file(&link).unwrap();
        fs::remove_dir(dir).unwrap();
        for path in [link, target] {
            let literal = format!(
                "process-exec (literal {}))",
                serde_json::to_string(&path).unwrap()
            );
            assert_eq!(rules.matches(&literal).count(), 1);
        }
        assert_eq!(
            rules
                .matches("(allow file-read-metadata (literal \"/\"))")
                .count(),
            1
        );
        assert!(!rules.contains("(allow file-read-metadata (subpath"));
        assert!(rules.contains("(allow file-read-data (literal \"/\"))"));
        assert!(!rules.contains("(allow file-read-data (subpath \"/\"))"));
        assert!(!rules.contains("(allow network*)"));
        assert!(rules.ends_with("(deny file-read* file-write* (subpath \"/protected/vault\"))\n"));
    }
}
