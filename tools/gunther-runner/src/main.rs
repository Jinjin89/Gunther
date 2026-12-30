#[cfg(target_os = "linux")]
mod linux;
#[cfg(any(target_os = "macos", all(test, unix)))]
mod macos;
mod selftest;
mod spec;
#[cfg(unix)]
mod unix;
#[cfg(windows)]
mod windows;
#[cfg(unix)]
use unix as platform;
#[cfg(windows)]
use windows as platform;

use spec::{RunOutcome, RunSpec};
use std::{
    env,
    io::{self, Read},
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

static CANCELLED: AtomicBool = AtomicBool::new(false);
const CAPTURE: usize = 64 * 1024;

struct Failure {
    stage: &'static str,
    error: io::Error,
}

fn at(stage: &'static str) -> impl FnOnce(io::Error) -> Failure {
    move |error| Failure { stage, error }
}

// The standalone runner is built offline. SHA-256 (FIPS 180-4, section 6.2)
// needs only eight state words and the last partial block between pipe reads.
struct Sha256 {
    state: [u32; 8],
    tail: [u8; 64],
    bytes: u64,
}

impl Sha256 {
    fn new() -> Self {
        Self {
            state: [
                0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
                0x5be0cd19,
            ],
            tail: [0; 64],
            bytes: 0,
        }
    }

    fn update(&mut self, mut bytes: &[u8]) {
        let used = (self.bytes % 64) as usize;
        self.bytes = self.bytes.wrapping_add(bytes.len() as u64);
        if used != 0 {
            let n = (64 - used).min(bytes.len());
            self.tail[used..used + n].copy_from_slice(&bytes[..n]);
            if used + n < 64 {
                return;
            }
            Self::compress(&mut self.state, &self.tail);
            bytes = &bytes[n..];
        }
        while let Some((block, rest)) = bytes.split_first_chunk::<64>() {
            Self::compress(&mut self.state, block);
            bytes = rest;
        }
        self.tail[..bytes.len()].copy_from_slice(bytes);
    }

    fn finalize(mut self) -> String {
        // Append a 1 bit, zero padding and the original 64-bit big-endian bit count.
        let bits = self.bytes.wrapping_mul(8);
        let used = (self.bytes % 64) as usize;
        let mut padding = [0; 64];
        padding[0] = 0x80;
        let n = if used < 56 { 56 - used } else { 120 - used };
        self.update(&padding[..n]);
        self.update(&bits.to_be_bytes());
        self.state
            .iter()
            .map(|word| format!("{word:08x}"))
            .collect()
    }

    fn compress(state: &mut [u32; 8], block: &[u8; 64]) {
        const K: [u32; 64] = [
            0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
            0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
            0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
            0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
            0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
            0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
            0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
            0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
            0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
            0xc67178f2,
        ];
        let mut w = [0u32; 64];
        for (slot, chunk) in w.iter_mut().zip(block.as_chunks::<4>().0) {
            *slot = u32::from_be_bytes(*chunk);
        }
        for i in 16..64 {
            let x = w[i - 15];
            let y = w[i - 2];
            let s0 = x.rotate_right(7) ^ x.rotate_right(18) ^ (x >> 3);
            let s1 = y.rotate_right(17) ^ y.rotate_right(19) ^ (y >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
        for (k, word) in K.into_iter().zip(w) {
            let sum1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let choice = (e & f) ^ (!e & g);
            let t1 = h
                .wrapping_add(sum1)
                .wrapping_add(choice)
                .wrapping_add(k)
                .wrapping_add(word);
            let sum0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let majority = (a & b) ^ (a & c) ^ (b & c);
            let t2 = sum0.wrapping_add(majority);
            [a, b, c, d, e, f, g, h] = [t1.wrapping_add(t2), a, b, c, d.wrapping_add(t1), e, f, g];
        }
        for (slot, value) in state.iter_mut().zip([a, b, c, d, e, f, g, h]) {
            *slot = slot.wrapping_add(value);
        }
    }
}

fn capture(mut pipe: impl Read, hash: bool) -> io::Result<(String, String)> {
    let mut data = Vec::new();
    let mut digest = hash.then(Sha256::new);
    let mut truncated = false;
    let mut buf = [0; 8192];
    // Hash raw bytes through EOF, even after filling the display excerpt.
    loop {
        let n = match pipe.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        };
        if let Some(digest) = &mut digest {
            digest.update(&buf[..n]);
        }
        let keep = n.min(CAPTURE - data.len());
        data.extend_from_slice(&buf[..keep]);
        truncated |= keep < n;
    }
    let mut text = String::from_utf8_lossy(&data).into_owned();
    if truncated {
        text.push_str("\n[output truncated]");
    }
    let sha256 = digest.map(Sha256::finalize).unwrap_or_default();
    Ok((text, sha256))
}

fn stop_requested(out: &mut RunOutcome, deadline: Instant) -> bool {
    if Instant::now() >= deadline {
        out.timed_out = true;
        out.fail("timeout", "timeout", "execution deadline reached");
    } else if CANCELLED.load(Ordering::Acquire) {
        out.fail("cancelled", "cancelled", "execution cancelled by caller");
    } else {
        return false;
    }
    out.killed = true;
    true
}

trait MonitoredProcess: Sized {
    fn poll(&mut self) -> io::Result<Option<i32>>;
    fn memory_bytes(&self) -> io::Result<Option<u64>>;

    fn job_memory_limit_hit(&self) -> io::Result<bool> {
        Ok(false)
    }

    // Unix reaps the process group in Drop. A Windows job can also finish
    // between notification delivery and termination, so it confirms the kill.
    fn finish(self, kill_requested: bool) -> bool {
        drop(self);
        kill_requested
    }
}

fn execute(
    spec: &RunSpec,
    exe: &Path,
    args: &[String],
    deadline: Instant,
    out: &mut RunOutcome,
) -> Result<(), Failure> {
    out.exit_code = -1;
    if stop_requested(out, deadline) {
        return Ok(());
    }
    let (stdout, stdout_write) = io::pipe().map_err(at("prepare"))?;
    let (stderr, stderr_write) = io::pipe().map_err(at("prepare"))?;
    let child = platform::spawn(spec, exe, args, stdout_write, stderr_write)?;
    supervise(
        child,
        stdout,
        stderr,
        spec.memory_limit_bytes(),
        deadline,
        out,
    )
}

fn supervise(
    mut child: impl MonitoredProcess,
    stdout: io::PipeReader,
    stderr: io::PipeReader,
    limit: u64,
    deadline: Instant,
    out: &mut RunOutcome,
) -> Result<(), Failure> {
    let stdout = thread::spawn(move || capture(stdout, true));
    let stderr = thread::spawn(move || capture(stderr, false));
    loop {
        let status = match child.poll() {
            Ok(status) => status,
            Err(e) => {
                out.killed = true;
                out.failure_errno = e.raw_os_error();
                out.fail("containment_unavailable", "wait", e);
                break;
            }
        };
        if let Some(code) = status {
            out.exit_code = code;
        }
        // A job can reject an allocation and let the guest exit on its own.
        // Drain its notifications even on exit, but never sample a reaped PID.
        let exceeded = child.job_memory_limit_hit().and_then(|hit| {
            if hit || status.is_some() {
                return Ok(hit);
            }
            child
                .memory_bytes()
                .map(|bytes| bytes.is_some_and(|n| n > limit))
        });
        match exceeded {
            Err(e) => {
                out.killed = status.is_none();
                out.failure_errno = e.raw_os_error();
                out.fail("containment_unavailable", "memory_check", e);
                break;
            }
            Ok(true) => {
                out.killed = status.is_none();
                out.fail(
                    "memory_limit",
                    "memory_limit",
                    format!("exceeded {} MiB memory limit", limit / (1024 * 1024)),
                );
                break;
            }
            Ok(false) if status.is_some() || stop_requested(out, deadline) => break,
            Ok(false) => {}
        }
        thread::sleep(Duration::from_millis(5));
    }
    out.killed = child.finish(out.killed);
    // Join both readers even on monitor failure and preserve the first error.
    let output = stdout
        .join()
        .unwrap_or_else(|_| Err(io::Error::other("stdout capture failed")))
        .map(|captured| (out.stdout, out.stdout_sha256) = captured);
    let errors = stderr
        .join()
        .unwrap_or_else(|_| Err(io::Error::other("stderr capture failed")))
        .map(|(text, _)| out.stderr = text);
    if out.error.is_none() {
        output.and(errors).map_err(at("capture"))?;
    }
    Ok(())
}

fn parse_spec(line: &str) -> io::Result<RunSpec> {
    let mut spec: RunSpec = serde_json::from_str(line)?;
    spec.validate()?;
    Ok(spec)
}

fn run(args: &[String], out: &mut RunOutcome, start: Instant) -> Result<(), Failure> {
    let mut line = String::new();
    io::stdin().read_line(&mut line).map_err(at("validate"))?;
    let spec = parse_spec(&line).map_err(at("validate"))?;
    platform::init().map_err(at("init"))?;
    // A newline frames a live request, whose owner keeps stdin open until completion.
    if line.ends_with('\n') {
        thread::spawn(|| {
            let _ = io::stdin().read(&mut [0u8; 1]);
            CANCELLED.store(true, Ordering::Release);
        });
    }
    let deadline = start + Duration::from_secs(spec.timeout_seconds.into());
    execute(
        &spec,
        &env::current_exe().map_err(at("prepare"))?,
        &selftest::arguments(&spec),
        deadline,
        out,
    )?;
    if out.error.is_none() {
        selftest::verify(out);
    }
    if out.canary_ok && args.is_empty() {
        execute(&spec, &spec.executable, &spec.args, deadline, out)?;
        if out.error.is_none() && out.exit_code != 0 {
            out.fail(
                "command_failed",
                "command",
                format!("process exited with status {}", out.exit_code),
            );
        }
    }
    Ok(())
}

fn main() {
    let start = Instant::now();
    let args: Vec<_> = env::args().skip(1).collect();
    if let Some(ok) = selftest::check(&args) {
        std::process::exit(if ok { 0 } else { 1 });
    }
    let mut out = RunOutcome {
        exit_code: -1,
        containment_mode: platform::MODE,
        ..Default::default()
    };
    if !args.is_empty() && args != ["--selftest"] {
        out.fail(
            "invalid_arguments",
            "validate",
            "expected no arguments or --selftest",
        );
    } else if let Err(Failure { stage, error }) = run(&args, &mut out, start) {
        let kind = if stage == "validate" {
            "invalid_arguments"
        } else if out.canary_ok {
            "launch_failed"
        } else {
            "containment_unavailable"
        };
        out.failure_errno = error.raw_os_error();
        out.fail(kind, stage, error);
        out.exit_code = -1;
    }
    out.ok = out.error.is_none() && out.canary_ok;
    out.wall_ms = start.elapsed().as_millis();
    println!("{}", serde_json::to_string(&out).unwrap());
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    enum Event {
        WaitError,
        MemoryError,
        JobLimit(Option<i32>),
    }

    struct TestChild(Event, io::PipeWriter, io::PipeWriter);

    impl MonitoredProcess for TestChild {
        fn poll(&mut self) -> io::Result<Option<i32>> {
            match self.0 {
                Event::WaitError => Err(io::Error::from_raw_os_error(5)),
                Event::MemoryError => Ok(None),
                Event::JobLimit(status) => Ok(status),
            }
        }

        fn memory_bytes(&self) -> io::Result<Option<u64>> {
            assert!(matches!(self.0, Event::MemoryError));
            Err(io::Error::from_raw_os_error(5))
        }

        fn job_memory_limit_hit(&self) -> io::Result<bool> {
            Ok(matches!(self.0, Event::JobLimit(_)))
        }
    }

    impl Drop for TestChild {
        fn drop(&mut self) {
            // These bytes are only observable if supervision waits for teardown.
            self.1.write_all(b"partial output").unwrap();
            self.2.write_all(b"diagnostic").unwrap();
        }
    }

    fn supervised_outcome(event: Event) -> RunOutcome {
        let (stdout, out_writer) = io::pipe().unwrap();
        let (stderr, err_writer) = io::pipe().unwrap();
        let mut out = RunOutcome {
            canary_ok: true,
            exit_code: -1,
            ..Default::default()
        };
        let child = TestChild(event, out_writer, err_writer);
        supervise(
            child,
            stdout,
            stderr,
            1024 * 1024,
            Instant::now() + Duration::from_secs(1),
            &mut out,
        )
        .unwrap_or_else(|e| panic!("{}: {}", e.stage, e.error));
        out
    }

    #[test]
    fn monitor_errors_reap_and_preserve_both_streams() {
        for (event, stage) in [
            (Event::WaitError, "wait"),
            (Event::MemoryError, "memory_check"),
        ] {
            let out = supervised_outcome(event);
            assert!(out.killed && !out.timed_out && out.canary_ok);
            assert_eq!(out.error.as_deref(), Some("containment_unavailable"));
            assert_eq!(out.failure_stage.as_deref(), Some(stage));
            assert_eq!(out.failure_errno, Some(5));
            assert_eq!(out.stdout, "partial output");
            assert_eq!(
                out.stdout_sha256,
                capture(&b"partial output"[..], true).unwrap().1
            );
            assert_eq!(out.stderr, "diagnostic");
        }
    }

    #[test]
    fn job_memory_limit_is_reported_even_after_normal_exit() {
        for status in [Some(0), Some(1), None] {
            let out = supervised_outcome(Event::JobLimit(status));
            assert_eq!(out.exit_code, status.unwrap_or(-1));
            assert_eq!(out.killed, status.is_none());
            assert_eq!(out.error.as_deref(), Some("memory_limit"));
            assert_eq!(out.failure_stage.as_deref(), Some("memory_limit"));
        }
    }

    #[test]
    fn canary_requires_a_marker_and_a_clean_exit() {
        for (code, stderr, failure) in [
            (0, "gunther-canary:ok\n", None),
            (0, "", Some("canary:wrapper_failed")),
            (1, "gunther-canary:ok\n", Some("canary:wrapper_failed")),
            (
                1,
                "gunther-canary:breach:read_secret\n",
                Some("canary:read_secret"),
            ),
        ] {
            let mut out = RunOutcome {
                exit_code: code,
                stderr: stderr.into(),
                ..Default::default()
            };
            selftest::verify(&mut out);
            assert_eq!(out.canary_ok, failure.is_none());
            assert_eq!(out.failure_stage.as_deref(), failure);
            let json = serde_json::to_value(&out).unwrap();
            assert_eq!(json.get("failure_stage").is_some(), failure.is_some());
            assert!(json.get("failure_errno").is_none());
        }
        let mut out = RunOutcome {
            exit_code: 1,
            stderr: format!("profile error {}\nend", "x".repeat(2048)),
            ..Default::default()
        };
        selftest::verify(&mut out);
        assert_eq!(out.error.as_deref(), Some("containment_unavailable"));
        assert!(out
            .containment_detail
            .starts_with("canary:wrapper_failed: "));
        assert!(out.containment_detail.contains("profile error"));
        assert!(!out.containment_detail.ends_with("end"));
    }

    #[cfg(unix)]
    #[test]
    fn decodes_only_complete_pre_exec_failures() {
        let stages = [
            "pre_exec:setsid",
            "pre_exec:setrlimit(RLIMIT_NOFILE)",
            "pre_exec:setrlimit(RLIMIT_CORE)",
            "pre_exec:apply",
        ];
        for (i, expected) in stages.into_iter().enumerate() {
            let mut record = [0u8; 8];
            record[0] = (i + 1) as u8;
            record[4..].copy_from_slice(&libc::EINVAL.to_le_bytes());
            let failure = unix::pre_exec_failure(&record[..]).unwrap();
            assert_eq!(failure.stage, expected);
            assert_eq!(failure.error.raw_os_error(), Some(libc::EINVAL));
            assert!(unix::pre_exec_failure(&record[..7]).is_none());
            record[1] = 1;
            assert!(unix::pre_exec_failure(&record[..]).is_none());
        }
        assert!(unix::pre_exec_failure(&[99, 0, 0, 0, 1, 0, 0, 0][..]).is_none());
    }

    #[test]
    fn sha256_known_answers_across_read_boundaries() {
        assert_eq!(
            Sha256::new().finalize(),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        let mut hash = Sha256::new();
        for part in b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq".chunks(7) {
            hash.update(part);
        }
        assert_eq!(
            hash.finalize(),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        let mut hash = Sha256::new();
        for _ in 0..1000 {
            hash.update(&[b'a'; 1000]);
        }
        assert_eq!(
            hash.finalize(),
            "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"
        );
    }

    #[test]
    fn caps_and_drains_output() {
        let mut bytes = vec![b'x'; CAPTURE * 3];
        bytes.push(0xff);
        let (result, hash) = capture(&bytes[..], true).unwrap();
        assert_eq!(result.matches('x').count(), CAPTURE);
        assert!(result.ends_with("[output truncated]"));
        let mut raw = Sha256::new();
        raw.update(&bytes);
        assert_eq!(hash, raw.finalize());
        bytes.push(0);
        let (same_excerpt, different_hash) = capture(&bytes[..], true).unwrap();
        assert_eq!(result, same_excerpt);
        assert_ne!(hash, different_hash);
    }
}
