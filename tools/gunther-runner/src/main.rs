#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "macos")]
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
                0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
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
        self.state.iter().map(|word| format!("{word:08x}")).collect()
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
        for (slot, chunk) in w.iter_mut().zip(block.chunks_exact(4)) {
            *slot = u32::from_be_bytes(chunk.try_into().unwrap());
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
            [a, b, c, d, e, f, g, h] =
                [t1.wrapping_add(t2), a, b, c, d.wrapping_add(t1), e, f, g];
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

fn execute(
    spec: &RunSpec,
    exe: &Path,
    args: &[String],
    deadline: Instant,
    out: &mut RunOutcome,
) -> io::Result<()> {
    if CANCELLED.load(Ordering::Acquire) || Instant::now() >= deadline {
        out.killed = true;
        out.timed_out = Instant::now() >= deadline;
        return Ok(());
    }
    let (stdout, stdout_write) = io::pipe()?;
    let (stderr, stderr_write) = io::pipe()?;
    let mut child = platform::spawn(spec, exe, args, stdout_write, stderr_write)?;
    let stdout = thread::spawn(move || capture(stdout, true));
    let stderr = thread::spawn(move || capture(stderr, false));
    loop {
        if let Some(code) = child.poll()? {
            out.exit_code = code;
            break;
        }
        out.timed_out = Instant::now() >= deadline;
        if out.timed_out || CANCELLED.load(Ordering::Acquire) {
            out.killed = true;
            out.exit_code = -1;
            break;
        }
        thread::sleep(Duration::from_millis(5));
    }
    // Also terminate descendants of a command which exited normally.
    drop(child);
    (out.stdout, out.stdout_sha256) = stdout
        .join()
        .map_err(|_| io::Error::other("stdout capture failed"))??;
    out.stderr = stderr
        .join()
        .map_err(|_| io::Error::other("stderr capture failed"))??
        .0;
    Ok(())
}

fn run(args: &[String], out: &mut RunOutcome, start: Instant) -> io::Result<()> {
    let mut line = String::new();
    io::stdin().read_line(&mut line)?;
    let mut spec: RunSpec = serde_json::from_str(&line)?;
    spec.validate()?;
    platform::init()?;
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
        &env::current_exe()?,
        &selftest::arguments(&spec),
        deadline,
        out,
    )?;
    out.canary_ok = out.exit_code == 0 && !out.killed;
    if out.canary_ok && args.is_empty() {
        execute(&spec, &spec.executable, &spec.args, deadline, out)?;
    }
    out.error = if out.timed_out {
        Some("timeout")
    } else if out.killed {
        Some("cancelled")
    } else if !out.canary_ok {
        Some("containment_breach")
    } else if out.exit_code != 0 {
        Some("command_failed")
    } else {
        None
    }
    .map(String::from);
    out.ok = out.error.is_none();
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
        out.error = Some("invalid_arguments".into());
    } else if let Err(err) = run(&args, &mut out, start) {
        out.containment_detail = err.to_string();
        out.error = Some(
            if out.canary_ok {
                "launch_failed"
            } else {
                "containment_unavailable"
            }
            .into(),
        );
        out.exit_code = -1;
    }
    out.wall_ms = start.elapsed().as_millis();
    println!("{}", serde_json::to_string(&out).unwrap());
}

#[cfg(test)]
mod tests {
    use super::*;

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
