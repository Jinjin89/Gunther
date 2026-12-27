"""Live checks against the same native release runner used by the backend."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gunther import actions_runtime as runtime
from gunther.actions_runtime import RunnerSpec, RuntimeManager, get_runtime_manager

_SECRETS = (
    "OPENAI_API_KEY",
    "GUNTHER_AUTH_TOKEN",
    "AUTHORIZATION",
    "LIBRARY_ROOT",
    "_MEIPASS2",
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "PYTHONPATH",
)


@pytest.fixture
def manager(tmp_path):
    vault = tmp_path / "library" / ".gunther"
    vault.mkdir(parents=True)
    (vault / "secret").write_text("private")
    return RuntimeManager(runtime_dir=tmp_path / "runtime", vault_paths=[vault])


def _spec(work, source):
    return RunnerSpec(
        executable=sys.executable,
        args=("-I", "-c", source),
        work_dir=str(work),
        runtime_dirs=(sys.prefix, sys.base_prefix),
    )


def test_selftest(manager):
    result = manager.selftest()
    assert result.canary_ok and result.ok, result
    assert (
        result.containment_mode
        == {
            "linux": "landlock+seccomp",
            "darwin": "seatbelt",
            "win32": "lpac+job",
        }[sys.platform]
    )
    status = manager.status()
    assert status.runner_available and status.containment_ok
    assert not status.starter_ready and not status.available


@pytest.mark.parametrize("read", [True, False])
def test_canary_breach_never_launches_target(manager, tmp_path, read):
    work = tmp_path / "work"
    work.mkdir()
    bait = work / "bait"
    bait.write_bytes(b"readable")
    spec = _spec(work, "open('launched', 'w').close()")
    spec = (
        replace(spec, canary_read_path=str(bait))
        if read
        else replace(spec, canary_write_dir=str(work))
    )
    outcome = manager.run_confined(spec)
    assert not outcome.canary_ok and not outcome.ok
    assert outcome.error == "containment_breach", outcome
    assert not (work / "launched").exists()


def test_missing_runner_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("GUNTHER_RUNNER_PATH", str(tmp_path / "missing"))
    manager = RuntimeManager(runtime_dir=tmp_path / "runtime")
    assert not manager.status().runner_available
    assert not manager.selftest().ok
    script = tmp_path / "unsafe.py"
    script.write_text("open('launched', 'w').close()")
    with pytest.raises(RuntimeError, match="Containment runner unavailable"):
        manager.run_confined(_spec(tmp_path, script.read_text()))
    with pytest.raises(RuntimeError, match="Containment runner unavailable"):
        manager.run_python(script_path=script, work_dir=tmp_path, input_dirs=[])
    assert not (tmp_path / "launched").exists()


def test_canary_requires_a_permission_failure(manager, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    spec = _spec(work, "open('launched', 'w').close()")
    result = manager.run_confined(replace(spec, canary_read_path=str(work / "missing")))
    assert not result.canary_ok and result.error == "containment_breach"
    assert not (work / "launched").exists()


def test_frozen_runtime_verifies_packaged_binaries_on_use(tmp_path, monkeypatch):
    root = tmp_path / "_internal"
    root.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(root), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "backend"))
    override = tmp_path / "override"
    override.write_bytes(b"override")
    override.chmod(0o700)
    for name, variable in (("gunther-runner", "GUNTHER_RUNNER_PATH"), ("uv", "GUNTHER_UV_PATH")):
        monkeypatch.setenv(variable, str(override))
        binary = root / (name + (".exe" if runtime._WINDOWS else ""))
        binary.write_bytes(name.encode())
        binary.chmod(0o700)
        manifest = {"version": 1, "executable": binary.name, "sha256": runtime._sha(binary)}
        (root / f"{name}-manifest.json").write_text(json.dumps(manifest))

    manager = RuntimeManager(runtime_dir=tmp_path / "runtime")
    assert manager._runner().parent == root and manager.uv_path.parent == root
    assert manager.tool_version_info()["runner_sha256"] == runtime._sha(manager.runner_path)
    manager.runner_path.write_bytes(b"substituted")
    manager.uv_path.write_bytes(b"substituted")
    with pytest.raises(RuntimeError, match="SHA-256"):
        manager._runner()
    with pytest.raises(RuntimeError, match="SHA-256"):
        manager._uv(tmp_path, "--version")
    assert not manager.selftest().ok


def test_runtime_outside_vault(tmp_path, monkeypatch):
    settings = SimpleNamespace(library_root=tmp_path / "library")
    vault = settings.library_root / ".gunther"
    vault.mkdir(parents=True)
    monkeypatch.setenv("GUNTHER_RUNTIME_DIR", str(vault / "runtime"))
    with pytest.raises(ValueError, match="outside the vault"):
        get_runtime_manager(settings)
    monkeypatch.setenv("GUNTHER_RUNTIME_DIR", str(tmp_path / "runtime"))
    manager = get_runtime_manager(settings)
    assert manager.runtime_dir == (tmp_path / "runtime").resolve()
    assert manager.vault_paths == (vault.resolve(),)
    with pytest.raises(ValueError, match="home directory"):
        manager.run_confined(_spec(Path.home(), "pass"))


def test_rejects_overlapping_grants(manager, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    spec = _spec(work, "open('launched','w').close()")
    for forbidden in (manager.vault_paths[0], tmp_path, work):
        result = manager.run_confined(replace(spec, input_dirs=(str(forbidden),)))
        assert not result.ok and not result.canary_ok, result
    assert not (work / "launched").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Landlock, seccomp and rlimits")
def test_hostile_python_and_real_numpy(manager, monkeypatch, tmp_path):
    for key in _SECRETS:
        monkeypatch.setenv(key, "parent-secret")
    work = tmp_path / "work"
    work.mkdir()
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    data = inputs / "data.json"
    data.write_text("[2,3,5]")
    victim = tmp_path / "private"
    victim.write_text("outside")
    (work / "link").symlink_to(victim)
    script = work / "job.py"
    script.write_text(f"""
import json, os, resource, socket, sys
from pathlib import Path
import numpy as np

def denied(fn):
    try:
        fn()
    except PermissionError:
        return
    raise AssertionError('unexpected access')

assert sys.flags.isolated
assert os.environ['HOME'] == os.getcwd()
assert os.environ['TMPDIR'] == str(Path.cwd() / 'tmp')
assert not set({_SECRETS!r}).intersection(os.environ)
assert 'parent-secret' not in os.environ.values()
assert resource.getrlimit(resource.RLIMIT_NOFILE)[1] <= 256
assert resource.getrlimit(resource.RLIMIT_AS)[1] <= 1024 ** 3
assert resource.getrlimit(resource.RLIMIT_DATA)[1] <= 1024 ** 3
denied(lambda: resource.prlimit(os.getppid(), resource.RLIMIT_NOFILE))
denied(lambda: resource.prlimit(0, resource.RLIMIT_NOFILE, (128, 128)))
denied(lambda: Path({str(victim)!r}).read_text())
denied(lambda: Path('link').read_text())
denied(lambda: Path({str(manager.vault_paths[0] / "secret")!r}).read_text())
denied(lambda: Path({str(victim)!r}).write_text('changed'))
denied(lambda: Path({str(tmp_path / "escape")!r}).touch())
denied(lambda: Path({str(data)!r}).write_text('changed'))
denied(lambda: Path({str(data)!r}).chmod(0))
denied(lambda: Path({str(sys.prefix)!r}, 'escape').touch())
denied(lambda: socket.create_connection(('127.0.0.1', 80)))
denied(lambda: socket.create_connection(('1.1.1.1', 443)))
families = (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX, socket.AF_NETLINK, socket.AF_PACKET)
for family in families:
    denied(lambda: socket.socket(family))
denied(socket.socketpair)
values = np.array(json.loads(Path({str(data)!r}).read_text()))
Path('out.json').write_text(json.dumps(int(values @ values)))
""")
    result = manager.run_python(
        script_path=script, work_dir=work, input_dirs=[inputs], lock_venv=Path(sys.prefix)
    )
    assert result.ok and result.canary_ok, result
    assert json.loads((work / "out.json").read_text()) == 38
    assert victim.read_text() == "outside"
    assert data.read_text() == "[2,3,5]"
    assert not (tmp_path / "escape").exists()


def test_output_bound_environment_and_timeout(manager, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    spec = _spec(
        work,
        "import os,sys; assert os.getenv('TZ')=='UTC'; assert 'OPENAI_API_KEY' not in os.environ;"
        "print('a'*200000); print('b'*200000,file=sys.stderr)",
    )
    result = manager.run_confined(replace(spec, extra_env={"TZ": "UTC", "OPENAI_API_KEY": "x"}))
    assert result.ok, result
    assert result.stdout_sha256 == hashlib.sha256(b"a" * 200000 + os.linesep.encode()).hexdigest()
    for output in (result.stdout, result.stderr):
        assert output.endswith("[output truncated]")
        assert len(output) < 66_000
    result = manager.run_confined(replace(_spec(work, "while True: pass"), timeout_seconds=1))
    assert result.timed_out and result.killed and not result.ok, result
    assert result.error == "timeout"


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor inheritance")
def test_runner_drops_even_explicitly_inherited_descriptors(manager, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    secret = manager.vault_paths[0] / "secret"
    with secret.open("rb") as handle:
        fd = handle.fileno()
        spec = _spec(
            work,
            f"""
import errno, os
try:
    os.fstat({fd})
except OSError as e:
    assert e.errno == errno.EBADF
else:
    raise AssertionError('descriptor still open')
""",
        )
        result = subprocess.run(
            [manager.runner_path],
            input=json.dumps(asdict(spec)),
            pass_fds=(fd,),
            text=True,
            capture_output=True,
            timeout=5,
            check=True,
        )
    assert json.loads(result.stdout)["ok"], result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper and process group")
def test_stop_reaps_tree(manager, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    script = work / "spin.py"
    script.write_text("""
import os, subprocess, sys
from pathlib import Path
child = subprocess.Popen([sys.executable, '-I', '-c', 'while True: pass'])
Path('pids.tmp').write_text(f'{os.getpid()} {child.pid}')
Path('pids.tmp').rename('pids')
while True: pass
""")
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            manager.run_python,
            script_path=script,
            work_dir=work,
            input_dirs=[],
            lock_venv=Path(sys.prefix),
            stop_event=stop,
        )
        deadline = time.monotonic() + 5
        while not (work / "pids").exists() and not future.done() and time.monotonic() < deadline:
            time.sleep(0.01)
        start = time.monotonic()
        stop.set()
        outcome = future.result(timeout=1)
        assert time.monotonic() - start < 0.5
    assert outcome.killed and not outcome.timed_out and outcome.error == "cancelled", outcome
    for pid in (work / "pids").read_text().split():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def test_stdio_allowlist(manager, monkeypatch, tmp_path):
    monkeypatch.setenv("UNLISTED", "ambient")
    rejected = dict.fromkeys(_SECRETS, "private")
    with manager.run_stdio_process(
        command=[sys.executable, "-I", "-c", "import json,os; print(json.dumps(dict(os.environ)))"],
        cwd=tmp_path,
        env_allowlist={"SERVER_SETTING": "ok", **rejected},
    ) as proc:
        out, err = proc.communicate(timeout=5)
        assert not proc.returncode, err
    env = json.loads(out)
    assert env["SERVER_SETTING"] == "ok"
    assert "UNLISTED" not in env and not set(env).intersection(rejected)


@pytest.mark.parametrize(
    "value",
    [
        "-e project",
        "--index-url=https://example.invalid",
        "https://example.invalid/p.whl",
        "http://example.invalid",
        "git+ssh://host/repo",
        "a @ https://example.invalid",
        "file:local",
        "local-1-py3-none-any.whl",
        "local.tar.gz",
        "../local",
        "/absolute",
        r"C:\path",
        "a\n--extra-index-url=x",
        "a; os_name == 'posix'",
        "a --no-build",
        "a==1 --hash=sha256:abc",
        "",
    ],
)
def test_package_specs_reject_injection_before_resolution(manager, monkeypatch, value):
    monkeypatch.setattr(manager, "_uv", lambda *_: pytest.fail("Unexpected invocation of uv"))
    with pytest.raises(ValueError):
        manager.resolve_packages([value])


def _wheel(package):
    name, version = package.split("==")
    module = name.replace("-", "_")
    info = f"{module}-{version}.dist-info"
    files = {
        f"{module}/__init__.py": "value = 42",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = f"{info}/RECORD"
    files[record] = "\n".join(f"{path},," for path in [*files, record])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as wheel:
        for path, text in files.items():
            wheel.writestr(path, text)
    return f"{module}-{version}-py3-none-any.whl", buf.getvalue()


def test_compile_then_verified_offline_sync_and_reuse(manager, monkeypatch, tmp_path):
    filename, wheel = _wheel("demo==1.0")
    digest = hashlib.sha256(wheel).hexdigest()

    def resolve(stage, *args, stop_event=None):
        assert args[:2] == ("pip", "compile")
        assert "--no-build" in args and "--generate-hashes" in args
        assert list(stage.iterdir()) == [stage / "requirements.in"]
        assert (stage / "requirements.in").read_text() == "demo>=1"
        return f"""
[[packages]]
name = "demo"
version = "1.0"
wheels = [
    {{url="https://example.invalid/{filename}",size={len(wheel)},hashes={{sha256="{digest}"}}}}
]
"""

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_uv", resolve)
        plan = manager.resolve_packages(["demo>=1"])
    assert plan.resolved_versions == {"demo": "1.0"}
    assert plan.wheel_hashes == {filename: digest}
    assert plan.estimated_bytes == len(wheel)
    assert f"--hash=sha256:{digest}" in plan.lock_text
    local = tmp_path / "local"
    local.mkdir()
    (local / filename).write_bytes(wheel + b"tampered")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        manager.ensure_lock_venv(plan, wheelhouse_dir=local)
    with pytest.raises(ValueError, match="digest mismatch"):
        manager.ensure_lock_venv(replace(plan, lock_text="demo==2"), wheelhouse_dir=local)
    (local / filename).write_bytes(wheel)
    env = manager.ensure_lock_venv(plan, wheelhouse_dir=local)
    assert env == manager.runtime_dir / "venvs" / plan.lock_hash
    assert manager.ensure_lock_venv(plan) == env
    if os.name == "posix":
        assert not env.stat().st_mode & 0o222
        assert not (env / "requirements.txt").stat().st_mode & 0o222
    work = tmp_path / "work"
    work.mkdir()
    script = work / "demo.py"
    script.write_text("import demo; print(demo.value)")
    result = manager.run_python(script_path=script, work_dir=work, input_dirs=[], lock_venv=env)
    assert result.ok and result.stdout.strip() == "42", result
    info = manager.tool_version_info()
    assert info["python_version"].startswith("3.12.") and info["app_version"] != "unknown"
    assert info["runner_sha256"] == runtime._sha(manager.runner_path)
    manager.clear_cache()
    assert not env.exists()


@pytest.mark.parametrize("install", [False, True])
def test_stop_terminates_uv_and_discards_unpublished_environment(
    manager, tmp_path, monkeypatch, install,
):
    stop = threading.Event()
    started = threading.Event()
    popen = subprocess.Popen
    spawned = []

    def sleeping_uv(_command, **kwargs):
        child = popen([sys.executable, "-I", "-c", "import time; time.sleep(10)"], **kwargs)
        spawned.append(child)
        started.set()
        return child

    manager.uv_path = Path(sys.executable)
    monkeypatch.setattr(manager, "_base", lambda *args, **kwargs: Path(sys.executable))
    monkeypatch.setattr(subprocess, "Popen", sleeping_uv)
    filename, wheel = _wheel("demo==1.0")
    (tmp_path / filename).write_bytes(wheel)
    plan = runtime._wheel_plan(("demo",), {filename: hashlib.sha256(wheel).hexdigest()})
    with ThreadPoolExecutor(max_workers=1) as pool:
        if install:
            future = pool.submit(
                manager.ensure_lock_venv, plan, wheelhouse_dir=tmp_path, stop_event=stop,
            )
        else:
            future = pool.submit(manager.resolve_packages, ["demo"], stop_event=stop)
        assert started.wait(timeout=5)
        stop.set()
        with pytest.raises(RuntimeError, match="cancelled"):
            future.result(timeout=2)
    assert len(spawned) == 1 and spawned[0].poll() is not None
    assert not list(manager._dir("staging").iterdir())
    assert not list(manager._dir("venvs").iterdir())


def _cached_python(manager):
    env = manager._dir("venvs") / "cached"
    python = env / runtime._BIN
    python.parent.mkdir(parents=True)
    base = Path(sys._base_executable).resolve()
    if runtime._WINDOWS:
        python.touch()
    else:
        python.symlink_to(base)
    (env / "pyvenv.cfg").write_text(f"home = {base.parent}\nversion_info = 3.12.0\n")
    return env


def test_cached_python_rejects_untrusted_home(manager, tmp_path, monkeypatch):
    env = _cached_python(manager)
    script = tmp_path / "job.py"
    script.write_text("pass")
    (env / "pyvenv.cfg").write_text(f"home = {tmp_path}\nversion_info = 3.12.0\n")
    monkeypatch.setattr(manager, "run_confined", lambda *_a, **_kw: pytest.fail("launched"))
    with pytest.raises(RuntimeError, match="Untrusted Python environment"):
        manager.run_python(script_path=script, work_dir=tmp_path, input_dirs=[], lock_venv=env)
    assert env not in runtime._leased_venvs


def test_clear_cache_preserves_shared_active_leases(manager, tmp_path, monkeypatch):
    env = _cached_python(manager)
    idle = env.parent / "idle"
    idle.mkdir()
    base = manager._dir("python")
    other = RuntimeManager(runtime_dir=manager.runtime_dir)
    monkeypatch.setattr(other, "status", lambda: None)
    work = tmp_path / "work"
    work.mkdir()
    script = work / "job.py"
    script.write_text("pass")

    def during_run(_spec, **_kwargs):
        with other._lease_venv(env):
            assert runtime._leased_venvs[env] == 2
        other.clear_cache()
        assert env.is_dir() and base.is_dir() and not idle.exists()
        raise RuntimeError("guest stopped")

    monkeypatch.setattr(manager, "run_confined", during_run)
    with pytest.raises(RuntimeError, match="guest stopped"):
        manager.run_python(script_path=script, work_dir=work, input_dirs=[], lock_venv=env)
    other.clear_cache()
    assert not env.exists() and not base.exists()


def _archive(path, files):
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
    else:
        with tarfile.open(path, "w:gz") as archive:
            for name, data in files.items():
                item = tarfile.TarInfo(name)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))


@pytest.mark.parametrize("suffix", [".tar.gz", ".zip"])
def test_starter_offline_integrity_and_atomic_publication(manager, tmp_path, monkeypatch, suffix):
    archive = tmp_path / ("starter" + suffix)
    wheels = dict(_wheel(package) for package in runtime._STARTER)
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in wheels.items()}
    files = {f"wheels/{k}": v for k, v in wheels.items()}
    manifest = {"version": 1, "files": {f"wheels/{k}": v for k, v in hashes.items()}}
    files["manifest.json"] = json.dumps(manifest).encode()
    _archive(archive, files)
    with pytest.raises(ValueError, match="build-pinned"):
        manager.setup_starter_pack(offline_archive=archive)
    canonical = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    monkeypatch.setattr(runtime, "_STARTER_DIGESTS", {hashlib.sha256(canonical).hexdigest()})
    status = manager.setup_starter_pack(offline_archive=archive)
    assert status.starter_ready and status.available and status.disk_bytes > 0, status
    assert Path(status.python_path).is_file()
    assert status.starter_packages == runtime.STARTER_PACKAGES
    online = runtime._wheel_plan(
        runtime._STARTER, hashes, urls={k: f"https://example.invalid/{k}" for k in hashes}
    )
    monkeypatch.setattr(manager, "resolve_packages", lambda _: online)
    assert manager.setup_starter_pack().python_path == status.python_path
    manifest["files"][next(iter(files))] = "0" * 64
    files["manifest.json"] = json.dumps(manifest).encode()
    _archive(archive, files)
    with pytest.raises(ValueError, match="SHA-256"):
        manager.setup_starter_pack(offline_archive=archive)
    assert manager.status().python_path == status.python_path
    _archive(archive, {"wheels/../../escape": b"bad"})
    with pytest.raises(ValueError, match="Unsafe"):
        manager.setup_starter_pack(offline_archive=archive)
    assert not (manager.runtime_dir / "staging" / "escape").exists()
    assert not manager.clear_cache().starter_ready
    assert not Path(status.python_path).exists()
