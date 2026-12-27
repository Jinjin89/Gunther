use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    env, fs, io,
    path::{Path, PathBuf},
};

#[derive(Deserialize, Debug)]
#[serde(deny_unknown_fields)]
pub struct RunSpec {
    pub executable: PathBuf,
    #[serde(default)]
    pub args: Vec<String>,
    pub work_dir: PathBuf,
    #[serde(default)]
    pub input_dirs: Vec<PathBuf>,
    #[serde(default)]
    pub runtime_dirs: Vec<PathBuf>,
    #[serde(default)]
    pub forbidden_paths: Vec<PathBuf>,
    pub canary_read_path: Option<PathBuf>,
    pub canary_write_dir: Option<PathBuf>,
    #[serde(default = "timeout")]
    pub timeout_seconds: u32,
    #[serde(default = "memory")]
    pub memory_limit_mb: u32,
    #[serde(default)]
    pub allow_network: bool,
    #[serde(default)]
    pub extra_env: BTreeMap<String, String>,
}
fn timeout() -> u32 {
    30
}
fn memory() -> u32 {
    1024
}

#[derive(Serialize, Default)]
pub struct RunOutcome {
    pub ok: bool,
    pub exit_code: i32,
    pub timed_out: bool,
    pub killed: bool,
    pub wall_ms: u128,
    pub stdout: String,
    pub stdout_sha256: String,
    pub stderr: String,
    pub canary_ok: bool,
    pub containment_mode: &'static str,
    pub containment_detail: String,
    pub error: Option<String>,
}

pub fn invalid(msg: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, msg)
}

fn overlap(a: &Path, b: &Path) -> bool {
    a.starts_with(b) || b.starts_with(a)
}

impl RunSpec {
    pub fn validate(&mut self) -> io::Result<()> {
        if self.timeout_seconds == 0 || self.memory_limit_mb == 0 {
            return Err(invalid("limits must be positive"));
        }
        if !self.executable.is_absolute() || !self.executable.is_file() {
            return Err(invalid("expected absolute executable path"));
        }
        if self.args.iter().any(|arg| arg.contains('\0')) {
            return Err(invalid("invalid argument"));
        }
        for p in &mut self.forbidden_paths {
            if !p.is_absolute() || p.components().any(|c| c == std::path::Component::ParentDir) {
                return Err(invalid("invalid forbidden path"));
            }
            if p.try_exists()? {
                *p = p.canonicalize()?;
            }
        }
        for p in std::iter::once(&mut self.work_dir)
            .chain(&mut self.input_dirs)
            .chain(&mut self.runtime_dirs)
        {
            if !p.is_absolute() || !p.is_dir() {
                return Err(invalid("expected absolute directory"));
            }
            *p = p.canonicalize()?;
            if p.parent().is_none()
                || p == Path::new("/root")
                || p == Path::new("/home")
                || env::var_os("HOME").is_some_and(|h| Path::new(&h).starts_with(&*p))
                || p.components()
                    .any(|c| c.as_os_str().eq_ignore_ascii_case(".gunther"))
                || self.forbidden_paths.iter().any(|f| overlap(f, p))
            {
                return Err(invalid("directory overlaps a protected location"));
            }
        }
        if self
            .input_dirs
            .iter()
            .chain(&self.runtime_dirs)
            .any(|d| overlap(&self.work_dir, d))
            || self
                .input_dirs
                .iter()
                .any(|i| self.runtime_dirs.iter().any(|r| overlap(i, r)))
        {
            return Err(invalid("input, runtime and work roots must be separate"));
        }
        self.check_allowed(&self.executable.canonicalize()?)?;
        let tmp = self.work_dir.join("tmp");
        if !tmp.try_exists()? {
            fs::create_dir(&tmp)?;
        }
        if !tmp.is_dir() || tmp.canonicalize()? != tmp {
            return Err(invalid("invalid scratch directory"));
        }
        Ok(())
    }

    pub fn check_allowed(&self, p: &Path) -> io::Result<()> {
        if p.components()
            .any(|c| c.as_os_str().eq_ignore_ascii_case(".gunther"))
            || self.forbidden_paths.iter().any(|f| overlap(f, p))
        {
            return Err(invalid("grant overlaps forbidden path"));
        }
        Ok(())
    }

    pub fn environment(&self) -> BTreeMap<String, String> {
        let tmp = self.work_dir.join("tmp").to_string_lossy().into_owned();
        let mut vars = BTreeMap::new();
        #[cfg(unix)]
        vars.insert("PATH".into(), "/usr/bin:/bin".into());
        #[cfg(windows)]
        if let Ok(root) = env::var("SystemRoot") {
            vars.insert("PATH".into(), format!(r"{root}\System32"));
            vars.insert("SystemRoot".into(), root);
        }
        for key in ["LANG", "LC_ALL"] {
            vars.insert(key.into(), "C.UTF-8".into());
        }
        vars.insert("HOME".into(), self.work_dir.to_string_lossy().into_owned());
        for key in ["TMPDIR", "TEMP", "TMP"] {
            vars.insert(key.into(), tmp.clone());
        }
        for key in ["PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"] {
            vars.insert(key.into(), "1".into());
        }
        for key in ["OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"] {
            vars.insert(key.into(), "2".into());
        }
        for (key, value) in &self.extra_env {
            if matches!(
                key.as_str(),
                "TZ" | "MPLBACKEND" | "NO_COLOR" | "TERM" | "LANG" | "LC_ALL"
            ) && !value.contains('\0')
            {
                vars.insert(key.clone(), value.clone());
            }
        }
        vars
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn no_ambient_secrets_or_loader_overrides() {
        let spec: RunSpec = serde_json::from_str(r#"{"executable":"/bin/true","work_dir":"/work","extra_env":{"LD_PRELOAD":"x","API_KEY":"private","TZ":"UTC"}}"#).unwrap();
        let env = spec.environment();
        assert_eq!(env["TZ"], "UTC");
        assert!(!env.contains_key("LD_PRELOAD") && !env.contains_key("API_KEY"));
    }
}
