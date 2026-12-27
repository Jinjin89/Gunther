import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

// Archive SHA-256 values from https://github.com/astral-sh/uv/releases/tag/0.9.5
const version = "0.9.5";
const releases = {
  "darwin-arm64": ["aarch64-apple-darwin", "dc098ff224d78ed418e121fd374f655949d2c7031a70f6f6604eaf016a130433"],
  "darwin-x64": ["x86_64-apple-darwin", "58b1d4a25aa8ff99147c2550b33dcf730207fe7e0f9a0d5d36a1bbf36b845aca"],
  "linux-arm64": ["aarch64-unknown-linux-gnu", "9db0c2f6683099f86bfeea47f4134e915f382512278de95b2a0e625957594ff3"],
  "linux-x64": ["x86_64-unknown-linux-gnu", "2cf10babba653310606f8b49876cfb679928669e7ddaa1fb41fb00ce73e64f66"],
  "win32-arm64": ["aarch64-pc-windows-msvc", "4c615aa19e37b2ec7da3370a25a562bb0061ab005081e4539702c059715dc2b0"],
  "win32-x64": ["x86_64-pc-windows-msvc", "515dc53d7553f1357d0abc1f70acd921fbb9e30230b1d9a08737236daa6ee920"],
};

const sha256 = bytes => createHash("sha256").update(bytes).digest("hex");

function hostRelease() {
  const host = `${process.platform}-${process.arch}`;
  if (!releases[host]) throw new Error(`uv ${version} is unavailable for ${host}.`);
  const [target, archiveSha256] = releases[host];
  const windows = process.platform === "win32";
  const asset = `uv-${target}.${windows ? "zip" : "tar.gz"}`;
  return { version, asset, archiveSha256, executable: windows ? "uv.exe" : "uv" };
}

function extractVerified(archive, { asset, archiveSha256, executable }) {
  if (sha256(archive) !== archiveSha256) throw new Error(`SHA-256 verification failed for ${asset}.`);
  const stage = mkdtempSync(join(tmpdir(), "gunther-uv-"));
  try {
    const source = join(stage, asset);
    writeFileSync(source, archive);
    // Windows ships bsdtar, which also understands the release zip files.
    const member = asset.endsWith(".zip") ? executable : `${asset.slice(0, -7)}/${executable}`;
    // Stream just the binary. Never apply archive ownership or modes to host files.
    return execFileSync("tar", ["-xOf", source, member], { maxBuffer: 128 * 1024 * 1024 });
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

export function readPreparedUv(cacheDir) {
  const release = hostRelease();
  const manifest = JSON.parse(readFileSync(join(cacheDir, "manifest.json"), "utf8"));
  if (!manifest || Object.entries(release).some(([key, value]) => manifest[key] !== value)) {
    throw new Error("The uv cache does not match this platform's pinned release.");
  }
  const original = extractVerified(readFileSync(join(cacheDir, release.asset)), release);
  const binary = readFileSync(join(cacheDir, release.executable));
  if (!binary.equals(original) || sha256(binary) !== manifest.sha256 || binary.length !== manifest.bytes) {
    throw new Error("The cached uv executable failed integrity verification.");
  }
  return { binary, manifest };
}

async function prepare(cacheDir, local) {
  const release = hostRelease();
  let archive;
  if (local) {
    archive = readFileSync(local);
  } else {
    const url = `https://github.com/astral-sh/uv/releases/download/${version}/${release.asset}`;
    const response = await fetch(url);
    if (!response.ok) throw new Error(`Could not download ${release.asset} (HTTP ${response.status}).`);
    archive = Buffer.from(await response.arrayBuffer());
  }
  const binary = extractVerified(archive, release);
  const manifest = { ...release, sha256: sha256(binary), bytes: binary.length };
  mkdirSync(cacheDir, { recursive: true });
  const stage = mkdtempSync(join(cacheDir, ".prepare-"));
  try {
    writeFileSync(join(stage, release.asset), archive);
    writeFileSync(join(stage, release.executable), binary);
    if (process.platform !== "win32") chmodSync(join(stage, release.executable), 0o755);
    writeFileSync(join(stage, "manifest.json"), JSON.stringify(manifest, null, 2));
    for (const name of [release.asset, release.executable, "manifest.json"]) {
      renameSync(join(stage, name), join(cacheDir, name));
    }
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
  process.stdout.write(`Prepared ${release.asset} (${binary.length} bytes)\n`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { values } = parseArgs({ options: { local: { type: "string" }, cacheDir: { type: "string" } } });
  await prepare(resolve(values.cacheDir ?? join(import.meta.dirname, "../tools/uv/.cache")), values.local);
}
