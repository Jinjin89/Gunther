#[cfg(target_os = "linux")]
use crate::linux as policy;
#[cfg(target_os = "macos")]
use crate::macos as policy;
use crate::{at, spec::RunSpec, Failure, MonitoredProcess};
use std::{
    io::{self, PipeWriter, Read},
    os::{
        fd::{AsRawFd, RawFd},
        unix::process::{CommandExt, ExitStatusExt},
    },
    path::Path,
    process::{Child, Stdio},
    sync::Arc,
};

pub use policy::{init, MODE};

pub struct Process(Child, #[allow(dead_code)] Arc<policy::Sandbox>);
impl MonitoredProcess for Process {
    fn memory_bytes(&self) -> io::Result<Option<u64>> {
        policy::memory_bytes(self.0.id() as libc::pid_t)
    }

    fn poll(&mut self) -> io::Result<Option<i32>> {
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

const SESSION: u8 = 1;
const NOFILE: u8 = 2;
const CORE: u8 = 3;
const APPLY: u8 = 4;

// The child can only use async-signal-safe operations here. An eight-byte
// write fits in PIPE_BUF. Formatting and decoding happen in the parent.
fn report(fd: RawFd, stage: u8, error: io::Error) -> io::Error {
    let [a, b, c, d] = error.raw_os_error().unwrap_or(libc::EIO).to_le_bytes();
    let record = [stage, 0, 0, 0, a, b, c, d];
    while unsafe { libc::write(fd, record.as_ptr().cast(), record.len()) } < 0 {
        if io::Error::last_os_error().raw_os_error() != Some(libc::EINTR) {
            break;
        }
    }
    error
}

pub(super) fn pre_exec_failure(mut pipe: impl Read) -> Option<Failure> {
    let mut record = [0u8; 8];
    pipe.read_exact(&mut record).ok()?;
    let [id, 0, 0, 0, a, b, c, d] = record else {
        return None;
    };
    let stage = match id {
        SESSION => "pre_exec:setsid",
        NOFILE => "pre_exec:setrlimit(RLIMIT_NOFILE)",
        CORE => "pre_exec:setrlimit(RLIMIT_CORE)",
        APPLY => "pre_exec:apply",
        _ => return None,
    };
    let errno = i32::from_le_bytes([a, b, c, d]);
    (errno > 0).then(|| Failure {
        stage,
        error: io::Error::from_raw_os_error(errno),
    })
}

pub fn spawn(
    spec: &RunSpec,
    exe: &Path,
    args: &[String],
    stdout: PipeWriter,
    stderr: PipeWriter,
) -> Result<Process, Failure> {
    let (mut cmd, sandbox) = policy::prepare(spec, exe).map_err(at("prepare"))?;
    // Read inherited limits in the parent. Only the setters run after fork.
    let clamped = |resource, cap| {
        let mut limit = libc::rlimit {
            rlim_cur: 0,
            rlim_max: 0,
        };
        if unsafe { libc::getrlimit(resource, &mut limit) } < 0 {
            return Err(io::Error::last_os_error());
        }
        limit.rlim_max = limit.rlim_max.min(cap);
        limit.rlim_cur = limit.rlim_cur.min(limit.rlim_max);
        Ok(limit)
    };
    let files =
        clamped(libc::RLIMIT_NOFILE, 1024).map_err(at("prepare:getrlimit(RLIMIT_NOFILE)"))?;
    let core = clamped(libc::RLIMIT_CORE, 0).map_err(at("prepare:getrlimit(RLIMIT_CORE)"))?;
    let policy = Arc::new(sandbox);
    let sandbox = policy.clone();
    cmd.args(args)
        .current_dir(&spec.work_dir)
        .env_clear()
        .envs(spec.environment())
        .stdin(Stdio::null())
        .stdout(stdout)
        .stderr(stderr);
    // io::pipe sets CLOEXEC. The closure only borrows the descriptor number
    // so the parent can close the writer before reading a failed launch.
    let (errors, writer) = io::pipe().map_err(at("prepare"))?;
    let fd = writer.as_raw_fd();
    unsafe {
        cmd.pre_exec(move || {
            if libc::setsid() < 0 {
                return Err(report(fd, SESSION, io::Error::last_os_error()));
            }
            if libc::setrlimit(libc::RLIMIT_CORE, &core) < 0 {
                return Err(report(fd, CORE, io::Error::last_os_error()));
            }
            if libc::setrlimit(libc::RLIMIT_NOFILE, &files) < 0 {
                return Err(report(fd, NOFILE, io::Error::last_os_error()));
            }
            sandbox.apply().map_err(|e| report(fd, APPLY, e))
        });
    }
    let result = cmd.spawn();
    drop(cmd);
    drop(writer);
    match result {
        Ok(child) => Ok(Process(child, policy)),
        Err(error) => Err(pre_exec_failure(errors).unwrap_or(Failure {
            stage: "spawn",
            error,
        })),
    }
}
