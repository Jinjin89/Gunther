use crate::spec::{invalid, RunSpec};
use std::{
    env,
    ffi::CString,
    fs, io,
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd},
        unix::ffi::OsStrExt,
    },
    path::Path,
    process::Command,
};

pub const MODE: &str = "landlock+seccomp";
const READ: u64 = (1 << 2) | (1 << 3);
const EXEC: u64 = 1;
const WRITE: u64 =
    (1 << 1) | (1 << 4) | (1 << 5) | (1 << 7) | (1 << 8) | (1 << 12) | (1 << 13) | (1 << 14);

#[repr(C, packed)]
struct PathBeneath {
    allowed_access: u64,
    parent_fd: i32,
}

pub struct Sandbox {
    rules: OwnedFd,
    rights: u64,
    filter: Vec<libc::sock_filter>,
}

fn checked(ret: libc::c_long) -> io::Result<i32> {
    if ret < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(ret as i32)
    }
}

pub fn init() -> io::Result<()> {
    // Orphaned grandchildren are reaped by this supervisor.
    checked(unsafe { libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) }.into())?;
    Ok(())
}

pub fn memory_bytes(pid: libc::pid_t) -> io::Result<Option<u64>> {
    let status = match fs::read(format!("/proc/{pid}/status")) {
        Ok(data) => data,
        Err(e) if e.kind() == io::ErrorKind::NotFound || e.raw_os_error() == Some(libc::ESRCH) => {
            return Ok(None)
        }
        Err(e) => return Err(e),
    };
    resident_bytes(&status)
}

fn resident_bytes(status: &[u8]) -> io::Result<Option<u64>> {
    // The task name can contain arbitrary bytes. Only decode the RSS field.
    let lines = || status.split(|&b| b == b'\n');
    let Some(rss) = lines().find_map(|line| line.strip_prefix(b"VmRSS:")) else {
        // An exiting task loses its address space before it becomes waitable.
        if lines().any(|line| line.starts_with(b"State:"))
            && !lines().any(|line| line.starts_with(b"Vm"))
        {
            return Ok(None);
        }
        return Err(io::Error::other("missing VmRSS in process status"));
    };
    let mut fields = std::str::from_utf8(rss)
        .map_err(io::Error::other)?
        .split_ascii_whitespace();
    let bytes = fields
        .next()
        .and_then(|n| n.parse::<u64>().ok())
        .and_then(|kb| kb.checked_mul(1024));
    match (bytes, fields.next(), fields.next()) {
        (Some(n), Some("kB"), None) => Ok(Some(n)),
        _ => Err(io::Error::other("invalid VmRSS in process status")),
    }
}

impl Sandbox {
    fn grant(&self, path: &std::ffi::CStr, rights: u64) -> io::Result<()> {
        unsafe {
            let fd = checked(libc::open(path.as_ptr(), libc::O_PATH | libc::O_CLOEXEC).into())?;
            let rule = PathBeneath {
                allowed_access: rights & self.rights,
                parent_fd: fd,
            };
            let res = checked(libc::syscall(
                libc::SYS_landlock_add_rule,
                self.rules.as_raw_fd(),
                1,
                &rule,
                0,
            ));
            libc::close(fd);
            res.map(|_| ())
        }
    }

    fn allow(&self, spec: &RunSpec, path: &Path, mut rights: u64) -> io::Result<()> {
        let path = path.canonicalize()?;
        spec.check_allowed(&path)?;
        if !path.is_dir() {
            rights &= EXEC | (1 << 1) | (1 << 2);
        }
        self.grant(&CString::new(path.as_os_str().as_bytes())?, rights)
    }

    pub unsafe fn apply(&self) -> io::Result<()> {
        // Preserve the exec-error pipe until exec, then close every descriptor above stderr.
        checked(libc::syscall(
            libc::SYS_close_range,
            3u32,
            u32::MAX,
            libc::CLOSE_RANGE_CLOEXEC,
        ))?;
        checked(libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0).into())?;
        checked(libc::prctl(libc::PR_SET_DUMPABLE, 0, 0, 0, 0).into())?;
        if libc::prctl(
            libc::PR_CAP_AMBIENT,
            libc::PR_CAP_AMBIENT_CLEAR_ALL,
            0,
            0,
            0,
        ) < 0
        {
            let err = io::Error::last_os_error();
            if err.raw_os_error() != Some(libc::EINVAL) {
                return Err(err);
            }
        }
        // Drop effective, permitted and inheritable capabilities, including in root CI.
        let header = [0x2008_0522_u32, 0]; // _LINUX_CAPABILITY_VERSION_3, current thread
        let capabilities = [0_u32; 6];
        checked(libc::syscall(libc::SYS_capset, &header, &capabilities))?;
        checked(libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL, 0, 0, 0).into())?;
        self.grant(c"/proc/self", READ)?;
        checked(libc::syscall(
            libc::SYS_landlock_restrict_self,
            self.rules.as_raw_fd(),
            0,
        ))?;
        let prog = libc::sock_fprog {
            len: self.filter.len() as u16,
            filter: self.filter.as_ptr().cast_mut(),
        };
        checked(libc::syscall(
            libc::SYS_seccomp,
            libc::SECCOMP_SET_MODE_FILTER,
            0,
            &prog,
        ))?;
        Ok(())
    }
}

pub fn prepare(spec: &RunSpec, exe: &Path) -> io::Result<(Command, Sandbox)> {
    let abi = checked(unsafe { libc::syscall(libc::SYS_landlock_create_ruleset, 0, 0, 1) })?;
    // v1..v5 added REFER, TRUNCATE and IOCTL_DEV successively. Do not grant
    // unmediated O_TRUNC on older kernels which lack file truncation controls.
    let rights: u64 = match abi {
        1 => (1 << 13) - 1,
        2 => (1 << 14) - 1,
        3 | 4 => (1 << 15) - 1,
        5.. => (1 << 16) - 1,
        _ => return Err(invalid("Landlock unavailable")),
    };
    if abi < 3 {
        return Err(invalid("Landlock ABI 3 required for safe truncate"));
    }
    let rules = unsafe {
        OwnedFd::from_raw_fd(checked(libc::syscall(
            libc::SYS_landlock_create_ruleset,
            &rights,
            size_of::<u64>(),
            0,
        ))?)
    };
    let sandbox = Sandbox {
        rules,
        rights,
        filter: seccomp(spec.allow_network),
    };
    for root in [
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/etc/ld.so.cache",
        "/etc/ld.so.conf",
        "/etc/ld.so.conf.d",
        "/etc/localtime",
        "/etc/mime.types", // system MIME database used by Python's mimetypes
        "/etc/fonts",      // system font configuration and cache for offline rendering
        "/var/cache/fontconfig",
        "/etc/ssl/certs",
        "/etc/ssl/openssl.cnf",
        "/etc/ca-certificates",
        "/dev/null",
        "/dev/urandom",
        "/dev/zero",
    ] {
        let path = Path::new(root);
        if path.try_exists()? {
            sandbox.allow(
                spec,
                path,
                match root {
                    "/dev/null" => READ | (1 << 1),
                    "/usr" | "/lib" | "/lib64" | "/bin" => READ | EXEC,
                    _ => READ,
                },
            )?;
        }
    }
    for path in &spec.runtime_dirs {
        sandbox.allow(spec, path, READ | EXEC)?;
    }
    for path in &spec.input_dirs {
        sandbox.allow(spec, path, READ)?;
    }
    sandbox.allow(spec, &spec.work_dir, READ | WRITE)?;
    sandbox.allow(spec, &env::current_exe()?, READ | EXEC)?;
    sandbox.allow(spec, &spec.executable, READ | EXEC)?;
    Ok((Command::new(exe), sandbox))
}

fn seccomp(network: bool) -> Vec<libc::sock_filter> {
    use libc::*;
    #[cfg(target_arch = "x86_64")]
    const ARCH: u32 = 0xc000003e;
    #[cfg(target_arch = "aarch64")]
    const ARCH: u32 = 0xc00000b7;
    // struct seccomp_data starts with nr and audit_arch. Reject foreign ABIs.
    let stmt = |code: u16, k| sock_filter {
        code,
        jt: 0,
        jf: 0,
        k,
    };
    let load = |offset| stmt((BPF_LD | BPF_W | BPF_ABS) as u16, offset);
    let jump = |k, jt, jf| sock_filter {
        code: (BPF_JMP | BPF_JEQ | BPF_K) as u16,
        jt,
        jf,
        k,
    };
    let ret = |action| stmt((BPF_RET | BPF_K) as u16, action);
    let deny = ret(SECCOMP_RET_ERRNO | EPERM as u32);
    let mut bpf = vec![
        load(4),
        jump(ARCH, 1, 0),
        ret(SECCOMP_RET_KILL_PROCESS),
        load(0),
    ];
    #[cfg(target_arch = "x86_64")]
    bpf.extend([
        sock_filter {
            code: (BPF_JMP | BPF_JSET | BPF_K) as u16,
            jt: 0,
            jf: 1,
            k: 0x40000000,
        },
        deny,
    ]);
    // Keep descendants in the supervised session. Prevent other kernel interfaces
    // from opening sockets, accessing another process, or mutating host metadata.
    let mut blocked = vec![
        SYS_setsid,
        SYS_setpgid,
        SYS_setuid,
        SYS_setgid,
        SYS_setresuid,
        SYS_setresgid,
        SYS_setreuid,
        SYS_setregid,
        SYS_setgroups,
        SYS_setfsuid,
        SYS_setfsgid,
        SYS_capset,
        SYS_unshare,
        SYS_setns,
        SYS_mount,
        SYS_umount2,
        SYS_pivot_root,
        SYS_chroot,
        SYS_ptrace,
        SYS_process_vm_readv,
        SYS_process_vm_writev,
        SYS_pidfd_getfd,
        SYS_pidfd_send_signal,
        SYS_kill,
        SYS_tkill,
        SYS_tgkill,
        SYS_rt_sigqueueinfo,
        SYS_rt_tgsigqueueinfo,
        SYS_io_uring_setup,
        SYS_io_uring_enter,
        SYS_io_uring_register,
        SYS_open_by_handle_at,
        SYS_bpf,
        SYS_perf_event_open,
        SYS_fchmod,
        SYS_fchmodat,
        SYS_fchmodat2,
        SYS_fchown,
        SYS_fchownat,
        SYS_utimensat,
        SYS_setxattr,
        SYS_lsetxattr,
        SYS_fsetxattr,
        SYS_removexattr,
        SYS_lremovexattr,
        SYS_fremovexattr,
        SYS_shmget,
        SYS_shmat,
        SYS_shmctl,
        SYS_shmdt,
        SYS_semget,
        SYS_semop,
        SYS_semtimedop,
        SYS_semctl,
        SYS_msgget,
        SYS_msgsnd,
        SYS_msgrcv,
        SYS_msgctl,
        SYS_keyctl,
        SYS_add_key,
        SYS_request_key,
        SYS_memfd_create,
        SYS_execveat,
        SYS_userfaultfd,
        SYS_reboot,
        SYS_kexec_load,
        SYS_init_module,
        SYS_finit_module,
        SYS_delete_module,
        SYS_sethostname,
        SYS_setdomainname,
        SYS_open_tree,
        SYS_move_mount,
        SYS_fsopen,
        SYS_fsmount,
        SYS_mount_setattr,
    ];
    #[cfg(target_arch = "x86_64")]
    blocked.extend([
        SYS_fork,
        SYS_vfork,
        SYS_chmod,
        SYS_chown,
        SYS_lchown,
        SYS_utime,
        SYS_utimes,
        SYS_futimesat,
    ]);
    if !network {
        blocked.extend([
            SYS_socket,
            SYS_socketpair,
            SYS_connect,
            SYS_bind,
            SYS_listen,
            SYS_accept,
            SYS_accept4,
            SYS_sendto,
            SYS_recvfrom,
            SYS_sendmsg,
            SYS_recvmsg,
            SYS_sendmmsg,
            SYS_recvmmsg,
            SYS_shutdown,
        ]);
    }
    for syscall in blocked {
        bpf.extend([jump(syscall as u32, 0, 1), deny]);
    }
    // libc implements getrlimit with prlimit64(0, resource, NULL, old).
    // Permit only that read. args[0] is a pid_t, args[2] is a 64-bit pointer.
    bpf.extend([
        jump(SYS_prlimit64 as u32, 0, 8),
        load(16),
        jump(0, 0, 5),
        load(32),
        jump(0, 0, 3),
        load(36),
        jump(0, 0, 1),
        ret(SECCOMP_RET_ALLOW),
        deny,
    ]);
    // Let libc retry clone3 with clone, whose flags we can inspect. Only
    // threads in this process may share the supervised address space.
    bpf.extend([
        jump(SYS_clone3 as u32, 0, 1),
        ret(SECCOMP_RET_ERRNO | ENOSYS as u32),
        jump(SYS_clone as u32, 0, 3),
        load(16),
        sock_filter {
            code: (BPF_JMP | BPF_JSET | BPF_K) as u16,
            jt: 0,
            jf: 2,
            k: CLONE_THREAD as u32,
        },
        sock_filter {
            code: (BPF_JMP | BPF_JSET | BPF_K) as u16,
            jt: 1,
            jf: 0,
            k: (CLONE_NEWUSER
                | CLONE_NEWCGROUP
                | CLONE_NEWTIME
                | CLONE_NEWNS
                | CLONE_NEWNET
                | CLONE_NEWPID
                | CLONE_PARENT
                | CLONE_NEWIPC
                | CLONE_NEWUTS) as u32,
        },
        ret(SECCOMP_RET_ALLOW),
        deny,
    ]);
    bpf
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rss_uses_physical_kib_and_handles_exiting_tasks() {
        let live = b"Name:\t\xff\nVmSize:\t998877 kB\nVmRSS:\t42 kB\n";
        assert_eq!(resident_bytes(live).unwrap(), Some(42 * 1024));
        assert_eq!(resident_bytes(b"State:\tZ (zombie)\n").unwrap(), None);
        assert!(resident_bytes(b"VmRSS: 50 MB\n").is_err());
        assert!(resident_bytes(b"VmRSS: 18446744073709551615 kB\n").is_err());
        assert!(resident_bytes(b"").is_err());
    }
}
