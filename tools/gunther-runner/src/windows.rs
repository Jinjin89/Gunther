use crate::spec::RunSpec;
use std::{
    env,
    ffi::OsStr,
    fs::File,
    io::{self, PipeWriter},
    os::windows::{
        ffi::OsStrExt,
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
    },
    path::{Path, PathBuf},
    ptr::{null, null_mut},
    time::{SystemTime, UNIX_EPOCH},
};
use windows_sys::Win32::{
    Foundation::*,
    Security::{
        Authorization::*, FreeSid, Isolation::*, DACL_SECURITY_INFORMATION, PSID,
        SECURITY_CAPABILITIES, SUB_CONTAINERS_AND_OBJECTS_INHERIT,
    },
    Storage::FileSystem::{DELETE, FILE_GENERIC_EXECUTE, FILE_GENERIC_READ, FILE_GENERIC_WRITE},
    System::{
        JobObjects::*, LibraryLoader::*, Threading::*,
        WindowsProgramming::PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT,
    },
};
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

struct Profile {
    name: Vec<u16>,
    sid: PSID,
    grants: Vec<PathBuf>,
}
impl Profile {
    fn new(spec: &RunSpec) -> io::Result<Self> {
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
                null(),
                0,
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
        p.grant(&env::current_exe()?, rx)?;
        if !spec
            .runtime_dirs
            .iter()
            .any(|path| spec.executable.starts_with(path))
        {
            p.grant(&spec.executable, rx)?;
        }
        Ok(p)
    }
    fn grant(&mut self, path: &Path, mask: u32) -> io::Result<()> {
        self.acl(path, mask)?;
        self.grants.push(path.to_owned());
        Ok(())
    }
    fn acl(&self, path: &Path, mask: u32) -> io::Result<()> {
        let name = wide(path);
        let mut old = null_mut();
        let mut new = null_mut();
        let mut descriptor = null_mut();
        let entry = EXPLICIT_ACCESS_W {
            grfAccessPermissions: mask,
            grfAccessMode: if mask == 0 {
                REVOKE_ACCESS
            } else {
                GRANT_ACCESS
            },
            grfInheritance: if path.is_dir() {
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
            let result = code(SetEntriesInAclW(1, &entry, old, &mut new));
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
        for path in self.grants.iter().rev() {
            let _ = self.acl(path, 0);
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
    _profile: Profile,
}
impl Process {
    pub fn poll(&mut self) -> io::Result<Option<i32>> {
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
}
impl Drop for Process {
    fn drop(&mut self) {
        unsafe {
            TerminateJobObject(self.job.as_raw_handle(), 1);
            WaitForSingleObject(self.process.as_raw_handle(), 400);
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
    let profile = Profile::new(spec)?;
    let caps = SECURITY_CAPABILITIES {
        AppContainerSid: profile.sid,
        ..Default::default()
    };
    let stdin = File::open("NUL")?;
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
            return Err(io::Error::last_os_error());
        }
        let job = OwnedHandle::from_raw_handle(raw);
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags =
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_JOB_MEMORY;
        limits.JobMemoryLimit = spec.memory_limit_mb as usize * 1024 * 1024;
        check(SetInformationJobObject(
            raw,
            JobObjectExtendedLimitInformation,
            (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            size_of_val(&limits) as u32,
        ))?;
        let mut bytes = 0;
        InitializeProcThreadAttributeList(null_mut(), 3, 0, &mut bytes);
        let mut buffer = vec![0usize; bytes.div_ceil(size_of::<usize>())];
        let list = buffer.as_mut_ptr().cast();
        check(InitializeProcThreadAttributeList(list, 3, 0, &mut bytes))?;
        let attrs = Attributes(list);
        let opt_out = PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT;
        attrs.set(PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, &caps)?;
        attrs.set(
            PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY,
            &opt_out,
        )?;
        for h in handles {
            check(SetHandleInformation(
                h,
                HANDLE_FLAG_INHERIT,
                HANDLE_FLAG_INHERIT,
            ))?;
        }
        attrs.set(PROC_THREAD_ATTRIBUTE_HANDLE_LIST, &handles)?;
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
        ))?;
        let process = OwnedHandle::from_raw_handle(info.hProcess);
        let thread = OwnedHandle::from_raw_handle(info.hThread);
        if AssignProcessToJobObject(raw, info.hProcess) == 0
            || ResumeThread(thread.as_raw_handle()) == u32::MAX
        {
            let err = io::Error::last_os_error();
            TerminateProcess(info.hProcess, 1);
            return Err(err);
        }
        Ok(Process {
            process,
            job,
            _profile: profile,
        })
    }
}
