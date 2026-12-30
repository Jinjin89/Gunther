use crate::{at, spec::RunSpec, Failure, MonitoredProcess, Sha256};
use std::{
    env,
    ffi::{c_void, OsStr},
    fmt::Write as _,
    fs::{self, File, OpenOptions},
    io::{self, PipeWriter, Read, Seek},
    os::windows::{
        ffi::OsStrExt,
        fs::OpenOptionsExt,
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
    },
    path::{Path, PathBuf},
    ptr::{null, null_mut},
    time::{SystemTime, UNIX_EPOCH},
};
use windows_sys::Win32::{
    Foundation::*,
    Security::{
        Authorization::*, DeriveCapabilitySidsFromName, FreeSid, GetLengthSid, GetTokenInformation,
        Isolation::*, TokenUser, DACL_SECURITY_INFORMATION, PSID, SECURITY_CAPABILITIES,
        SECURITY_MAX_SID_SIZE, SID_AND_ATTRIBUTES, SUB_CONTAINERS_AND_OBJECTS_INHERIT,
        SUB_CONTAINERS_ONLY_INHERIT, TOKEN_QUERY, TOKEN_USER,
    },
    Storage::FileSystem::{
        GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, DELETE, FILE_FLAG_BACKUP_SEMANTICS,
        FILE_GENERIC_EXECUTE, FILE_GENERIC_READ, FILE_GENERIC_WRITE, FILE_READ_ATTRIBUTES,
        FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_TRAVERSE,
    },
    System::{
        JobObjects::*,
        LibraryLoader::*,
        SystemServices::{JOB_OBJECT_MSG_JOB_MEMORY_LIMIT, SE_GROUP_ENABLED},
        Threading::*,
        WindowsProgramming::PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT,
    },
};

// The locked windows-sys features omit Win32_System_IO. Job notifications
// return a process ID in the opaque OVERLAPPED slot, never a pointer to read.
#[link(name = "kernel32")]
extern "system" {
    fn CreateIoCompletionPort(file: HANDLE, port: HANDLE, key: usize, concurrency: u32) -> HANDLE;
    fn GetQueuedCompletionStatus(
        port: HANDLE,
        message: *mut u32,
        key: *mut usize,
        overlapped: *mut *mut c_void,
        timeout: u32,
    ) -> i32;
}

pub const MODE: &str = "lpac+job";
fn wide(s: impl AsRef<OsStr>) -> Vec<u16> {
    s.as_ref().encode_wide().chain([0]).collect()
}
fn check(result: i32) -> io::Result<()> {
    if result == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}
fn code(result: u32) -> io::Result<()> {
    if result != 0 {
        Err(io::Error::from_raw_os_error(result as i32))
    } else {
        Ok(())
    }
}

pub fn init() -> io::Result<()> {
    unsafe {
        check(SetDllDirectoryW(null()))?;
        check(SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_SYSTEM32))
    }
}

fn acl_mutex() -> io::Result<OwnedHandle> {
    // TokenUser writes a TOKEN_USER followed by its SID into one aligned buffer.
    #[repr(C)]
    struct UserInfo {
        token: TOKEN_USER,
        sid: [u8; SECURITY_MAX_SID_SIZE as usize],
    }
    let mut info = UserInfo {
        token: TOKEN_USER::default(),
        sid: [0; SECURITY_MAX_SID_SIZE as usize],
    };
    unsafe {
        let mut raw = null_mut();
        check(OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut raw))?;
        let token = OwnedHandle::from_raw_handle(raw);
        let mut used = 0;
        check(GetTokenInformation(
            token.as_raw_handle(),
            TokenUser,
            std::ptr::from_mut(&mut info).cast(),
            size_of::<UserInfo>() as u32,
            &mut used,
        ))?;
        let sid = info.token.User.Sid;
        let mut name = String::from(r"Global\Gunther.Actions.DACL.");
        for byte in std::slice::from_raw_parts(sid.cast::<u8>(), GetLengthSid(sid) as usize) {
            write!(name, "{byte:02x}").unwrap();
        }
        let mutex = CreateMutexW(null(), 0, wide(name).as_ptr());
        if mutex.is_null() {
            return Err(io::Error::last_os_error());
        }
        Ok(OwnedHandle::from_raw_handle(mutex))
    }
}

struct AclGuard<'a>(&'a OwnedHandle);
impl<'a> AclGuard<'a> {
    fn lock(mutex: &'a OwnedHandle) -> io::Result<Self> {
        // Both results confer ownership. Always read the current DACL under
        // the lock, including after an interrupted writer abandoned it.
        match unsafe { WaitForSingleObject(mutex.as_raw_handle(), INFINITE) } {
            WAIT_OBJECT_0 | WAIT_ABANDONED => Ok(Self(mutex)),
            _ => Err(io::Error::last_os_error()),
        }
    }
}
impl Drop for AclGuard<'_> {
    fn drop(&mut self) {
        unsafe { ReleaseMutex(self.0.as_raw_handle()) };
    }
}

// File identity also covers alternate spellings and hard links to the
// installed supervisor, including when the selftest uses it as the target.
fn file_id(file: &File) -> io::Result<(u32, u32, u32)> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    unsafe { check(GetFileInformationByHandle(file.as_raw_handle(), &mut info))? };
    Ok((
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
    ))
}

pub(super) fn same_directory(left: &Path, right: &Path) -> io::Result<bool> {
    // Normalizing a path can require access to ancestors outside the LPAC grants.
    // Hold both handles open while comparing their volume and file indices.
    let mut options = OpenOptions::new();
    options
        .access_mode(FILE_READ_ATTRIBUTES)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE);
    let left = options.open(left)?;
    let right = options.open(right)?;
    Ok(file_id(&left)? == file_id(&right)?)
}

fn image_digest(mut image: &File) -> io::Result<String> {
    let mut hash = Sha256::new();
    let mut buf = [0; 8192];
    loop {
        let n = image.read(&mut buf)?;
        if n == 0 {
            return Ok(hash.finalize());
        }
        hash.update(&buf[..n]);
    }
}

// DeriveCapabilitySidsFromName allocates each SID and the containing array separately.
#[derive(Default)]
struct SidArray {
    ptr: *mut PSID,
    count: u32,
}

impl SidArray {
    fn registry_read() -> io::Result<Self> {
        // Let Winsock read its registry configuration under LPAC. Discard the group SIDs.
        let mut groups = Self::default();
        let mut capabilities = Self::default();
        unsafe {
            check(DeriveCapabilitySidsFromName(
                wide("registryRead").as_ptr(),
                &mut groups.ptr,
                &mut groups.count,
                &mut capabilities.ptr,
                &mut capabilities.count,
            ))?;
        }
        let sids = capabilities.as_slice();
        if sids.is_empty() || sids.contains(&null_mut()) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "missing registryRead capability SID",
            ));
        }
        Ok(capabilities)
    }

    fn as_slice(&self) -> &[PSID] {
        if self.ptr.is_null() {
            return &[];
        }
        // The API supplies count entries owned by this array until drop.
        unsafe { std::slice::from_raw_parts(self.ptr, self.count as usize) }
    }

    fn enabled(&self) -> Vec<SID_AND_ATTRIBUTES> {
        self.as_slice()
            .iter()
            .map(|&sid| SID_AND_ATTRIBUTES {
                Sid: sid,
                Attributes: SE_GROUP_ENABLED as u32,
            })
            .collect()
    }
}

impl Drop for SidArray {
    fn drop(&mut self) {
        unsafe {
            for &sid in self.as_slice() {
                LocalFree(sid);
            }
            LocalFree(self.ptr.cast());
        }
    }
}

struct Profile {
    name: Vec<u16>,
    sid: PSID,
    grants: Vec<PathBuf>,
    mutex: OwnedHandle,
    canary: Option<PathBuf>,
    verified_image: Option<File>,
}
impl Profile {
    fn new(spec: &RunSpec, exe: &Path, caps: &[SID_AND_ATTRIBUTES]) -> io::Result<Self> {
        let supervisor = env::current_exe()?.canonicalize()?;
        if spec
            .runtime_dirs
            .iter()
            .chain(&spec.input_dirs)
            .chain([&spec.work_dir])
            .any(|root| supervisor.starts_with(root))
        {
            return Err(crate::spec::invalid(
                "directory grant would include the installed runner",
            ));
        }
        let installed = File::options()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .open(supervisor)?;
        let installed_id = file_id(&installed)?;
        let mutex = acl_mutex()?;
        let name = wide(format!(
            "Gunther.Actions.{}.{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let mut sid = null_mut();
        let hr = unsafe {
            CreateAppContainerProfile(
                name.as_ptr(),
                name.as_ptr(),
                name.as_ptr(),
                caps.as_ptr(),
                caps.len() as u32,
                &mut sid,
            )
        };
        if hr < 0 {
            return Err(io::Error::from_raw_os_error(hr));
        }
        let mut p = Profile {
            name,
            sid,
            grants: vec![],
            mutex,
            canary: None,
            verified_image: None,
        };
        let rx = FILE_GENERIC_READ | FILE_GENERIC_EXECUTE;
        for path in &spec.runtime_dirs {
            p.grant(path, rx)?;
        }
        for path in &spec.input_dirs {
            p.grant(path, FILE_GENERIC_READ)?;
        }
        p.grant(
            &spec.work_dir,
            FILE_GENERIC_READ | FILE_GENERIC_WRITE | DELETE,
        )?;
        let target = spec.executable.canonicalize()?;
        if !spec
            .runtime_dirs
            .iter()
            .any(|root| target.starts_with(root))
            && file_id(&File::open(&target)?)? != installed_id
        {
            p.grant(&target, rx)?;
        }
        if file_id(&File::open(exe)?)? == installed_id {
            p.stage_canary(installed, spec)?;
        }
        Ok(p)
    }

    fn stage_canary(&mut self, mut installed: File, spec: &RunSpec) -> io::Result<()> {
        let probe = env::current_dir()?.canonicalize()?;
        let path = probe.join(format!("gunther-canary-{}.exe", std::process::id()));
        spec.check_allowed(&path)?;
        if path.starts_with(&spec.work_dir) {
            return Err(crate::spec::invalid(
                "canary must be outside the work directory",
            ));
        }
        let mut copy = File::options()
            .create_new(true)
            .read(true)
            .write(true)
            .share_mode(0)
            .open(&path)?;
        self.canary = Some(path.clone());
        let copy_id = file_id(&copy)?;
        io::copy(&mut installed, &mut copy)?;
        drop(copy);

        // Reopen the actual bytes read-only, holding the handle against
        // replacement or modification through CreateProcessW.
        let image = File::options()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .open(&path)?;
        installed.rewind()?;
        if file_id(&image)? != copy_id || image_digest(&installed)? != image_digest(&image)? {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "canary image identity or digest mismatch",
            ));
        }
        self.verified_image = Some(image);
        self.grant(&path, FILE_GENERIC_READ | FILE_GENERIC_EXECUTE)
    }
    fn grant(&mut self, path: &Path, mask: u32) -> io::Result<()> {
        let path = path.canonicalize()?;
        if !self.grants.contains(&path) {
            self.acl(&path, mask)?;
            self.grants.push(path);
        }
        Ok(())
    }
    fn acl(&self, path: &Path, mask: u32) -> io::Result<()> {
        let name = wide(path);
        let mut old = null_mut();
        let mut new = null_mut();
        let mut descriptor = null_mut();
        let directory = path.is_dir();
        let entry = EXPLICIT_ACCESS_W {
            grfAccessPermissions: mask,
            grfAccessMode: if mask == 0 {
                REVOKE_ACCESS
            } else {
                GRANT_ACCESS
            },
            grfInheritance: if directory {
                SUB_CONTAINERS_AND_OBJECTS_INHERIT
            } else {
                0
            },
            Trustee: TRUSTEE_W {
                TrusteeForm: TRUSTEE_IS_SID,
                TrusteeType: TRUSTEE_IS_UNKNOWN,
                ptstrName: self.sid.cast(),
                ..Default::default()
            },
        };
        let mut entries = vec![entry];
        // FILE_TRAVERSE is FILE_EXECUTE on files. Only directories may inherit
        // this extra right in the input and work trees. Runtime grants already include it.
        if directory && mask != 0 && mask & FILE_TRAVERSE == 0 {
            entries.push(EXPLICIT_ACCESS_W {
                grfAccessPermissions: FILE_TRAVERSE,
                grfInheritance: SUB_CONTAINERS_ONLY_INHERIT,
                ..entry
            });
        }
        let _guard = AclGuard::lock(&self.mutex)?;
        unsafe {
            code(GetNamedSecurityInfoW(
                name.as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                null_mut(),
                null_mut(),
                &mut old,
                null_mut(),
                &mut descriptor,
            ))?;
            let result = code(SetEntriesInAclW(
                entries.len() as u32,
                entries.as_ptr(),
                old,
                &mut new,
            ));
            LocalFree(descriptor);
            result?;
            let result = code(SetNamedSecurityInfoW(
                name.as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                null_mut(),
                null_mut(),
                new,
                null(),
            ));
            LocalFree(new.cast());
            result
        }
    }
}
impl Drop for Profile {
    fn drop(&mut self) {
        // A single REVOKE_ACCESS removes every explicit grant for this profile SID.
        for path in self.grants.iter().rev() {
            let _ = self.acl(path, 0);
        }
        if let Some(path) = &self.canary {
            self.verified_image.take();
            let _ = fs::remove_file(path);
        }
        unsafe {
            FreeSid(self.sid);
            DeleteAppContainerProfile(self.name.as_ptr());
        }
    }
}

// Quote one argument according to the Windows C runtime command-line rules.
fn quote(arg: &str) -> String {
    let mut out = String::from("\"");
    let mut slashes = 0;
    for c in arg.chars() {
        if c == '\\' {
            slashes += 1;
            continue;
        }
        out.push_str(&"\\".repeat(if c == '"' { slashes * 2 + 1 } else { slashes }));
        slashes = 0;
        out.push(c);
    }
    out.push_str(&"\\".repeat(slashes * 2));
    out.push('"');
    out
}
struct Attributes(LPPROC_THREAD_ATTRIBUTE_LIST);
impl Attributes {
    unsafe fn set<T>(&self, key: u32, value: &T) -> io::Result<()> {
        check(UpdateProcThreadAttribute(
            self.0,
            0,
            key as usize,
            (value as *const T).cast(),
            size_of::<T>(),
            null_mut(),
            null(),
        ))
    }
}
impl Drop for Attributes {
    fn drop(&mut self) {
        unsafe { DeleteProcThreadAttributeList(self.0) }
    }
}

pub struct Process {
    process: OwnedHandle,
    job: OwnedHandle,
    port: OwnedHandle,
    _profile: Profile,
}
impl MonitoredProcess for Process {
    fn memory_bytes(&self) -> io::Result<Option<u64>> {
        // The job enforces its aggregate memory limit in the kernel.
        Ok(None)
    }

    fn job_memory_limit_hit(&self) -> io::Result<bool> {
        let mut hit = false;
        loop {
            let mut message = 0;
            let mut key = 0;
            let mut overlapped = null_mut();
            let received = unsafe {
                GetQueuedCompletionStatus(
                    self.port.as_raw_handle(),
                    &mut message,
                    &mut key,
                    &mut overlapped,
                    0,
                )
            };
            if received == 0 {
                let e = io::Error::last_os_error();
                if overlapped.is_null() && e.raw_os_error() == Some(WAIT_TIMEOUT as i32) {
                    return Ok(hit);
                }
                return Err(e);
            }
            hit |= message == JOB_OBJECT_MSG_JOB_MEMORY_LIMIT;
        }
    }

    fn poll(&mut self) -> io::Result<Option<i32>> {
        unsafe {
            match WaitForSingleObject(self.process.as_raw_handle(), 0) {
                WAIT_TIMEOUT => Ok(None),
                WAIT_OBJECT_0 => {
                    let mut exit = 0;
                    check(GetExitCodeProcess(self.process.as_raw_handle(), &mut exit))?;
                    Ok(Some(exit as i32))
                }
                _ => Err(io::Error::last_os_error()),
            }
        }
    }

    fn finish(self, kill_requested: bool) -> bool {
        unsafe {
            let process = self.process.as_raw_handle();
            let running = WaitForSingleObject(process, 0) != WAIT_OBJECT_0;
            // Terminate any remaining descendants even after the primary
            // process exits. The job also retains KILL_ON_JOB_CLOSE.
            let sent = TerminateJobObject(self.job.as_raw_handle(), 1) != 0
                || (running && TerminateProcess(process, 1) != 0);
            let stopped = sent && WaitForSingleObject(process, INFINITE) == WAIT_OBJECT_0;
            kill_requested && running && stopped
        }
    }
}

pub fn spawn(
    spec: &RunSpec,
    exe: &Path,
    args: &[String],
    stdout: PipeWriter,
    stderr: PipeWriter,
) -> Result<Process, Failure> {
    // Both the profile and the launch attributes borrow these SIDs until launch returns.
    let sids = SidArray::registry_read().map_err(at("prepare:DeriveCapabilitySidsFromName"))?;
    let mut caps = sids.enabled();
    let profile = Profile::new(spec, exe, &caps).map_err(at("prepare"))?;
    launch(spec, exe, args, stdout, stderr, profile, &mut caps)
}

fn launch(
    spec: &RunSpec,
    exe: &Path,
    args: &[String],
    stdout: PipeWriter,
    stderr: PipeWriter,
    profile: Profile,
    capabilities: &mut [SID_AND_ATTRIBUTES],
) -> Result<Process, Failure> {
    let exe = profile.canary.as_deref().unwrap_or(exe);
    let caps = SECURITY_CAPABILITIES {
        AppContainerSid: profile.sid,
        Capabilities: capabilities.as_mut_ptr(),
        CapabilityCount: capabilities.len() as u32,
        Reserved: 0,
    };
    let stdin = File::open("NUL").map_err(at("spawn"))?;
    let handles = [
        stdin.as_raw_handle(),
        stdout.as_raw_handle(),
        stderr.as_raw_handle(),
    ];
    let mut cmd = quote(&exe.to_string_lossy());
    for arg in args {
        cmd.push(' ');
        cmd.push_str(&quote(arg));
    }
    let mut env: Vec<u16> = spec
        .environment()
        .into_iter()
        .flat_map(|(k, v)| wide(format!("{k}={v}")))
        .collect();
    env.push(0);
    unsafe {
        let raw = CreateJobObjectW(null(), null());
        if raw.is_null() {
            return Err(at("spawn")(io::Error::last_os_error()));
        }
        let job = OwnedHandle::from_raw_handle(raw);
        let port = CreateIoCompletionPort(INVALID_HANDLE_VALUE, null_mut(), 0, 1);
        if port.is_null() {
            return Err(at("spawn")(io::Error::last_os_error()));
        }
        let port = OwnedHandle::from_raw_handle(port);
        let association = JOBOBJECT_ASSOCIATE_COMPLETION_PORT {
            CompletionKey: raw,
            CompletionPort: port.as_raw_handle(),
        };
        check(SetInformationJobObject(
            raw,
            JobObjectAssociateCompletionPortInformation,
            std::ptr::from_ref(&association).cast(),
            size_of_val(&association) as u32,
        ))
        .map_err(at("spawn"))?;
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_JOB_MEMORY
            | JOB_OBJECT_LIMIT_ACTIVE_PROCESS;
        // Leave room for a venv launcher and its base interpreter.
        limits.BasicLimitInformation.ActiveProcessLimit = 4;
        limits.JobMemoryLimit = spec.memory_limit_bytes() as usize;
        check(SetInformationJobObject(
            raw,
            JobObjectExtendedLimitInformation,
            (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            size_of_val(&limits) as u32,
        ))
        .map_err(at("spawn"))?;
        let mut bytes = 0;
        InitializeProcThreadAttributeList(null_mut(), 3, 0, &mut bytes);
        let mut buffer = vec![0usize; bytes.div_ceil(size_of::<usize>())];
        let list = buffer.as_mut_ptr().cast();
        check(InitializeProcThreadAttributeList(list, 3, 0, &mut bytes)).map_err(at("spawn"))?;
        let opt_out = PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT;
        let attrs = Attributes(list);
        attrs
            .set(PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, &caps)
            .map_err(at("spawn"))?;
        attrs
            .set(
                PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY,
                &opt_out,
            )
            .map_err(at("spawn"))?;
        for h in handles {
            check(SetHandleInformation(
                h,
                HANDLE_FLAG_INHERIT,
                HANDLE_FLAG_INHERIT,
            ))
            .map_err(at("spawn"))?;
        }
        attrs
            .set(PROC_THREAD_ATTRIBUTE_HANDLE_LIST, &handles)
            .map_err(at("spawn"))?;
        let mut startup = STARTUPINFOEXW::default();
        startup.StartupInfo.cb = size_of_val(&startup) as u32;
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
        startup.StartupInfo.hStdInput = handles[0];
        startup.StartupInfo.hStdOutput = handles[1];
        startup.StartupInfo.hStdError = handles[2];
        startup.lpAttributeList = list;
        let mut info = PROCESS_INFORMATION::default();
        check(CreateProcessW(
            wide(exe).as_ptr(),
            wide(cmd).as_mut_ptr(),
            null(),
            null(),
            1,
            EXTENDED_STARTUPINFO_PRESENT
                | CREATE_SUSPENDED
                | CREATE_NO_WINDOW
                | CREATE_UNICODE_ENVIRONMENT,
            env.as_ptr().cast(),
            wide(&spec.work_dir).as_ptr(),
            &startup.StartupInfo,
            &mut info,
        ))
        .map_err(at("spawn:CreateProcessW"))?;
        drop(attrs);
        let process = OwnedHandle::from_raw_handle(info.hProcess);
        let thread = OwnedHandle::from_raw_handle(info.hThread);
        if AssignProcessToJobObject(raw, info.hProcess) == 0
            || ResumeThread(thread.as_raw_handle()) == u32::MAX
        {
            let err = io::Error::last_os_error();
            TerminateProcess(info.hProcess, 1);
            return Err(at("spawn:resume")(err));
        }
        Ok(Process {
            process,
            job,
            port,
            _profile: profile,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows_sys::Win32::{
        Security::{CopySid, EqualSid},
        Storage::FileSystem::{FILE_EXECUTE, FILE_READ_DATA, FILE_WRITE_DATA},
    };

    // Inspect the actual inherited ACL, including entries on newly created files.
    fn grants(path: &Path, sid: PSID) -> io::Result<u32> {
        use windows_sys::Win32::{
            Security::{
                AclSizeInformation, GetAce, GetAclInformation, ACCESS_ALLOWED_ACE, ACE_HEADER,
                ACL_SIZE_INFORMATION, INHERIT_ONLY_ACE,
            },
            System::SystemServices::ACCESS_ALLOWED_ACE_TYPE,
        };

        let mut acl = null_mut();
        let mut descriptor = null_mut();
        unsafe {
            code(GetNamedSecurityInfoW(
                wide(path).as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                null_mut(),
                null_mut(),
                &mut acl,
                null_mut(),
                &mut descriptor,
            ))?;
            // GetAce borrows entries from the descriptor, including inherited grants.
            let result = (|| {
                if acl.is_null() {
                    return Err(io::Error::other("expected a DACL"));
                }
                let mut info = ACL_SIZE_INFORMATION::default();
                check(GetAclInformation(
                    acl,
                    std::ptr::from_mut(&mut info).cast(),
                    size_of_val(&info) as u32,
                    AclSizeInformation,
                ))?;
                let mut mask = 0;
                for i in 0..info.AceCount {
                    let mut raw = null_mut();
                    check(GetAce(acl, i, &mut raw))?;
                    let header = &*raw.cast::<ACE_HEADER>();
                    if u32::from(header.AceType) != ACCESS_ALLOWED_ACE_TYPE
                        || u32::from(header.AceFlags) & INHERIT_ONLY_ACE != 0
                    {
                        continue;
                    }
                    let ace = raw.cast::<ACCESS_ALLOWED_ACE>();
                    let entry_sid = &raw mut (*ace).SidStart;
                    if EqualSid(entry_sid.cast(), sid) != 0 {
                        mask |= (*ace).Mask;
                    }
                }
                Ok(mask)
            })();
            LocalFree(descriptor);
            result
        }
    }

    #[test]
    fn data_tree_traversal_only_reaches_directories_and_is_revoked() -> io::Result<()> {
        let root = env::temp_dir().join(format!("gunther-acl-{}", std::process::id()));
        fs::create_dir(&root)?;
        let inputs = root.join("inputs");
        let work = root.join("work");
        let outputs = work.join("outputs");
        let input = inputs.join("data.csv");
        let output = outputs.join("result.txt");
        let target = root.join("target.exe");
        fs::create_dir(&inputs)?;
        fs::create_dir_all(&outputs)?;
        fs::write(&input, b"data")?;
        fs::write(&target, b"")?;
        let spec = serde_json::from_value(serde_json::json!({
            "executable": target, "work_dir": work, "input_dirs": [inputs]
        }))?;
        let capabilities = SidArray::registry_read()?;
        let profile = Profile::new(&spec, &target, &capabilities.enabled())?;
        fs::write(&output, b"result")?;

        // The profile frees its SID on drop, so retain an independent, aligned copy.
        let mut copy = [0u32; (SECURITY_MAX_SID_SIZE as usize).div_ceil(size_of::<u32>())];
        let sid = copy.as_mut_ptr().cast();
        unsafe { check(CopySid(SECURITY_MAX_SID_SIZE, sid, profile.sid))? };
        for dir in [&inputs, &work, &outputs] {
            assert_ne!(
                grants(dir, sid)? & FILE_TRAVERSE,
                0,
                "no traversal on {dir:?}"
            );
        }
        let rights = FILE_READ_DATA | FILE_WRITE_DATA | FILE_EXECUTE;
        assert_eq!(grants(&input, sid)? & rights, FILE_READ_DATA);
        assert_eq!(
            grants(&output, sid)? & rights,
            FILE_READ_DATA | FILE_WRITE_DATA
        );
        drop(profile);
        for path in [&inputs, &input, &work, &outputs, &output, &target] {
            assert_eq!(grants(path, sid)?, 0, "grant remained on {path:?}");
        }
        fs::remove_dir_all(root)
    }
}
