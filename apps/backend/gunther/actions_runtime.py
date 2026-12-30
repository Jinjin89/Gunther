"""Gunther Actions. Resolve named wheels separately from offline, confined execution."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from packaging.requirements import Requirement
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

logger = logging.getLogger(__name__)

# Map the distribution names used in package plans to Python's import names.
_STARTER_MODULES = {
    "numpy": "numpy",
    "pandas": "pandas",
    "matplotlib": "matplotlib",
    "pillow": "PIL",
    "openpyxl": "openpyxl",
    "pypdf": "pypdf",
    "python-docx": "docx",
}
STARTER_PACKAGES: tuple[str, ...] = tuple(_STARTER_MODULES)

# Check the guest's own import path and packages under the same policy as a real run.
_STARTER_PROBE = f"""\
import sys, sysconfig
from importlib import import_module
from pathlib import Path

assert sys.prefix != sys.base_prefix
assert Path(sysconfig.get_path("purelib")) in map(Path, sys.path)
assert sys.flags.utf8_mode and sys.stdout.encoding.lower() == "utf-8"
for module in {tuple(_STARTER_MODULES.values())!r}:
    import_module(module)
print("✓")
"""


@dataclass(frozen=True)
class RunnerSpec:
    executable: str
    args: tuple[str, ...]
    work_dir: str
    input_dirs: tuple[str, ...] = ()
    runtime_dirs: tuple[str, ...] = ()
    forbidden_paths: tuple[str, ...] = ()
    canary_read_path: str | None = None
    canary_write_dir: str | None = None
    timeout_seconds: int = 30
    memory_limit_mb: int = 1024
    allow_network: bool = False
    extra_env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RunnerOutcome:
    ok: bool
    exit_code: int
    timed_out: bool
    killed: bool
    wall_ms: int
    stdout: str
    stderr: str
    canary_ok: bool
    containment_mode: str  # "landlock+seccomp" | "seatbelt" | "lpac+job" | "unavailable"
    containment_detail: str = ""
    error: str | None = None
    stdout_sha256: str = ""
    failure_stage: str | None = None
    failure_errno: int | None = None

    def failure_detail(self, stage: str) -> str:
        """Keep native diagnostics intact and label failures from older runners."""
        stage = self.failure_stage or stage
        reason = self.containment_detail.strip() or (self.error or "").replace("_", " ")
        reason = reason or "Isolation was not verified."
        return reason if reason.startswith(f"{stage}:") else f"{stage}: {reason}"


@dataclass(frozen=True)
class RuntimeStatus:
    available: bool
    runner_path: str | None
    runner_available: bool
    uv_path: str | None
    python_path: str | None
    runtime_dir: str
    starter_ready: bool
    starter_packages: tuple[str, ...]
    containment_mode: str
    containment_ok: bool
    detail: str = ""
    disk_bytes: int = 0


@dataclass(frozen=True)
class _StarterCheck:
    ok: bool
    detail: str = ""
    containment_ok: bool = True
    cacheable: bool = True


@dataclass
class _PendingCheck:
    ready: threading.Event = field(default_factory=threading.Event)
    result: _StarterCheck | None = None


@dataclass(frozen=True)
class ResolvedPackagePlan:
    packages: tuple[str, ...]
    lock_text: str
    lock_hash: str
    wheel_hashes: dict[str, str]
    resolved_versions: dict[str, str]
    estimated_bytes: int = 0


# Pin the entire graph so a future transitive release cannot change the starter.
_STARTER = (
    "contourpy==1.4.0",
    "cycler==0.12.1",
    "et-xmlfile==2.0.0",
    "fonttools==4.69.1",
    "kiwisolver==1.5.1",
    "lxml==6.2.1",
    "matplotlib==3.10.7",
    "numpy==2.3.4",
    "openpyxl==3.1.5",
    "packaging==26.4",
    "pandas==3.1.2",
    "pillow==12.0.0",
    "pyparsing==3.3.4",
    "pypdf==6.11.0",
    "python-dateutil==4.0.0",
    "python-docx==1.2.0",
    "typing-extensions==4.16.0",
    "tzdata==2026.6",
)
# SHA-256 of the canonical {wheel filename: SHA-256} selected from the PyPI
# lock for CPython 3.12. A replacement archive cannot supply its own trust root.
_STARTER_DIGESTS = {
    "d75f920668740a34c2287bc838320a0fa882a43f5b782eb385bb4d6ae77c8ae1",  # Linux x64
    "f00e9c8c3c58771ef171b8444f39fdedbe9e9621ee35cafc78c78612e291f896",  # Linux arm64
    "ea45096d8ce1d658b415f98a9829605f6736685b1721378c5430f6083653c052",  # macOS x64
    "6d90de8293bd3cc8df4e3dd46acbd559d8e2191ee9e622c85cc12bdb669a918d",  # macOS 14+ x64
    "9033833c2e1dd33061cb701ebfcfcc95cea0a47cce0cd0ad91d0c36db8a8ccd1",  # macOS arm64
    "ccc86db056622cc1b07760e4f346d8392ea2f527adfd2a38fd3acb5052cf9f27",  # macOS 14+ arm64
    "b9c990e522573eb36852744442d48a5ac544b207e2f8b3a42218ff9d5675c2a9",  # Windows x64
    "55c63d9dcfd99d346b5de3561d5565a4295332c79a297bd773c946fd2f09457d",  # Windows arm64
}
_CACHE_LOCK = threading.RLock()
_CheckKey = tuple[str, str, str]
_STARTER_CHECK_LOCK = threading.Lock()
_STARTER_CHECK_CACHE: dict[_CheckKey, _StarterCheck] = {}
_PENDING_CHECKS: dict[_CheckKey, _PendingCheck] = {}
_LEASE_LOCK = threading.Lock()
_leased_venvs: dict[Path, int] = {}
_WINDOWS = sys.platform == "win32"
_BIN = "Scripts/python.exe" if _WINDOWS else "bin/python"
_HASH = re.compile(r"[a-f0-9]{64}")


def _default_root() -> Path:
    if value := os.environ.get("GUNTHER_RUNTIME_DIR"):
        return Path(value)
    if _WINDOWS:
        return Path(os.environ["LOCALAPPDATA"]) / "Gunther" / "runtime"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Gunther/runtime"
    return Path.home() / ".local/share/gunther/runtime"


def _binary(name: str, override: Path | None, variable: str) -> Path | None:
    filename = name + (".exe" if _WINDOWS else "")
    if getattr(sys, "frozen", False):
        # PyInstaller installs binaries under _internal, or Contents/MacOS on macOS.
        parent = Path(sys.executable).parent
        roots = (Path(getattr(sys, "_MEIPASS", None) or parent / "_internal"), parent)
        return next((root / filename for root in roots if (root / filename).is_file()), None)
    if configured := override or os.environ.get(variable):
        candidates = [Path(configured).expanduser()]
    else:
        candidates = []
        for base in (getattr(sys, "_MEIPASS", None), Path(sys.executable).parent):
            if base:
                candidates.extend(Path(base) / folder / filename for folder in ("", "bin", name))
        tools = Path(__file__).resolve().parents[3] / "tools"
        if name == "uv":
            candidates.append(tools / "uv/.cache" / filename)
            if installed := shutil.which("uv"):
                candidates.append(Path(installed))
        else:
            candidates.append(tools / "gunther-runner/target/release" / filename)
    return next((p.resolve() for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)


def _environment(home: Path) -> dict[str, str]:
    env = {"HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    if _WINDOWS:
        system = os.environ["SYSTEMROOT"]
        env.update(SystemRoot=system, PATH=str(Path(system) / "System32"))
    else:
        env["PATH"] = "/usr/bin:/bin"
    return env


def _sha(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _walk(root: Path) -> Iterator[tuple[Path, list[str]]]:
    """Do not descend through reparse points while inspecting or maintaining the runtime."""
    if _is_link(root):
        return
    for directory, dirs, files in root.walk():
        dirs[:] = sorted(name for name in dirs if not _is_link(directory / name))
        yield directory, files


def _entries(root: Path) -> Iterator[Path]:
    for directory, files in _walk(root):
        yield directory
        for name in sorted(files):
            yield directory / name


def _starter_identity(env: Path, python: Path, base_python: Path) -> str:
    # The starter directory name binds the wheel lock. Fingerprint the launcher, interpreter
    # and installed file metadata without reading every package's contents on each poll.
    identity = hashlib.sha256()
    for path in dict.fromkeys((env / "pyvenv.cfg", python.resolve(), base_python)):
        identity.update(_sha(path).encode())
    for entry in _entries(env):
        relative = entry.relative_to(env)
        if "site-packages" in relative.parts:
            info = entry.lstat()
            identity.update(os.fsencode(relative))
            identity.update(f"\0{info.st_size}\0{info.st_mtime_ns}\0".encode())
    return identity.hexdigest()


def _venv_config(env: Path) -> dict[str, str]:
    config = env / "pyvenv.cfg"
    if _is_link(config) or not config.is_file():
        raise RuntimeError("Python environment unavailable")
    fields = {}
    for line in config.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            key = key.strip().lower()
            if key in fields:
                raise RuntimeError("Duplicate Python environment setting")
            fields[key] = value.strip()
    return fields


def redact_host_paths(text: str, *roots: Path | None, venv: Path | None = None) -> str:
    """Remove known host prefixes before bounding a diagnostic, retaining relative filenames."""
    if not text:
        return text
    base = Path(getattr(sys, "_base_executable", None) or sys.executable)
    paths = [*roots, Path.home(), Path(sys.base_prefix), Path(sys.prefix), base.parent, venv]
    with suppress(OSError, RuntimeError):
        paths.append(base.resolve().parent)
    if venv is not None:
        with suppress(OSError, RuntimeError, ValueError):
            if home := _venv_config(venv).get("home"):
                paths.append(venv / home)
    prefixes = set()
    for path in paths:
        if path is not None and path != path.parent:
            prefixes.add(str(path))
            with suppress(OSError, RuntimeError, ValueError):
                resolved = path.resolve()
                if resolved != resolved.parent:
                    prefixes.add(str(resolved))
    if not prefixes:
        return text
    patterns = []
    for prefix in sorted(prefixes, key=len, reverse=True):
        if _WINDOWS:
            patterns.append(re.escape(prefix.replace("\\", "/")).replace("/", r"[\\/]+"))
        else:
            patterns.append(re.escape(prefix))
    return re.sub("|".join(patterns), "<host>", text, flags=re.IGNORECASE if _WINDOWS else 0)


def _verify_packaged_binary(path: Path) -> str | None:
    if not getattr(sys, "frozen", False):
        return None
    root = path.parent
    if root.name == "MacOS" and root.parent.name == "Contents":
        root = root.parent / "Resources"
    manifest = root / f"{path.stem}-manifest.json"
    error = f"Packaged {path.name} SHA-256 verification failed"
    try:
        if _is_link(path) or _is_link(manifest):
            raise RuntimeError(error)
        record = json.loads(manifest.read_text(encoding="utf-8"))
        digest = _sha(path)
        if (
            not isinstance(record, dict)
            or record.get("executable") != path.name
            or record.get("sha256") != digest
        ):
            raise RuntimeError(error)
        return digest
    except (ValueError, OSError) as exc:
        raise RuntimeError(error) from exc


def _app_version() -> str:
    try:
        return version("gunther-backend")
    except PackageNotFoundError:
        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        if project.is_file():
            with project.open("rb") as source:
                return tomllib.load(source)["project"]["version"]
        return "unknown"


class _UvCommandError(RuntimeError):
    """uv ran and returned a nonzero status."""


def _check_stop(stop_event: threading.Event | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise RuntimeError("Package operation cancelled")


@contextmanager
def _cache_access(stop_event: threading.Event | None) -> Iterator[None]:
    # Another install can hold this lock for a long download.
    while not _CACHE_LOCK.acquire(timeout=0.05):
        _check_stop(stop_event)
    try:
        _check_stop(stop_event)
        yield
    finally:
        _CACHE_LOCK.release()


def _seal(root: Path) -> None:
    if os.name == "posix":
        for path in _entries(root):
            if not _is_link(path):
                path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)


def _discard(root: Path) -> None:
    if _is_link(root):
        raise ValueError("Refusing to clear a linked runtime directory")
    if root.is_dir():
        for directory, _ in _walk(root):
            directory.chmod(0o700)
        shutil.rmtree(root)


def _packages(values: Sequence[str]) -> tuple[str, ...]:
    if not values or isinstance(values, str):
        raise ValueError("Specify named Python packages")
    result = []
    for value in values:
        if not isinstance(value, str) or any(c in value for c in "\r\n\0/\\@;"):
            raise ValueError("Expected a package name and optional version constraints")
        requirement = Requirement(value)
        if (
            requirement.url
            or requirement.marker
            or requirement.name.lower().endswith((".whl", ".tar.gz", ".tar.bz2", ".zip"))
        ):
            raise ValueError("Only named wheel requirements are supported")
        result.append(str(requirement))
    return tuple(result)


def _wheel_name(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or any(c.isspace() for c in url)
    ):
        raise ValueError("Wheel downloads require HTTPS without credentials")
    name = unquote(parsed.path.rpartition("/")[2])
    if "/" in name or "\\" in name or ":" in name or not name.endswith(".whl"):
        raise ValueError("Expected a wheel filename")
    return name


def _wheel_tags():
    # Select for the guest even when the packaged helper runs another Python version.
    yield from cpython_tags((3, 12), abis=["cp312"])
    yield from compatible_tags((3, 12), interpreter="cp312")


def _wheel_plan(
    packages: tuple[str, ...],
    hashes: dict[str, str],
    *,
    urls: Mapping[str, str] | None = None,
    estimated_bytes: int = 0,
) -> ResolvedPackagePlan:
    versions, lines = {}, []
    tags = set(_wheel_tags())
    for filename, digest in sorted(hashes.items()):
        name, version, _, supported = parse_wheel_filename(filename)
        if name in versions or not supported & tags or not _HASH.fullmatch(digest):
            raise ValueError("Duplicate, incompatible or incorrectly hashed wheel")
        versions[name] = str(version)
        if urls:
            lines.append(f"# wheel {urls[filename]}")
        lines.append(f"{name}=={version} --hash=sha256:{digest}")
    if not versions:
        raise ValueError("No wheels resolved")
    lock = "\n".join(lines) + "\n"
    return ResolvedPackagePlan(
        packages, lock, hashlib.sha256(lock.encode()).hexdigest(), hashes, versions, estimated_bytes
    )


def _resolve_lock(packages: tuple[str, ...], data: str) -> ResolvedPackagePlan:
    # PEP 751 gives us structured wheel hashes, sizes and URLs. Pin one compatible
    # distribution per package in uv's hash-checked requirements format.
    ranks = {tag: rank for rank, tag in enumerate(_wheel_tags())}
    hashes, urls = {}, {}
    size = 0
    for item in tomllib.loads(data)["packages"]:
        name = canonicalize_name(item["name"])
        candidates = []
        for wheel in item.get("wheels", []):
            filename = _wheel_name(wheel["url"])
            project, version, _, tags = parse_wheel_filename(filename)
            if project != name or str(version) != item["version"]:
                raise ValueError("Wheel metadata differs from the resolved package")
            if matches := tags & ranks.keys():
                candidates.append((min(ranks[t] for t in matches), filename, wheel))
        if not candidates:
            raise ValueError(f"No unambiguous compatible wheel for {name}")
        _, filename, wheel = min(candidates, key=lambda c: c[:2])
        if filename in hashes:
            raise ValueError("Duplicate wheel")
        hashes[filename] = wheel["hashes"]["sha256"]
        urls[filename] = wheel["url"]
        size += wheel.get("size", 0)
    return _wheel_plan(packages, hashes, urls=urls, estimated_bytes=size)


def _validate_plan(plan: ResolvedPackagePlan) -> dict[str, str]:
    if hashlib.sha256(plan.lock_text.encode()).hexdigest() != plan.lock_hash:
        raise ValueError("Package lock digest mismatch")
    versions, urls, entries = {}, {}, {}
    for line in plan.lock_text.splitlines():
        if line.startswith("# wheel "):
            url = line.removeprefix("# wheel ")
            urls[_wheel_name(url)] = url
            continue
        req, sep, digest = line.partition(" --hash=sha256:")
        if not sep or not _HASH.fullmatch(digest):
            raise ValueError("Invalid hash-locked requirement")
        name, sep, version = req.partition("==")
        if not sep or not version or name in entries or _packages([req]) != (req,):
            raise ValueError("Invalid package lock")
        entries[name] = digest
        versions[name] = version
    if not entries or versions != plan.resolved_versions or len(entries) != len(plan.wheel_hashes):
        raise ValueError("Resolved graph differs from lock")
    for filename, digest in plan.wheel_hashes.items():
        if Path(filename).name != filename or any(c in filename for c in "/\\:"):
            raise ValueError("Invalid wheel path")
        name, version, _, _ = parse_wheel_filename(filename)
        if entries.pop(name, None) != digest or str(version) != versions[name]:
            raise ValueError("Wheel differs from approved lock")
    return urls


def _import_pack(archive: Path, stage: Path) -> ResolvedPackagePlan:
    """Import manifest.json and wheels/*.whl, plus an optional uv Python mirror."""
    # Bound expansion on disk independently of compressed size. No archive metadata,
    # links, device nodes or paths outside the dedicated stage are installed.
    remaining = 2 * 1024**3
    actual = {}

    def unpack(name: str, source, size: int) -> None:
        nonlocal remaining
        member = PurePosixPath(name)
        if (
            member.is_absolute()
            or ".." in member.parts
            or str(member) != name
            or any(c in name for c in "\\:\0")
            or not member.parts
            or name not in {"manifest.json"}
            and member.parts[0] not in {"wheels", "python"}
        ):
            raise ValueError("Unsafe starter pack path")
        if (
            name in actual
            or size < 0
            or size > remaining
            or (name == "manifest.json" and size > 1024**2)
        ):
            raise ValueError("Duplicated or oversized starter pack file")
        remaining -= size
        dest = stage / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with source, dest.open("xb") as output:
            shutil.copyfileobj(source, output)
        actual[name] = _sha(dest)

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zipped:
            for entry in zipped.infolist():
                if entry.is_dir():
                    continue
                if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
                    raise ValueError("Only regular files may occur in the starter pack")
                unpack(entry.filename, zipped.open(entry), entry.file_size)
    else:
        with tarfile.open(archive, "r:gz") as tar:
            for item in tar:
                if item.isdir():
                    continue
                if not item.isfile():
                    raise ValueError("Only regular files may occur in the starter pack")
                unpack(item.name, tar.extractfile(item), item.size)
    if not actual.pop("manifest.json", None):
        raise ValueError("Missing starter manifest")
    manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
    if manifest != {"version": 1, "files": actual}:
        raise ValueError("Starter manifest SHA-256 verification failed")
    hashes = {}
    for path, digest in sorted(actual.items()):
        if path.startswith("python/"):
            continue
        filename = Path(path).name
        if path != f"wheels/{filename}":
            raise ValueError("Invalid starter wheel path")
        hashes[filename] = digest
    return _wheel_plan(STARTER_PACKAGES, hashes)


class RuntimeManager:
    def __init__(
        self,
        *,
        runtime_dir: Path | None = None,
        runner_path: Path | None = None,
        uv_path: Path | None = None,
        vault_paths: Sequence[Path] = (),
    ) -> None:
        self.runtime_dir = (runtime_dir or _default_root()).expanduser().resolve()
        self.vault_paths = tuple(p.expanduser().resolve() for p in vault_paths)
        if (
            ".gunther" in {part.casefold() for part in self.runtime_dir.parts}
            or any(
                self.runtime_dir.is_relative_to(v) or v.is_relative_to(self.runtime_dir)
                for v in self.vault_paths
            )
            or Path.home().resolve().is_relative_to(self.runtime_dir)
            or self.runtime_dir.parent == self.runtime_dir
        ):
            raise ValueError("The Actions runtime requires a dedicated directory outside the vault")
        self.runner_path = _binary("gunther-runner", runner_path, "GUNTHER_RUNNER_PATH")
        self.uv_path = _binary("uv", uv_path, "GUNTHER_UV_PATH")
        self._python_version = ""
        self._runner_sha256 = ""

    def _dir(self, name: str) -> Path:
        path = self.runtime_dir / name
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.resolve() != path:
            raise ValueError("Linked runtime directories are not supported")
        return path

    def _uv(self, cwd: Path, *args: str, stop_event: threading.Event | None = None) -> str:
        _check_stop(stop_event)
        if not self.uv_path:
            raise RuntimeError("uv unavailable")
        _verify_packaged_binary(self.uv_path)
        env = _environment(cwd)
        env.update(
            UV_CACHE_DIR=str(self._dir("cache")),
            UV_PYTHON_INSTALL_DIR=str(self._dir("python")),
            UV_NO_PROGRESS="1",
            UV_NO_CONFIG="1",
            TMPDIR=str(cwd),
            TMP=str(cwd),
            TEMP=str(cwd),
        )
        with subprocess.Popen(
            [self.uv_path, *args],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.DEVNULL,
            start_new_session=not _WINDOWS,
        ) as process:
            deadline = time.monotonic() + 600
            try:
                while True:
                    _check_stop(stop_event)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(process.args, 600)
                    try:
                        output, errors = process.communicate(
                            timeout=min(remaining, 0.05) if stop_event is not None else remaining,
                        )
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                with suppress(ProcessLookupError):
                    if _WINDOWS:
                        process.kill()
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise
        _check_stop(stop_event)
        if process.returncode:
            raise _UvCommandError(errors.strip() or "uv failed")
        return output.strip()

    def _base(
        self, stage: Path, *, offline: bool = False, mirror: Path | None = None,
        stop_event: threading.Event | None = None,
    ) -> Path:
        _check_stop(stop_event)
        if (
            not getattr(sys, "frozen", False)
            and sys.version_info[:2] == (3, 12)
            and sys.implementation.name == "cpython"
        ):
            return Path(sys._base_executable)
        find = ("python", "find", "--managed-python", "--no-python-downloads", "cpython@3.12")
        try:
            return Path(self._uv(stage, *find, stop_event=stop_event))
        except _UvCommandError:
            _check_stop(stop_event)
            if offline and (mirror is None or not mirror.is_dir()):
                raise RuntimeError("The offline pack needs a CPython 3.12 mirror") from None
        # uv authenticates the standalone interpreter against its built-in release hashes.
        source = ("--offline", "--mirror", mirror.as_uri()) if offline and mirror else ()
        self._uv(
            stage, "python", "install", "--no-bin", "--no-registry", *source, "cpython@3.12",
            stop_event=stop_event,
        )
        return Path(self._uv(stage, *find, stop_event=stop_event))

    def resolve_packages(
        self,
        packages: Sequence[str],
        *,
        index_url: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> ResolvedPackagePlan:
        requirements = _packages(packages)
        if index_url is not None:
            parsed = urlsplit(index_url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError("Use an HTTPS index URL without credentials")
        with (
            _cache_access(stop_event),
            tempfile.TemporaryDirectory(dir=self._dir("staging")) as directory,
        ):
            stage = Path(directory)
            python = self._base(stage, stop_event=stop_event)
            (stage / "requirements.in").write_text("\n".join(requirements), encoding="utf-8")
            lock = self._uv(
                stage,
                "pip",
                "compile",
                "--no-build",
                "--generate-hashes",
                "--no-annotate",
                "--no-header",
                "--format",
                "pylock.toml",
                "--python",
                str(python),
                "--no-python-downloads",
                *(("--default-index", index_url) if index_url else ()),
                "requirements.in",
                stop_event=stop_event,
            )
        _check_stop(stop_event)
        return _resolve_lock(requirements, lock)

    @staticmethod
    def _wheels(
        plan: ResolvedPackagePlan, target: Path, local: Path | None, urls: Mapping[str, str],
        stop_event: threading.Event | None,
    ) -> None:
        target.mkdir()
        with (
            httpx.Client(trust_env=False, timeout=60) if local is None else nullcontext()
        ) as client:
            for name, digest in plan.wheel_hashes.items():
                _check_stop(stop_event)
                dest = target / name
                if client is not None:
                    if name not in urls:
                        raise ValueError("Missing wheel URL")
                    with client.stream("GET", urls[name]) as response:
                        response.raise_for_status()
                        with dest.open("xb") as file:
                            for chunk in response.iter_bytes():
                                _check_stop(stop_event)
                                file.write(chunk)
                else:
                    assert local is not None
                    src = local / name
                    if _is_link(src) or not src.is_file():
                        raise ValueError(f"Missing wheel {name}")
                    shutil.copyfile(src, dest)
                if _sha(dest) != digest:
                    raise ValueError(f"Wheel SHA-256 mismatch for {name}")

    def _install(
        self,
        plan: ResolvedPackagePlan,
        *,
        local: Path | None,
        starter: bool = False,
        mirror: Path | None = None,
        stop_event: threading.Event | None = None,
    ) -> Path:
        urls = _validate_plan(plan)
        if starter:
            manifest = json.dumps(plan.wheel_hashes, sort_keys=True, separators=(",", ":"))
            if hashlib.sha256(manifest.encode()).hexdigest() not in _STARTER_DIGESTS:
                raise ValueError("Starter wheels do not match the build-pinned SHA-256 manifest")
            # Offline and online installs bind the exact same starter receipt.
            plan = _wheel_plan(STARTER_PACKAGES, plan.wheel_hashes)
        name = ("starter-" if starter else "") + plan.lock_hash
        target = self._dir("venvs") / name
        if target.exists():
            if (
                _is_link(target)
                or not (target / _BIN).is_file()
                or (target / "requirements.txt").read_bytes() != plan.lock_text.encode()
            ):
                raise ValueError("Invalid cached environment")
            self._interpreter(target)
            return target
        with tempfile.TemporaryDirectory(dir=self._dir("staging")) as directory:
            stage = Path(directory)
            wheels = stage / "wheels"
            self._wheels(plan, wheels, local, urls, stop_event)
            base = self._base(
                stage, offline=local is not None, mirror=mirror, stop_event=stop_event,
            )
            # Rename within the same parent so publishing a sealed directory
            # never requires write permission on its ".." entry.
            env = Path(tempfile.mkdtemp(prefix=".install-", dir=target.parent))
            try:
                self._uv(
                    stage, "venv", "--offline", "--relocatable", "--python", str(base), str(env),
                    stop_event=stop_event,
                )
                lock = env / "requirements.txt"
                lock.write_bytes(plan.lock_text.encode())
                self._uv(
                    stage,
                    "pip",
                    "sync",
                    "--offline",
                    "--no-index",
                    "--find-links",
                    str(wheels),
                    "--no-build",
                    "--require-hashes",
                    "--link-mode",
                    "copy",
                    "--python",
                    str(env / _BIN),
                    str(lock),
                    stop_event=stop_event,
                )
                _seal(env)
                _check_stop(stop_event)
                env.rename(target)
            finally:
                _discard(env)
        return target

    def ensure_lock_venv(
        self,
        plan: ResolvedPackagePlan,
        *,
        wheelhouse_dir: Path | None = None,
        stop_event: threading.Event | None = None,
    ) -> Path:
        with _cache_access(stop_event):
            return self._install(plan, local=wheelhouse_dir, stop_event=stop_event)

    def _starter(self) -> Path | None:
        pointer = self.runtime_dir / "starter"
        if not pointer.is_file():
            return None
        digest = pointer.read_text(encoding="ascii").strip()
        if not _HASH.fullmatch(digest):
            return None
        env = self.runtime_dir / "venvs" / f"starter-{digest}"
        lock = env / "requirements.txt"
        if (
            env.resolve() == env
            and lock.is_file()
            and _sha(lock) == digest
            and (env / _BIN).is_file()
        ):
            return env
        return None

    def setup_starter_pack(self, *, offline_archive: Path | None = None) -> RuntimeStatus:
        with _CACHE_LOCK, tempfile.TemporaryDirectory(dir=self._dir("staging")) as directory:
            stage = Path(directory)
            if offline_archive is not None:
                plan = _import_pack(offline_archive, stage)
                target = self._install(
                    plan, local=stage / "wheels", starter=True, mirror=stage / "python"
                )
            else:
                plan = self.resolve_packages(_STARTER)
                target = self._install(plan, local=None, starter=True)
            pointer = stage / "starter"
            pointer.write_text(target.name.removeprefix("starter-"), encoding="ascii")
            pointer.replace(self.runtime_dir / "starter")
            self._invalidate_starter_checks()
        return self.status()

    @contextmanager
    def _lease_venv(self, lock_venv: Path | None) -> Iterator[Path]:
        # Managers serving different requests can share one runtime directory.
        with _LEASE_LOCK:
            env = lock_venv or self._starter()
            if env is None:
                raise RuntimeError("Set up the Python starter pack to run tools.")
            resolved = env.resolve()
            if env.is_relative_to(self.runtime_dir) and resolved != env:
                raise ValueError("Linked runtime directories are not supported")
            _leased_venvs[resolved] = _leased_venvs.get(resolved, 0) + 1
        try:
            yield resolved
        finally:
            with _LEASE_LOCK:
                _leased_venvs[resolved] -= 1
                if not _leased_venvs[resolved]:
                    del _leased_venvs[resolved]

    def clear_cache(self) -> RuntimeStatus:
        with _CACHE_LOCK, _LEASE_LOCK:
            cache = self.runtime_dir / "cache"
            venvs = self.runtime_dir / "venvs"
            python = self.runtime_dir / "python"
            if any(_is_link(path) for path in (self.runtime_dir, cache, venvs, python)):
                raise ValueError("Refusing to clear a linked runtime directory")
            (self.runtime_dir / "starter").unlink(missing_ok=True)
            self._invalidate_starter_checks()
            active = {env for env in _leased_venvs if env.is_relative_to(self.runtime_dir)}
            if not any(env.is_relative_to(cache) for env in active):
                _discard(cache)
            if active:
                # All these environments can share the same managed base interpreter.
                for env in venvs.glob("*"):
                    if not any(leased.is_relative_to(env) for leased in active):
                        _discard(env)
            else:
                _discard(venvs)
                _discard(python)
        return self.status()

    def _invalidate_starter_checks(self) -> None:
        # A probe already running against the old installation must not republish its result.
        with _STARTER_CHECK_LOCK:
            for checks in (_STARTER_CHECK_CACHE, _PENDING_CHECKS):
                for key in tuple(checks):
                    if Path(key[1]).parent == self.runtime_dir / "venvs":
                        del checks[key]

    def _probe_starter(self, env: Path) -> _StarterCheck:
        with tempfile.TemporaryDirectory(dir=self._dir("staging")) as directory:
            work = Path(directory)
            script = work / "verify.py"
            script.write_text(_STARTER_PROBE, encoding="utf-8")
            result = self.run_python(
                script_path=script, work_dir=work, input_dirs=[], lock_venv=env, timeout_seconds=90,
            )
        if result.ok and result.canary_ok and result.stdout.strip() == "✓":
            return _StarterCheck(True)
        if not result.error or result.error == "command_failed":
            detail = "starter: Confined Python could not verify its environment or imports."
        else:
            detail = redact_host_paths(
                result.failure_detail("starter"), work, self.runtime_dir, venv=env,
            )
        return _StarterCheck(
            False, detail,
            containment_ok=result.error not in {"containment_unavailable", "containment_breach"},
            cacheable=result.failure_errno is None
            and result.error not in {"timeout", "cancelled", "memory_limit"},
        )

    def _shared_probe(self, env: Path, key: _CheckKey, force: bool) -> _StarterCheck:
        with _STARTER_CHECK_LOCK:
            if not force and key in _STARTER_CHECK_CACHE:
                return _STARTER_CHECK_CACHE[key]
            pending = _PENDING_CHECKS.get(key)
            if pending is None:
                # Retain only the current identity for this environment.
                for old in tuple(_STARTER_CHECK_CACHE):
                    if old[1] == key[1]:
                        del _STARTER_CHECK_CACHE[old]
                owner = _PENDING_CHECKS[key] = _PendingCheck()
        if pending is not None:
            # Coalesce fast concurrent reads, but only wait one polling interval for a cold start.
            if pending.ready.wait(0.05) and pending.result is not None:
                return pending.result
            return _StarterCheck(False, "starter: Verification in progress.", cacheable=False)
        try:
            owner.result = self._probe_starter(env)
        finally:
            with _STARTER_CHECK_LOCK:
                if _PENDING_CHECKS.get(key) is owner:
                    del _PENDING_CHECKS[key]
                    if owner.result is not None and owner.result.cacheable:
                        _STARTER_CHECK_CACHE[key] = owner.result
                else:
                    owner.result = _StarterCheck(False, "starter: The installation changed.")
                owner.ready.set()
        return owner.result

    def _starter_check(self, *, force: bool) -> _StarterCheck:
        try:
            with self._lease_venv(None) as env:
                self._runner()
                python, _, base_python, _ = self._interpreter(env)
                identity = _starter_identity(env, python, base_python)
                return self._shared_probe(env, (self._runner_sha256, str(env), identity), force)
        except (OSError, RuntimeError, ValueError):
            logger.exception("Could not verify the Python starter pack")
            return _StarterCheck(False, "starter: Could not verify the Python starter pack.")

    def verify_starter(self, *, force: bool = False) -> tuple[bool, str]:
        """Share one confined probe per runner and sealed starter across requests."""
        check = self._starter_check(force=force)
        return check.ok, check.detail

    def status(self, *, verify: bool = False) -> RuntimeStatus:
        runner = self.runner_path
        check = self.selftest()
        runner_available = bool(
            runner and runner.is_file() and os.access(runner, os.X_OK)
            and check.containment_mode != "unavailable"
        )
        contained = runner_available and check.ok and check.canary_ok
        starter_check = _StarterCheck(False, "Set up the Python starter pack to run tools.")
        try:
            starter = self._starter()
        except (OSError, RuntimeError, ValueError):
            logger.exception("Could not read the Python starter pack")
            starter = None
            starter_check = _StarterCheck(False, "starter: Could not read the Python starter pack.")
        if contained and starter is not None:
            starter_check = self._starter_check(force=verify)
        elif verify:
            self._invalidate_starter_checks()
        detail = starter_check.detail if contained else check.failure_detail("selftest")
        size = 0
        for directory, files in _walk(self.runtime_dir):
            for name in files:
                # Temporary files can disappear during a concurrent install or probe.
                with suppress(OSError):
                    info = (directory / name).lstat()
                    if stat.S_ISREG(info.st_mode):
                        size += info.st_size
        return RuntimeStatus(
            available=contained and starter_check.ok,
            runner_path=str(runner) if runner else None,
            runner_available=runner_available,
            uv_path=str(self.uv_path) if self.uv_path else None,
            python_path=str(starter / _BIN) if starter else None,
            runtime_dir=str(self.runtime_dir),
            starter_ready=starter is not None,
            starter_packages=STARTER_PACKAGES,
            containment_mode=check.containment_mode,
            containment_ok=contained and starter_check.containment_ok,
            detail=redact_host_paths(detail or check.containment_detail, self.runtime_dir, runner),
            disk_bytes=size,
        )

    def selftest(self) -> RunnerOutcome:
        try:
            runner = self._runner()
            with tempfile.TemporaryDirectory(dir=self._dir("staging")) as work:
                spec = RunnerSpec(executable=str(runner), args=(), work_dir=work)
                return self._invoke(spec, selftest=True)
        except (RuntimeError, OSError, ValueError) as exc:
            logger.exception("Containment runner self-test failed")
            return RunnerOutcome(
                False,
                -1,
                False,
                False,
                0,
                "",
                "",
                False,
                "unavailable",
                "selftest: Could not verify the containment runner.",
                "containment_unavailable", failure_stage="selftest",
                failure_errno=getattr(exc, "errno", None),
            )

    def _runner(self) -> Path:
        runner = self.runner_path
        if not runner or not runner.is_file() or not os.access(runner, os.X_OK):
            raise RuntimeError("Containment runner unavailable")
        self._runner_sha256 = _verify_packaged_binary(runner) or _sha(runner)
        return runner

    def tool_version_info(self) -> dict[str, str]:
        if not self._runner_sha256:
            self._runner()
        return {
            "app_version": _app_version(),
            "runner_sha256": self._runner_sha256,
            "python_version": self._python_version or sys.version.split()[0],
        }

    def _invoke(
        self,
        spec: RunnerSpec,
        *,
        selftest: bool = False,
        stop_event: threading.Event | None = None,
    ) -> RunnerOutcome:
        runner = self._runner()
        if stop_event and stop_event.is_set():
            return RunnerOutcome(
                False, -1, False, True, 0, "", "", False, "unavailable", error="cancelled"
            )
        work = Path(spec.work_dir).resolve()
        home = Path.home().resolve()
        if any(
            home.is_relative_to(Path(d).resolve())
            for d in (work, *spec.input_dirs, *spec.runtime_dirs)
        ):
            raise ValueError("Cannot grant access to the home directory")
        with tempfile.TemporaryDirectory(dir=self._dir("staging")) as directory:
            probe = Path(directory)
            secret = probe / "private"
            secret.write_bytes(os.urandom(32))
            spec = replace(
                spec,
                work_dir=str(work),
                forbidden_paths=(*spec.forbidden_paths, *map(str, self.vault_paths)),
                canary_read_path=spec.canary_read_path or str(secret),
                canary_write_dir=spec.canary_write_dir or str(probe),
            )
            data = json.dumps(asdict(spec), allow_nan=False).encode() + b"\n"
            with subprocess.Popen(
                [str(runner), *(["--selftest"] if selftest else [])],
                cwd=probe,
                env=_environment(probe),
                close_fds=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as process:
                # The newline frames the spec. Keep the pipe open through communicate()
                # so EOF is an explicit lifetime signal, also on helper shutdown.
                control, process.stdin = process.stdin, None
                assert control is not None
                try:
                    control.write(data)
                    control.flush()
                    deadline = time.monotonic() + spec.timeout_seconds + 5
                    while True:
                        if stop_event and stop_event.is_set() and not control.closed:
                            control.close()
                        try:
                            output, errors = process.communicate(timeout=0.02)
                            break
                        except subprocess.TimeoutExpired:
                            if time.monotonic() >= deadline:
                                control.close()
                                process.kill()
                                raise RuntimeError("Containment runner failed to stop") from None
                finally:
                    control.close()
            if process.returncode:
                raise RuntimeError(
                    f"Containment runner failed: {errors[:1024].decode(errors='replace')}"
                )
            try:
                outcome = RunnerOutcome(**json.loads(output))
            except (ValueError, TypeError) as exc:
                raise RuntimeError("Invalid containment runner response") from exc
            if outcome.ok and (not outcome.canary_ok or outcome.containment_mode == "unavailable"):
                raise RuntimeError("Containment runner did not verify isolation")
            return outcome

    def run_confined(
        self,
        spec: RunnerSpec,
        *,
        stop_event: threading.Event | None = None,
    ) -> RunnerOutcome:
        return self._invoke(spec, stop_event=stop_event)

    def _interpreter(self, env: Path) -> tuple[Path, Path, Path, str]:
        python = env / _BIN
        if not python.is_file():
            raise RuntimeError("Python environment unavailable")
        fields = _venv_config(env)
        python_version = fields.get("version_info", fields.get("version", ""))
        if not python_version.startswith("3.12."):
            raise RuntimeError("Tools require CPython 3.12")

        # A cached configuration is data, never authority to add a filesystem grant.
        home = (env / fields.get("home", "")).resolve()
        base = home if _WINDOWS else home.parent
        managed = self.runtime_dir / "python"
        if base.parent == managed and (_WINDOWS or home.name == "bin"):
            expected = home / ("python.exe" if _WINDOWS else "python3.12")
        elif not getattr(sys, "frozen", False) and sys.version_info[:2] == (3, 12):
            expected = Path(sys._base_executable).resolve()
        else:
            raise RuntimeError("Untrusted Python environment home")
        executable = python.resolve()
        if (
            not fields.get("home")
            or not expected.is_file()
            or expected.resolve().parent != home
            # Windows venvs can contain a local launcher instead of a symlink.
            or (executable != expected.resolve() and not (_WINDOWS and executable == python))
        ):
            raise RuntimeError("Untrusted Python environment home or interpreter")
        return python, base, expected.resolve(), python_version

    def run_python(
        self,
        *,
        script_path: Path,
        work_dir: Path,
        input_dirs: Sequence[Path],
        lock_venv: Path | None = None,
        timeout_seconds: int = 30,
        stop_event: threading.Event | None = None,
    ) -> RunnerOutcome:
        self._runner()
        with self._lease_venv(lock_venv) as env:
            python, base, _, self._python_version = self._interpreter(env)
            work = work_dir.resolve()
            inputs = tuple(p.resolve() for p in input_dirs)
            if any(work.is_relative_to(v) or v.is_relative_to(work) for v in self.vault_paths):
                raise ValueError("Work directory overlaps the private vault")
            work.mkdir(mode=0o700, parents=True, exist_ok=True)
            script = script_path.resolve(strict=True)
            if not any(script.is_relative_to(p) for p in (work, *inputs)):
                raise ValueError("Stage the script in work or an input directory before running")
            return self.run_confined(
                RunnerSpec(
                    executable=str(python),
                    args=("-I", "-X", "utf8", "-B", str(script)),
                    work_dir=str(work),
                    input_dirs=tuple(map(str, inputs)),
                    runtime_dirs=(str(env), str(base)),
                    timeout_seconds=timeout_seconds,
                    allow_network=False,
                    extra_env={"MPLBACKEND": "Agg"},
                ),
                stop_event=stop_event,
            )

    def run_stdio_process(
        self,
        *,
        command: Sequence[str],
        env_allowlist: Mapping[str, str],
        cwd: Path,
    ) -> subprocess.Popen[bytes]:
        if not command or isinstance(command, str) or not Path(command[0]).is_absolute():
            raise ValueError("A registered absolute executable path is required")
        env = _environment(cwd)
        for key, value in env_allowlist.items():
            upper = key.upper()
            if not re.fullmatch(r"[A-Z_][A-Z_0-9]*", upper):
                raise ValueError("Invalid server environment key")
            if upper in {"HOME", "PATH", "SYSTEMROOT", "LIBRARY_ROOT", "VIRTUAL_ENV"} or (
                upper.startswith(("GUNTHER", "_MEI", "_PYI", "LD_", "DYLD_", "PYTHON"))
                or any(
                    part in upper
                    for part in (
                        "API_KEY",
                        "APIKEY",
                        "AUTH",
                        "SECRET",
                        "TOKEN",
                        "PROXY",
                        "PASSWORD",
                    )
                )
            ):
                continue
            env[key] = value
        return subprocess.Popen(
            list(command),
            cwd=cwd,
            env=env,
            close_fds=True,
            shell=False,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=not _WINDOWS,
        )


def get_runtime_manager(settings: Any = None) -> RuntimeManager:
    root = getattr(settings, "library_root", None)
    return RuntimeManager(vault_paths=[Path(root) / ".gunther"] if root else ())
