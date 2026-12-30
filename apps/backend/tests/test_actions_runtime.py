"""Live checks against the same native release runner used by the backend."""

import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import venv
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from gunther import actions_runtime as runtime
from gunther.actions_runtime import RunnerOutcome, RunnerSpec, RuntimeManager, get_runtime_manager
from gunther.tools.python_tool import guest_directory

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


def _smoke_environment(manager, root, full):
    if full:
        # A managed base interpreter is trusted only by its own runtime.
        for candidate in (manager, RuntimeManager(vault_paths=manager.vault_paths)):
            if starter := candidate._starter():
                return candidate, starter
        if sys.prefix == sys.base_prefix or any(
            find_spec(module) is None for module in runtime._STARTER_MODULES.values()
        ):
            pytest.fail(
                "GUNTHER_SMOKE_STARTER=1 needs an installed starter in GUNTHER_RUNTIME_DIR "
                "or a Python 3.12 venv containing all starter modules."
            )
    env = Path(sys.prefix)
    if sys.prefix == sys.base_prefix:
        env = root / "smoke venv"
        venv.EnvBuilder(symlinks=not runtime._WINDOWS).create(env)
    return RuntimeManager(runtime_dir=root, vault_paths=manager.vault_paths), env


def test_full_smoke_selects_installed_starter_outside_test_venv(manager, tmp_path, monkeypatch):
    installed = RuntimeManager(runtime_dir=tmp_path / "installed")
    env = _cached_starter(installed)
    monkeypatch.setenv("GUNTHER_RUNTIME_DIR", str(installed.runtime_dir))
    selected, python = _smoke_environment(manager, tmp_path, True)
    assert selected.runtime_dir == installed.runtime_dir and python == env
    assert selected.vault_paths == manager.vault_paths


def test_confined_python_smoke(manager, tmp_path, monkeypatch):
    """Run the real offline guest with the same staged input alias as a tool call."""
    root = tmp_path / "Application Support" / "Gunther runtime"
    full = os.environ.get("GUNTHER_SMOKE_STARTER") == "1"
    if not full and not manager.runner_path and not os.environ.get("GUNTHER_RUNNER_PATH"):
        pytest.skip("Build the release containment runner or set GUNTHER_RUNNER_PATH")
    runtime_manager, env = _smoke_environment(manager, root, full)
    secret = manager.vault_paths[0] / "secret"
    assert secret.is_file()
    staged = root / "runs" / "smoke" / "inputs"
    staged.mkdir(parents=True)
    data = "city,count\nMünchen,3\n".encode()
    (staged / "data.csv").write_bytes(data)
    pins = {"data.csv": hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    monkeypatch.setenv("GUNTHER_AUTH_TOKEN", "parent-only")
    with guest_directory(SimpleNamespace(runs_dir=root / "runs"), "smoke", pins) as (work, inputs):
        script = work / "read CSV.py"
        script.write_text(f"""
import csv, os, socket, sys
from pathlib import Path

assert sys.prefix != sys.base_prefix and sys.flags.isolated
assert sys.flags.utf8_mode and sys.dont_write_bytecode
assert sys.stdout.encoding.lower() == "utf-8"
assert os.environ["MPLBACKEND"] == "Agg"
assert "GUNTHER_AUTH_TOKEN" not in os.environ
with Path("inputs/data.csv").open(newline="", encoding="utf-8") as stream:
    row, = csv.DictReader(stream)
label = row["city"] + " – " + row["count"]
print(label)
Path("outputs/result.txt").write_text(label, encoding="utf-8")

def denied(operation):
    try:
        operation()
    except PermissionError:
        return
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10013:  # WSAEACCES
            return
        raise
    raise AssertionError("Unexpected access")

def bind():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))

denied(lambda: Path({str(secret)!r}).read_bytes())
denied(lambda: Path("inputs/new.txt").touch())
denied(bind)
denied(lambda: socket.create_connection(("127.0.0.1", 9), timeout=2))
if {full!r}:
    import numpy, pandas, matplotlib, PIL, openpyxl, pypdf, docx
    from matplotlib import pyplot as plt
    from PIL import Image
    assert matplotlib.get_backend().lower() == "agg"
    plt.bar([row["city"]], [int(row["count"])])
    plt.title(label)
    plt.savefig("outputs/chart.png")
    with Image.open("outputs/chart.png") as image:
        assert image.format == "PNG"
        image.load()
""", encoding="utf-8")
        result = runtime_manager.run_python(
            script_path=script, work_dir=work, input_dirs=[inputs], lock_venv=env,
            # The first chart builds a font cache in the fresh work directory.
            timeout_seconds=90 if full else 30,
        )
        assert result.ok and result.canary_ok, (result, result.stderr)
        assert result.stdout.strip() == "München – 3"
        assert (work / "outputs/result.txt").read_text(encoding="utf-8") == "München – 3"
        assert (inputs / "data.csv").read_bytes() == data and not (inputs / "new.txt").exists()
        if full:
            assert (work / "outputs/chart.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("diagnostics", [
    {},
    {"failure_stage": "pre_exec:setrlimit(RLIMIT_NOFILE)", "failure_errno": 22},
    {"failure_stage": "memory_limit"},
])
def test_invoke_reads_legacy_and_staged_failures(manager, tmp_path, monkeypatch, diagnostics):
    error = "memory_limit" if diagnostics.get("failure_stage") == "memory_limit" else (
        "containment_unavailable"
    )
    payload = {
        "ok": False, "exit_code": -1, "timed_out": False, "killed": error == "memory_limit",
        "wall_ms": 1, "stdout": "", "stderr": "", "canary_ok": error == "memory_limit",
        "containment_mode": "seatbelt", "error": error, **diagnostics,
    }
    child = MagicMock(returncode=0, stdin=io.BytesIO())
    child.__enter__.return_value = child
    child.communicate.return_value = json.dumps(payload).encode(), b""
    monkeypatch.setattr(manager, "_runner", lambda: Path(sys.executable))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: child)
    result = manager.run_confined(_spec(tmp_path, "pass"))
    assert result.error == error
    assert result.failure_stage == diagnostics.get("failure_stage")
    assert result.failure_errno == diagnostics.get("failure_errno")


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
    assert not result.canary_ok and result.error == "containment_unavailable"
    assert result.failure_stage == "canary:read_secret" and result.failure_errno == errno.ENOENT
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
import json, os, resource, socket, subprocess, sys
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
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
assert 0 <= soft <= hard <= 1024
assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
denied(lambda: resource.prlimit(os.getppid(), resource.RLIMIT_NOFILE))
denied(lambda: resource.prlimit(0, resource.RLIMIT_NOFILE, (128, 128)))
denied(lambda: subprocess.run([sys.executable, "-I", "-c", "pass"], check=True))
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
    assert result.ok and result.canary_ok, (result, result.stderr)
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux resident memory supervision")
def test_resident_memory_limit_stops_the_guest(manager, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    # Leave space for interpreter startup, then make twice the allowance resident.
    limit_mb = 32
    spec = _spec(work, f"""
import mmap, time
data = bytearray({2 * limit_mb} * 1024 ** 2)
for index in range(0, len(data), mmap.PAGESIZE):
    data[index] = 1
time.sleep(2)
""")
    result = manager.run_confined(replace(spec, memory_limit_mb=limit_mb))
    assert result.canary_ok and result.killed and not result.ok and not result.timed_out, result
    assert result.error == result.failure_stage == "memory_limit"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux thread and process supervision")
def test_stop_reaps_threaded_guest(manager, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    script = work / "spin.py"
    script.write_text("""
import os, threading
from pathlib import Path
worker = threading.Thread(target=threading.Event().wait)
worker.start()
Path('pids.tmp').write_text(f'{os.getpid()} {worker.native_id}')
Path('pids.tmp').rename('pids')
worker.join()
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
    assert outcome.killed and not outcome.timed_out and outcome.error == "cancelled", outcome.stderr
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
        f"{runtime._STARTER_MODULES.get(name, module)}/__init__.py": "value = 42",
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


def _cached_python(manager, name="cached"):
    env = manager._dir("venvs") / name
    python = env / runtime._BIN
    python.parent.mkdir(parents=True)
    base = Path(sys._base_executable).resolve()
    if runtime._WINDOWS:
        python.touch()
    else:
        python.symlink_to(base)
    (env / "pyvenv.cfg").write_text(f"home = {base.parent}\nversion_info = 3.12.0\n")
    return env


def _cached_starter(manager, *, real=False):
    lock = hashlib.sha256(b"").hexdigest()
    name = f"starter-{lock}"
    if real:
        env = manager._dir("venvs") / name
        venv.EnvBuilder(symlinks=not runtime._WINDOWS).create(env)
    else:
        env = _cached_python(manager, name)
    (env / "requirements.txt").write_bytes(b"")
    (manager.runtime_dir / "starter").write_text(lock)
    return env


def test_missing_starter_import_disables_python_but_preserves_containment(manager):
    env = _cached_starter(manager, real=True)
    site = env / ("Lib/site-packages" if runtime._WINDOWS else "lib/python3.12/site-packages")
    for module in runtime._STARTER_MODULES.values():
        (site / f"{module}.py").write_text("value = 42")
    assert manager.status().available
    (site / "docx.py").rename(site / "docx.disabled")
    for status in (manager.status(), manager.status(verify=True)):
        assert status.runner_available and status.containment_ok and status.starter_ready
        assert not status.available and status.detail.startswith("starter:")
        assert str(env) not in status.detail


@pytest.fixture
def mocked_starter(manager, monkeypatch):
    env = _cached_starter(manager)
    manager.runner_path = Path(sys.executable)
    passed = RunnerOutcome(True, 0, False, False, 1, "✓\n", "", True, "seatbelt")
    monkeypatch.setattr(manager, "selftest", Mock(return_value=passed))
    monkeypatch.setattr(manager, "run_python", Mock(return_value=passed))
    yield env
    manager._invalidate_starter_checks()


@pytest.mark.parametrize(
    "error", ["timeout", "cancelled", "memory_limit", "containment_unavailable"],
)
def test_starter_retries_transient_failures(manager, mocked_starter, error):
    containment = error == "containment_unavailable"
    failed = replace(
        manager.selftest.return_value, ok=False, canary_ok=not containment, error=error,
        failure_stage="pre_exec:setsid" if containment else error,
        failure_errno=22 if containment else None,
        containment_detail="Invalid argument (os error 22)" if containment else "",
    )
    manager.run_python.side_effect = [failed, manager.selftest.return_value]
    status = manager.status()
    assert status.runner_available and not status.available
    assert status.containment_ok is not containment and status.detail
    if containment:
        assert status.detail == "pre_exec:setsid: Invalid argument (os error 22)"
    assert manager.status().available and manager.run_python.call_count == 2


def test_status_does_not_wait_for_an_install_or_another_probe(manager, mocked_starter):
    started, release = threading.Event(), threading.Event()

    def slow_probe(**kwargs):
        started.set()
        assert release.wait(10)
        return manager.selftest.return_value

    manager.run_python.side_effect = slow_probe
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            with runtime._CACHE_LOCK:
                first = pool.submit(manager.status)
                assert started.wait(3)
                other = pool.submit(manager.status, verify=True).result(timeout=3)
                assert other.containment_ok and not other.available
                assert "in progress" in other.detail
                assert manager.run_python.call_count == 1
            assert not manager.clear_cache().starter_ready
            assert mocked_starter.is_dir()
        finally:
            release.set()
        assert not first.result(timeout=3).available
    assert not any(key[1] == str(mocked_starter) for key in runtime._STARTER_CHECK_CACHE)
    assert mocked_starter not in runtime._leased_venvs


def test_cache_fingerprints_site_packages_and_base_python(mocked_starter, manager, tmp_path):
    env = mocked_starter
    site = env / "Lib/site-packages"
    site.mkdir(parents=True)
    package = site / "test.py"
    package.write_text("value = 0")
    assert manager.status().available
    info = package.stat()
    os.utime(package, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
    assert manager.status().available and manager.run_python.call_count == 2
    base = tmp_path / "base-python"
    base.write_bytes(b"original")
    before = runtime._starter_identity(env, env / runtime._BIN, base)
    base.write_bytes(b"replacement")
    assert runtime._starter_identity(env, env / runtime._BIN, base) != before


def test_status_sanitizes_unexpected_runner_and_starter_errors(manager, monkeypatch, caplog):
    private = str(manager.runtime_dir / "private")
    manager.runner_path = Path(sys.executable)
    monkeypatch.setattr(manager, "_invoke", Mock(side_effect=OSError(private)))
    failed = manager.status()
    assert not failed.runner_available and not failed.containment_ok
    assert failed.detail.startswith("selftest:") and private not in failed.detail
    assert private in caplog.text
    caplog.clear()
    _cached_starter(manager)
    passed = RunnerOutcome(True, 0, False, False, 1, "", "", True, "seatbelt")
    monkeypatch.setattr(manager, "selftest", lambda: passed)
    monkeypatch.setattr(manager, "run_python", Mock(side_effect=RuntimeError(private)))
    failed = manager.status()
    assert failed.runner_available and failed.containment_ok and not failed.available
    assert failed.detail.startswith("starter:") and private not in failed.detail
    assert private in caplog.text


def test_starter_probe_cache_is_shared_forced_and_bound_to_runtime(manager, monkeypatch):
    env = _cached_starter(manager)
    runner = manager.runtime_dir / "runner"
    runner.write_bytes(b"original")
    runner.chmod(0o700)
    other = RuntimeManager(runtime_dir=manager.runtime_dir)
    for instance in (manager, other):
        instance.runner_path = runner
    passed = RunnerOutcome(True, 0, False, False, 1, "✓\n", "", True, "seatbelt")
    canary = passed
    probe = passed
    checks, probes = [], []

    def invoke(self, spec, *, selftest=False, stop_event=None):
        if selftest:
            checks.append(spec)
            return canary
        assert spec.args[:-1] == ("-I", "-X", "utf8", "-B")
        assert spec.timeout_seconds == 90
        assert not spec.allow_network and spec.extra_env == {"MPLBACKEND": "Agg"}
        assert runtime._leased_venvs[env] and Path(spec.args[-1]).is_file()
        probes.append(spec)
        return probe

    monkeypatch.setattr(RuntimeManager, "_invoke", invoke)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda m: m.status(), (manager, other)))
    assert all(s.available and s.containment_ok and s.starter_ready for s in results)
    assert len(probes) == 1 and len(checks) == 2
    assert not Path(probes[0].work_dir).exists() and env not in runtime._leased_venvs
    probe = replace(
        passed, ok=False, canary_ok=False, error="containment_unavailable",
        failure_stage="canary:offline_bind", containment_detail="containment check failed",
    )
    failed = other.status(verify=True)
    assert failed.runner_available and failed.starter_ready
    assert not failed.available and not failed.containment_ok
    assert failed.detail == "canary:offline_bind: containment check failed"
    assert manager.status().detail == failed.detail and len(probes) == 2
    probe = passed
    config = env / "pyvenv.cfg"
    config.write_text(config.read_text() + "include-system-site-packages = false\n")
    assert manager.status().available and len(probes) == 3
    canary = replace(passed, ok=False, canary_ok=False, error="containment_breach")
    blocked = manager.status(verify=True)
    assert not blocked.available and not blocked.containment_ok and blocked.detail
    assert len(probes) == 3
    canary = passed
    assert other.status().available and len(probes) == 4
    runner.write_bytes(b"replacement")
    assert manager.status().available and len(probes) == 5
    assert not manager.clear_cache().starter_ready
    assert not any(key[1] == str(env) for key in runtime._STARTER_CHECK_CACHE)


def test_cached_python_rejects_untrusted_home(manager, tmp_path, monkeypatch):
    env = _cached_python(manager)
    script = tmp_path / "job.py"
    script.write_text("pass")
    (env / "pyvenv.cfg").write_text(f"home = {tmp_path}\nversion_info = 3.12.0\n")
    monkeypatch.setattr(manager, "run_confined", lambda *_a, **_kw: pytest.fail("launched"))
    with pytest.raises(RuntimeError, match="Untrusted Python environment"):
        manager.run_python(script_path=script, work_dir=tmp_path, input_dirs=[], lock_venv=env)
    assert env not in runtime._leased_venvs


@pytest.mark.parametrize("name", ["cache", "venvs", "python"])
def test_discard_and_clear_cache_refuse_directory_junctions(manager, monkeypatch, name):
    roots = [manager._dir(folder) for folder in ("cache", "venvs", "python")]
    target = manager.runtime_dir / name
    protected = target / "keep"
    protected.write_text("untouched")
    pointer = manager.runtime_dir / "starter"
    pointer.write_text("current")
    monkeypatch.setattr(Path, "is_junction", lambda path: path == target)
    with pytest.raises(ValueError, match="linked runtime directory"):
        runtime._discard(target)
    with pytest.raises(ValueError, match="linked runtime directory"):
        manager.clear_cache()
    assert protected.read_text() == "untouched" and pointer.read_text() == "current"
    assert all(root.is_dir() for root in roots)


def test_sealing_and_binary_checks_reject_linked_content(tmp_path, monkeypatch):
    root = tmp_path / "environment"
    linked = root / "linked"
    linked.mkdir(parents=True)
    file = linked / "keep"
    file.write_bytes(b"contents")
    manifest = linked / "keep-manifest.json"
    manifest.write_text(json.dumps({"executable": file.name, "sha256": runtime._sha(file)}))
    before = file.stat().st_mode
    monkeypatch.setattr(Path, "is_junction", lambda path: path == linked)
    runtime._seal(root)
    assert file.stat().st_mode == before
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(Path, "is_junction", lambda path: path == file)
    with pytest.raises(RuntimeError, match="SHA-256"):
        runtime._verify_packaged_binary(file)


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
    probe = Mock(wraps=manager.run_python)
    monkeypatch.setattr(manager, "run_python", probe)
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
    assert manager.status().available and probe.call_count == 1
    online = runtime._wheel_plan(
        runtime._STARTER, hashes, urls={k: f"https://example.invalid/{k}" for k in hashes}
    )
    monkeypatch.setattr(manager, "resolve_packages", lambda _: online)
    assert manager.setup_starter_pack().python_path == status.python_path
    assert probe.call_count == 2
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
