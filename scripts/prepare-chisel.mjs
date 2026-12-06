import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { gunzipSync } from "node:zlib";

const version = "1.12.0";
const releases = {
  "darwin-arm64": ["darwin_arm64.gz", "707a4b932eea214765146504a0df246cefc415b4297af65a80dd67cf69ba85a9"],
  "darwin-x64": ["darwin_amd64.gz", "4aeae36c867f11c8e8c3f2b913a0e063ea3c6d29e1c14a52ed2e6eef8cfc4395"],
  "linux-x64": ["linux_amd64.gz", "f3f180f1d93aa72cce4e6386f98cc06569a0146fbd65eb4423cf83e6434bcfe6"],
  "linux-arm64": ["linux_arm64.gz", "2ec6152cd2c74fe0146d4d79e4e7aa174521368c56e433d55e023a92ea404ec3"],
  "win32-x64": ["windows_amd64.zip", "600a8ad6f03bc7f6d285fd01ab6a3f8a657204adaafa5666ade9451d18df1ebc"],
  "win32-arm64": ["windows_arm64.zip", "907e1538ab86522fa4b11d7e45192b5f54e74beb88745093f6b2ca5b6e4efbc8"],
};

const sha256 = bytes => createHash("sha256").update(bytes).digest("hex");

function hostRelease() {
  const host = `${process.platform}-${process.arch}`;
  const release = releases[host];
  if (!release) throw new Error(`Chisel ${version} is unavailable for ${host}.`);
  const [suffix, archiveSha256] = release;
  return {
    version,
    asset: `chisel_${version}_${suffix}`,
    archiveSha256,
    executable: process.platform === "win32" ? "chisel.exe" : "chisel",
  };
}

function extractVerified(archive, { asset, archiveSha256, executable }) {
  if (sha256(archive) !== archiveSha256) {
    throw new Error(`SHA-256 verification failed for ${asset}.`);
  }
  if (asset.endsWith(".gz")) return gunzipSync(archive);

  const folder = mkdtempSync(join(tmpdir(), "gunther-chisel-"));
  try {
    const source = join(folder, asset);
    writeFileSync(source, archive);
    execFileSync("powershell.exe", [
      "-NoProfile", "-NonInteractive", "-Command",
      "Expand-Archive -LiteralPath $env:GUNTHER_CHISEL_ARCHIVE -DestinationPath $env:GUNTHER_CHISEL_DESTINATION",
    ], { env: { ...process.env, GUNTHER_CHISEL_ARCHIVE: source, GUNTHER_CHISEL_DESTINATION: folder } });
    return readFileSync(join(folder, executable));
  } finally {
    rmSync(folder, { recursive: true, force: true });
  }
}

export function readPreparedChisel(cacheDir) {
  const release = hostRelease();
  const manifest = JSON.parse(readFileSync(join(cacheDir, "manifest.json"), "utf8"));
  if (!manifest || Object.entries(release).some(([key, value]) => manifest[key] !== value)) {
    throw new Error("The Chisel cache does not match this platform's pinned release.");
  }

  // Verify the cache against the pinned archive as well as the local manifest.
  const archive = readFileSync(join(cacheDir, release.asset));
  const original = extractVerified(archive, release);
  const binary = readFileSync(join(cacheDir, release.executable));
  if (sha256(binary) !== manifest.sha256 || !binary.equals(original)) {
    throw new Error("The cached Chisel executable failed integrity verification.");
  }
  return { binary, manifest };
}

async function prepare(cacheDir, localArchive) {
  const release = hostRelease();
  let archive;
  if (localArchive) {
    archive = readFileSync(localArchive);
  } else {
    const response = await fetch(`https://github.com/jpillora/chisel/releases/download/v${version}/${release.asset}`);
    if (!response.ok) throw new Error(`Could not download ${release.asset} (HTTP ${response.status}).`);
    archive = Buffer.from(await response.arrayBuffer());
  }
  const binary = extractVerified(archive, release);
  const manifest = { ...release, sha256: sha256(binary) };

  mkdirSync(cacheDir, { recursive: true });
  const stage = mkdtempSync(join(cacheDir, ".prepare-"));
  try {
    writeFileSync(join(stage, release.asset), archive);
    const executable = join(stage, release.executable);
    writeFileSync(executable, binary);
    if (process.platform !== "win32") chmodSync(executable, 0o755);
    writeFileSync(join(stage, "manifest.json"), JSON.stringify(manifest, null, 2));
    for (const name of [release.asset, release.executable, "manifest.json"]) {
      renameSync(join(stage, name), join(cacheDir, name));
    }
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
  process.stdout.write(`Prepared ${release.asset}\n`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { values } = parseArgs({ options: { archive: { type: "string" } } });
  await prepare(resolve(import.meta.dirname, "../tools/chisel/.cache"), values.archive);
}
