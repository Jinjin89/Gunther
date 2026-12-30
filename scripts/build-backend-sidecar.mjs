import { createHash } from "node:crypto";
import { readdirSync, statSync, mkdirSync, chmodSync, existsSync, readFileSync, writeFileSync, cpSync, rmSync } from "node:fs";
import { join, resolve } from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { runBuildStep } from "./build-step.mjs";
import { parserManifestIsCurrent } from "./parser-inputs.mjs";
import { readPreparedChisel } from "./prepare-chisel.mjs";
import { readPreparedUv } from "./prepare-uv.mjs";

// A folder, not --onefile: one-file helpers unpack ~200 MB on every launch.
const root = resolve(import.meta.dirname, "..");
const backendRoot = join(root, "apps", "backend");
// Compile the exact shared slide renderer before freezing the helper. The worker speaks
// CDP directly, so the installed application never needs Node, Vite or Playwright.
if (!process.argv.includes("--if-missing")) {
  runBuildStep(process.execPath, [join(root, "scripts/build-slide-renderer.mjs")], { cwd: root });
}
const renderDir = join(root, "apps/desktop/render-dist");
const slideBrowserDir = join(root, "tools/slide-browser/.cache");
const withSlideBrowser = !process.argv.includes("--without-slide-browser")
  && (!process.argv.includes("--if-missing") || existsSync(join(slideBrowserDir, "manifest.json")));
if (withSlideBrowser && !existsSync(join(slideBrowserDir, "manifest.json"))) {
  runBuildStep(process.execPath, [join(root, "scripts/prepare-slide-browser.mjs")], { cwd: root });
}
const chiselCacheDir = join(root, "tools/chisel/.cache");
const withChisel = !process.argv.includes("--without-chisel")
  && (!process.argv.includes("--if-missing") || existsSync(join(chiselCacheDir, "manifest.json")));
if (withChisel && !existsSync(join(chiselCacheDir, "manifest.json"))) {
  runBuildStep(process.execPath, [join(root, "scripts/prepare-chisel.mjs")], { cwd: root });
}
if (!withChisel) process.stderr.write("WARN: Building backend helper without bundled Chisel relay client.\n");
const chisel = withChisel ? readPreparedChisel(chiselCacheDir) : null;
const uvCacheDir = join(root, "tools/uv/.cache");
const withActionsRuntime = !process.argv.includes("--without-actions-runtime")
  && (!process.argv.includes("--if-missing") || existsSync(join(uvCacheDir, "manifest.json")));
if (withActionsRuntime && !existsSync(join(uvCacheDir, "manifest.json"))) {
  runBuildStep(process.execPath, [join(root, "scripts/prepare-uv.mjs")], { cwd: root });
}
const uvPrepared = withActionsRuntime ? readPreparedUv(uvCacheDir) : null;
const runnerCrateDir = join(root, "tools/gunther-runner");
const runnerExeName = process.platform === "win32" ? "gunther-runner.exe" : "gunther-runner";
const runnerBinaryPath = join(runnerCrateDir, "target", "release", runnerExeName);
if (withActionsRuntime && (!process.argv.includes("--if-missing") || !existsSync(runnerBinaryPath))) {
  runBuildStep("cargo", ["build", "--release", "--manifest-path", join(runnerCrateDir, "Cargo.toml")], { cwd: root });
}
const runnerSha256 = withActionsRuntime && existsSync(runnerBinaryPath)
  ? createHash("sha256").update(readFileSync(runnerBinaryPath)).digest("hex")
  : null;
const pyinstallerRoot = join(backendRoot, ".pyinstaller");
const isMac = process.platform === "darwin";
const frozenName = isMac ? "GuntherBackend" : "gunther-backend";
const completedOutput = join(pyinstallerRoot, "dist", isMac ? "GuntherBackend.app" : "gunther-backend");
const visionSource = join(backendRoot, "gunther", "vision_ocr.m");
const visionBuildDir = join(pyinstallerRoot, "vision");
const visionBinary = join(visionBuildDir, "gunther-vision-ocr");
const modelDir = join(backendRoot, "models", "multilingual-e5-small");
const vadDir = join(backendRoot, "models", "silero-vad");
const parserDir = join(root, "tools", "document-parser", ".build", "bundle");
// Releases must include the layout runtime. A reduced build is an explicit choice.
const withParser = !process.argv.includes("--without-document-parser")
  && (!process.argv.includes("--if-missing") || existsSync(join(parserDir, "manifest.json")));
const variantFile = join(pyinstallerRoot, "build-variant.json");
const chiselSha256 = chisel?.manifest.sha256 ?? null;
const uvSha256 = uvPrepared?.manifest.sha256 ?? null;
const variant = JSON.stringify({ withParser, withSlideBrowser, chiselSha256, uvSha256, runnerSha256 });
const helperEntitlements = join(root, "apps", "desktop", "src-tauri", "HelperEntitlements.plist");
// Same variable Tauri reads to sign the outer app; notarization needs both signed alike.
const signingIdentity = isMac ? process.env.APPLE_SIGNING_IDENTITY?.trim() : undefined;
const signMacBinary = (path) => runBuildStep("codesign", ["--force", "--sign", signingIdentity || "-",
  ...(signingIdentity ? ["--options", "runtime", "--timestamp", "--entitlements", helperEntitlements] : []),
  path]);
const uvEnv = { ...process.env, UV_CACHE_DIR: join(root, ".uv-cache") };

const newestModifiedTime = (path) => {
  const stat = statSync(path);
  if (!stat.isDirectory()) return stat.mtimeMs;
  return readdirSync(path).reduce((latest, name) => {
    const child = join(path, name);
    if ([".venv", ".pyinstaller", ".build", "__pycache__"].includes(name)) return latest;
    return Math.max(latest, newestModifiedTime(child));
  }, stat.mtimeMs);
};

const inputs = [
  join(backendRoot, "gunther"),
  join(backendRoot, "pyproject.toml"),
  join(backendRoot, "uv.lock"),
  renderDir,
  ...(withSlideBrowser ? [slideBrowserDir] : []),
  modelDir,
  ...(withParser ? [parserDir, join(root, "tools", "document-parser")] : []),
  fileURLToPath(import.meta.url),
  join(root, "scripts/build-step.mjs"),
  join(root, "scripts/parser-inputs.mjs"),
  join(root, "scripts/prepare-chisel.mjs"),
  join(root, "scripts/prepare-uv.mjs"),
  ...(withActionsRuntime ? [join(runnerCrateDir, "Cargo.toml"), join(runnerCrateDir, "src")] : []),
];
if (withParser && !existsSync(join(parserDir, "manifest.json"))) {
  process.stderr.write("Release builds require the pinned layout parser. Run uv run --frozen --project tools/document-parser scripts/build-document-parser.py first, or explicitly use --without-document-parser for a reduced build.\n");
  process.exit(1);
}
if (withParser && !process.argv.includes("--if-missing")) {
  const manifest = JSON.parse(readFileSync(join(parserDir, "manifest.json"), "utf8"));
  if (!parserManifestIsCurrent(root, manifest)) {
    process.stderr.write("The parser runtime is stale. Rebuild it with scripts/build-document-parser.py before packaging.\n");
    process.exit(1);
  }
}
const latestInput = Math.max(...inputs.filter(existsSync).map(newestModifiedTime));
// `tauri dev` runs the backend with uvicorn on 8787 and never starts the helper; it only has
// to exist for the bundle config. Rebuilding it after every backend edit cost a minute of
// PyInstaller output (and its harmless "Hidden import ... not found" warnings) per start.
if (process.argv.includes("--if-missing") && existsSync(completedOutput)) {
  process.stdout.write(`Gunther backend helper exists; development uses the live backend instead: ${completedOutput}\n`);
  process.exit(0);
}
// A signed release always rebuilds, so an ad-hoc helper from a dev build never ships.
if (
  !signingIdentity
  && existsSync(variantFile)
  && readFileSync(variantFile, "utf8") === variant
  && existsSync(completedOutput)
  && statSync(completedOutput).mtimeMs >= latestInput
) {
  process.stdout.write(`Gunther backend helper is current: ${completedOutput}\n`);
  process.exit(0);
}

// Semantic search and pause detection ship inside the helper; fetch each pinned model once.
const models = [
  { present: existsSync(join(modelDir, "model.onnx")) && existsSync(join(modelDir, "tokenizer.json")),
    script: "fetch_embedding_model.py" },
  { present: existsSync(join(vadDir, "silero_vad.onnx")), script: "fetch_vad_model.py" },
];
for (const model of models) {
  if (model.present) continue;
  runBuildStep("uv", [
    "run",
    "--project", backendRoot,
    "python", join(root, "scripts", model.script),
  ], { cwd: root, env: uvEnv });
}

mkdirSync(pyinstallerRoot, { recursive: true });
if (isMac) {
  mkdirSync(visionBuildDir, { recursive: true });
  runBuildStep("xcrun", [
    "clang",
    "-fobjc-arc",
    "-fblocks",
    "-mmacosx-version-min=11.0",
    "-framework", "AppKit",
    "-framework", "Foundation",
    "-framework", "ImageIO",
    "-framework", "PDFKit",
    "-framework", "Vision",
    visionSource,
    "-o", visionBinary,
  ], { cwd: root });
  chmodSync(visionBinary, 0o755);
}
runBuildStep("uv", [
  "run",
  "--project", backendRoot,
  "pyinstaller",
  "--noconfirm",
  "--clean",
  "--onedir",
  ...(isMac ? ["--windowed", "--osx-bundle-identifier", "com.gunther.knowledge.backend"] : []),
  // PyInstaller signs every collected binary with hardened runtime + timestamp.
  ...(signingIdentity
    ? ["--codesign-identity", signingIdentity, "--osx-entitlements-file", helperEntitlements]
    : []),
  "--name", frozenName,
  "--paths", backendRoot,
  "--distpath", join(pyinstallerRoot, "dist"),
  "--workpath", join(pyinstallerRoot, "build"),
  "--specpath", pyinstallerRoot,
  "--collect-submodules", "uvicorn",
  "--collect-submodules", "socksio",
  // The studio is imported inside functions (service.py); name it so it is never skipped.
  "--collect-submodules", "gunther.studio",
  "--collect-all", "cryptography",
  "--collect-all", "onnxruntime",
  "--collect-all", "tokenizers",
  "--collect-all", "sqlite_vec",
  "--collect-all", "PIL",
  "--collect-all", "av",
  ...(existsSync(join(renderDir, "manifest.json")) ? ["--add-data", `${renderDir}:slide-renderer`] : []),
  ...(withParser ? ["--add-data", `${parserDir}:document-parser`] : []),
  "--add-data", `${modelDir}:models/multilingual-e5-small`,
  "--add-data", `${vadDir}:models/silero-vad`,
  // Skills are files the backend reads at run time (gunther/skillbook.py).
  "--add-data", `${join(backendRoot, "gunther", "skills")}:gunther/skills`,
  // The slide styles the designer reads (gunther/studio/design.py).
  "--add-data", `${join(backendRoot, "gunther", "studio", "styles")}:gunther/studio/styles`,
  "--add-data", `${join(backendRoot, "gunther", "data")}:gunther/data`,
  "--add-data", `${join(backendRoot, "pyproject.toml")}:.`,
  ...(isMac ? ["--add-binary", `${visionBinary}:.`] : []),
  join(backendRoot, "gunther", "desktop_server.py"),
], {
  cwd: root,
  env: {
    ...uvEnv,
    PYINSTALLER_CONFIG_DIR: join(pyinstallerRoot, "cache"),
  },
});
// PyInstaller always runs with --clean; drop intermediate build files before Tauri packages.
rmSync(join(pyinstallerRoot, "build"), { recursive: true, force: true });

// Carry the same local-network usage description onto the nested macOS helper bundle.
if (isMac) {
  runBuildStep("plutil", [
    "-replace", "NSLocalNetworkUsageDescription",
    "-string", "Gunther uses your local network only when you choose to pair a nearby phone with this desktop workspace.",
    join(completedOutput, "Contents/Info.plist"),
  ], { cwd: root });
}

if (chisel) {
  const binaryDir = join(completedOutput, isMac ? "Contents/MacOS" : "_internal");
  // macOS codesign rejects non-code data files placed inside Contents/MacOS.
  const manifestDir = join(completedOutput, isMac ? "Contents/Resources" : "_internal");
  const { version, executable } = chisel.manifest;
  const destination = join(binaryDir, executable);
  mkdirSync(binaryDir, { recursive: true });
  mkdirSync(manifestDir, { recursive: true });
  writeFileSync(destination, chisel.binary);
  chmodSync(destination, 0o755);
  if (isMac) signMacBinary(destination);
  const sha256 = createHash("sha256").update(readFileSync(destination)).digest("hex");
  writeFileSync(join(manifestDir, "chisel-manifest.json"), JSON.stringify({ version, executable, sha256 }, null, 2));
}

if (uvPrepared) {
  const binaryDir = join(completedOutput, isMac ? "Contents/MacOS" : "_internal");
  const manifestDir = join(completedOutput, isMac ? "Contents/Resources" : "_internal");
  const { version, executable } = uvPrepared.manifest;
  const destination = join(binaryDir, executable);
  mkdirSync(binaryDir, { recursive: true });
  mkdirSync(manifestDir, { recursive: true });
  writeFileSync(destination, uvPrepared.binary);
  chmodSync(destination, 0o755);
  if (isMac) signMacBinary(destination);
  const sha256 = createHash("sha256").update(readFileSync(destination)).digest("hex");
  writeFileSync(join(manifestDir, "uv-manifest.json"), JSON.stringify({ version, executable, sha256 }, null, 2));
}

if (withActionsRuntime && existsSync(runnerBinaryPath)) {
  const binaryDir = join(completedOutput, isMac ? "Contents/MacOS" : "_internal");
  const manifestDir = join(completedOutput, isMac ? "Contents/Resources" : "_internal");
  const destination = join(binaryDir, runnerExeName);
  mkdirSync(binaryDir, { recursive: true });
  mkdirSync(manifestDir, { recursive: true });
  writeFileSync(destination, readFileSync(runnerBinaryPath));
  chmodSync(destination, 0o755);
  if (isMac) signMacBinary(destination);
  const sha256 = createHash("sha256").update(readFileSync(destination)).digest("hex");
  writeFileSync(join(manifestDir, "gunther-runner-manifest.json"), JSON.stringify({ version: 1, executable: runnerExeName, sha256 }, null, 2));
}

// Chromium is an independent runtime: PyInstaller must not rewrite its dylib install
// names/rpaths. Ship it as a separate resource and sign it in place after collection.
if (withSlideBrowser) {
  const resourceRoot = isMac ? join(completedOutput, "Contents/Resources") : join(completedOutput, "_internal");
  const browserDestination = join(resourceRoot, "slide-browser");
  rmSync(browserDestination, { recursive: true, force: true });
  mkdirSync(browserDestination, { recursive: true });
  const manifest = JSON.parse(readFileSync(join(slideBrowserDir, "manifest.json"), "utf8"));
  const revisionFolder = manifest.executable.split(/[\\/]/)[0];
  cpSync(join(slideBrowserDir, revisionFolder), join(browserDestination, revisionFolder), { recursive: true });
  if (isMac) {
    const signTree = (folder) => {
      for (const entry of readdirSync(folder, { withFileTypes: true })) {
        const path = join(folder, entry.name);
        if (entry.isDirectory()) { signTree(path); continue; }
        const magic = readFileSync(path).subarray(0,4).toString("hex");
        if (!["cffaedfe", "cefaedfe", "cafebabe", "bebafeca"].includes(magic)) continue;
        signMacBinary(path);
      }
    };
    signTree(browserDestination);
  }
  manifest.sha256 = createHash("sha256").update(readFileSync(join(browserDestination, manifest.executable))).digest("hex");
  writeFileSync(join(browserDestination, "manifest.json"), JSON.stringify(manifest, null, 2));
}
if (isMac) signMacBinary(completedOutput);
writeFileSync(variantFile, variant);
process.stdout.write(`Built Gunther backend helper: ${completedOutput}\n`);
