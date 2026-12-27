#[cfg(target_os = "linux")]
use crate::linux as policy;
#[cfg(target_os = "macos")]
use crate::macos as policy;
use crate::spec::RunSpec;
use std::{
    io::{self, PipeWriter},
    os::unix::process::{CommandExt, ExitStatusExt},
    path::Path,
    process::{Child, Stdio},
    sync::Arc,
};

pub use policy::{init, MODE};

pub struct Process(Child, #[allow(dead_code)] Arc<policy::Sandbox>);
impl Process {
    pub fn poll(&mut self) -> io::Result<Option<i32>> {
        Ok(self
            .0
            .try_wait()?
            .map(|s| s.code().unwrap_or_else(|| -s.signal().unwrap_or(1))))
    }
}
impl Drop for Process {
    fn drop(&mut self) {
        unsafe {
            libc::kill(-(self.0.id() as i32), libc::SIGKILL);
        }
        let _ = self.0.wait();
        #[cfg(target_os = "linux")]
        loop {
            let next = unsafe { libc::waitpid(-1, std::ptr::null_mut(), 0) };
            if next < 0 && io::Error::last_os_error().kind() != io::ErrorKind::Interrupted {
                break;
            }
        }
    }
}

pub fn spawn(
    spec: &RunSpec,
    exe: &Path,
    args: &[String],
    stdout: PipeWriter,
    stderr: PipeWriter,
) -> io::Result<Process> {
    let (mut cmd, sandbox) = policy::prepare(spec, exe)?;
    let policy = Arc::new(sandbox);
    let sandbox = policy.clone();
    cmd.args(args)
        .current_dir(&spec.work_dir)
        .env_clear()
        .envs(spec.environment())
        .stdin(Stdio::null())
        .stdout(stdout)
        .stderr(stderr);
    let bytes = u64::from(spec.memory_limit_mb) * 1024 * 1024;
    unsafe {
        // Only async-signal-safe operations between fork and exec.
        cmd.pre_exec(move || {
            if libc::setsid() < 0 {
                return Err(io::Error::last_os_error());
            }
            for (kind, target) in [
                (libc::RLIMIT_NOFILE, 256),
                (libc::RLIMIT_CORE, 0),
                (libc::RLIMIT_AS, bytes),
                (libc::RLIMIT_DATA, bytes),
            ] {
                let mut limit = libc::rlimit {
                    rlim_cur: 0,
                    rlim_max: 0,
                };
                if libc::getrlimit(kind, &mut limit) < 0 {
                    return Err(io::Error::last_os_error());
                }
                limit.rlim_max = limit.rlim_max.min(target);
                limit.rlim_cur = limit.rlim_max;
                if libc::setrlimit(kind, &limit) < 0 {
                    return Err(io::Error::last_os_error());
                }
            }
            sandbox.apply()
        });
    }
    cmd.spawn().map(|child| Process(child, policy))
}
