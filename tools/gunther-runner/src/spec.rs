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
    // Seatbelt also needs metadata on the route to a symlinked grant.
    #[cfg(target_os = "macos")]
    #[serde(skip)]
    pub directory_aliases: Vec<PathBuf>,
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
    #[serde(skip_serializing_if = "Option::is_none")]
    pub failure_stage: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub failure_errno: Option<i32>,
}

impl RunOutcome {
    pub fn fail(&mut self, error: &str, stage: &str, reason: impl std::fmt::Display) {
        self.error = Some(error.into());
        self.failure_stage = Some(stage.into());
        self.containment_detail = format!("{stage}: {reason}");
    }
}

pub fn invalid(msg: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, msg)
}

fn overlap(a: &Path, b: &Path) -> bool {
    a.starts_with(b) || b.starts_with(a)
}

fn has_vault_component(path: &Path) -> bool {
    path.components()
        .any(|c| c.as_os_str().eq_ignore_ascii_case(".gunther"))
}

fn canonical_forbidden(path: &Path) -> io::Result<PathBuf> {
    if !path.is_absolute()
        || path
            .components()
            .any(|c| c == std::path::Component::ParentDir)
    {
        return Err(invalid("invalid forbidden path"));
    }
    // The vault may not exist yet. Resolve aliases in the existing prefix
    // before checking grants against the complete, prospective path.
    let mut prefix = path;
    loop {
        match prefix.canonicalize() {
            Ok(mut resolved) => {
                if prefix != path {
                    resolved.push(path.strip_prefix(prefix).unwrap());
                }
                return Ok(resolved);
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                prefix = prefix.parent().ok_or(e)?;
            }
            Err(e) => return Err(e),
        }
    }
}

impl RunSpec {
    pub fn memory_limit_bytes(&self) -> u64 {
        u64::from(self.memory_limit_mb) * 1024 * 1024
    }

    pub fn validate(&mut self) -> io::Result<()> {
        if self.timeout_seconds == 0 || self.memory_limit_mb == 0 {
            return Err(invalid("limits must be positive"));
        }
        if !self.executable.is_absolute() || !fs::metadata(&self.executable)?.is_file() {
            return Err(invalid("expected absolute executable path"));
        }
        if self.args.iter().any(|arg| arg.contains('\0')) {
            return Err(invalid("invalid argument"));
        }
        for p in &mut self.forbidden_paths {
            *p = canonical_forbidden(p)?;
        }
        for p in std::iter::once(&mut self.work_dir)
            .chain(&mut self.input_dirs)
            .chain(&mut self.runtime_dirs)
        {
            if !p.is_absolute() || !fs::metadata(&*p)?.is_dir() {
                return Err(invalid("expected absolute directory"));
            }
            let canonical = p.canonicalize()?;
            #[cfg(target_os = "macos")]
            if *p != canonical {
                self.directory_aliases.push(p.clone());
            }
            *p = canonical;
            if p.parent().is_none()
                || p == Path::new("/root")
                || p == Path::new("/home")
                || env::var_os("HOME").is_some_and(|h| Path::new(&h).starts_with(&*p))
                || has_vault_component(p)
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

    pub fn forbidden_literal(&self, p: &Path) -> bool {
        has_vault_component(p) || self.forbidden_paths.iter().any(|f| p.starts_with(f))
    }

    pub fn check_allowed(&self, p: &Path) -> io::Result<()> {
        // Subtree grants must also exclude parents of protected locations.
        if self.forbidden_literal(p) || self.forbidden_paths.iter().any(|f| f.starts_with(p)) {
            return Err(invalid("grant overlaps forbidden path"));
        }
        Ok(())
    }

    pub fn environment(&self) -> BTreeMap<String, String> {
        let tmp = self.work_dir.join("tmp");
        let mut vars = BTreeMap::new();
        #[cfg(unix)]
        vars.insert("PATH".into(), "/usr/bin:/bin".into());
        #[cfg(windows)]
        if let Ok(root) = env::var("SystemRoot") {
            vars.insert("PATH".into(), format!(r"{root}\System32"));
            vars.insert("SystemRoot".into(), root);
        }
        let locale = if cfg!(target_os = "macos") {
            "en_US.UTF-8"
        } else {
            "C.UTF-8"
        };
        for key in ["LANG", "LC_ALL"] {
            vars.insert(key.into(), locale.into());
        }
        vars.insert("HOME".into(), self.work_dir.to_string_lossy().into_owned());
        for key in ["TMPDIR", "TEMP", "TMP"] {
            vars.insert(key.into(), tmp.to_string_lossy().into_owned());
        }
        // AppContainer startup needs LOCALAPPDATA in the explicit child environment.
        #[cfg(windows)]
        vars.insert("LOCALAPPDATA".into(), tmp.to_string_lossy().into_owned());
        vars.insert(
            "MPLCONFIGDIR".into(),
            tmp.join("mpl").to_string_lossy().into_owned(),
        );
        for key in ["PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE", "PYTHONUTF8"] {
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

    #[cfg(unix)]
    #[test]
    fn nonexistent_forbidden_tail_resolves_existing_symlink() {
        let dir = env::temp_dir().join(format!("gunther-forbidden-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let alias = dir.join("alias");
        std::os::unix::fs::symlink(&dir, &alias).unwrap();
        let target = canonical_forbidden(&alias.join("future/vault")).unwrap();
        assert_eq!(target, dir.canonicalize().unwrap().join("future/vault"));
        assert!(canonical_forbidden(&alias.join("future/../vault")).is_err());
        fs::remove_file(alias).unwrap();
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn no_ambient_secrets_or_loader_overrides() {
        let spec: RunSpec = serde_json::from_str(r#"{"executable":"/bin/true","work_dir":"/work","extra_env":{"LD_PRELOAD":"x","API_KEY":"private","TZ":"UTC"}}"#).unwrap();
        let env = spec.environment();
        assert_eq!(env["TZ"], "UTC");
        assert_eq!(env["PYTHONUTF8"], "1");
        #[cfg(windows)]
        assert_eq!(Path::new(&env["LOCALAPPDATA"]), spec.work_dir.join("tmp"));
        assert_eq!(Path::new(&env["MPLCONFIGDIR"]), Path::new("/work/tmp/mpl"));
        assert!(!env.contains_key("LD_PRELOAD") && !env.contains_key("API_KEY"));
    }
}
