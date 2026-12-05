"""Shared content-addressed read-only Python runtime and v4 execution seals."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from cruxible_provider_runtime.artifact import DistributionPin
from cruxible_provider_runtime.backends import (
    ExecutionSealV3,
    ExecutionSealV4,
    LocalEnvBackend,
    MaterializationRequest,
    UvSyncBuilder,
    ensure_shared_runtime,
    verify_execution_seal,
    write_execution_seal,
)
from cruxible_provider_runtime.cache import MaterializationCache
from cruxible_provider_runtime.canonical import canonical_json
from cruxible_provider_runtime.digests import materialization_digest
from cruxible_provider_runtime.errors import RefusalCode, RefusalError
from cruxible_provider_runtime.index import ArtifactFetcher, IndexConfig, TransportResponse
from cruxible_provider_runtime.resolution import (
    MarkerEnvironment,
    ResolvedDistribution,
    ResolvedSet,
)
from cruxible_provider_runtime.runtime_store import (
    collect_runtime_inventory,
    rmtree_readonly,
    verify_shared_runtime_dir,
)

ROOT_NAME = "sample-provider"
DEP_NAME = "sample-dep"
VERSION = "0.1.0"


class _FilesystemTransport:
    def get(self, url: str) -> TransportResponse:
        path = Path(url.removeprefix("file://"))
        if not path.is_file():
            return TransportResponse(status=404, final_url=url, body=b"")
        return TransportResponse(status=200, final_url=url, body=path.read_bytes())


def _dir_logical_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        if not path.is_symlink() and path.is_file():
            total += path.lstat().st_size
    return total


def _make_local_repo(
    workspace: Path,
) -> tuple[str, Path, DistributionPin, ResolvedSet, MarkerEnvironment]:
    sources = workspace / "sources"
    for name, module, deps in (
        (DEP_NAME, "sample_dep", "[]"),
        (ROOT_NAME, "sample_provider", f'["{DEP_NAME}"]'),
    ):
        pkg = sources / name
        (pkg / "src" / module).mkdir(parents=True)
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "{VERSION}"\n'
            f'requires-python = ">=3.11"\ndependencies = {deps}\n\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n\n'
            f'[tool.hatch.build.targets.wheel]\npackages = ["src/{module}"]\n',
            encoding="utf-8",
        )
        body = (
            'VALUE = "from-dep"\n'
            if name == DEP_NAME
            else "from sample_dep import VALUE\n\ndef greet(who: str) -> dict[str, str]:\n"
            '    return {"who": who, "dep": VALUE}\n'
        )
        (pkg / "src" / module / "__init__.py").write_text(body, encoding="utf-8")

    simple = workspace / "simple"
    wheels: dict[str, tuple[Path, str]] = {}
    for name in (DEP_NAME, ROOT_NAME):
        target = simple / name
        target.mkdir(parents=True)
        res = subprocess.run(
            ["uv", "build", "--wheel", "--no-config", "-o", str(target), str(sources / name)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        wheel = next(target.glob("*.whl"))
        digest = "sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest()
        wheels[name] = (wheel, digest)
        (target / "index.html").write_text(
            f'<a href="{wheel.name}#{digest.replace(":", "=")}">{wheel.name}</a>\n',
            encoding="utf-8",
        )
    (simple / "index.html").write_text(
        "".join(f'<a href="{name}/">{name}</a>\n' for name in sorted(wheels)),
        encoding="utf-8",
    )
    project = workspace / "project"
    shutil.copytree(sources / ROOT_NAME, project)
    lock_res = subprocess.run(
        ["uv", "lock", "--no-config", "--default-index", simple.as_uri()],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert lock_res.returncode == 0, lock_res.stderr

    env = MarkerEnvironment(
        id="test-env",
        markers={
            "implementation_name": "cpython",
            "os_name": "posix",
            "platform_machine": "x86_64",
            "python_full_version": "3.12.0",
            "python_version": "3.12",
            "sys_platform": "linux",
        },
        tags=("py3-none-any",),
    )
    dep_wheel, dep_sha = wheels[DEP_NAME]
    root_wheel, root_sha = wheels[ROOT_NAME]
    resolved = ResolvedSet(
        root_name=ROOT_NAME,
        marker_environment=env,
        distributions=(
            ResolvedDistribution(
                name=DEP_NAME,
                version=VERSION,
                artifact_id=dep_sha,
                kind="wheel",
                filename=dep_wheel.name,
                url=dep_wheel.as_uri(),
            ),
        ),
    )
    pin = DistributionPin(
        name=ROOT_NAME,
        version=VERSION,
        filename=root_wheel.name,
        sha256=root_sha,
        index_url=simple.as_uri(),
        url=root_wheel.as_uri(),
    )
    return simple.as_uri(), project / "uv.lock", pin, resolved, env


@pytest.fixture(scope="module")
def sample_repo(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, Path, DistributionPin, ResolvedSet, MarkerEnvironment]:
    if shutil.which("uv") is None:
        pytest.skip("uv executable is required")
    return _make_local_repo(tmp_path_factory.mktemp("shared-rt-repo"))


def _make_fake_linux_runtime(root: Path, *, external_dir: Path) -> Path:
    """Create a synthetic Linux-like runtime tree with versioned .so symlinks."""
    bin_dir = root / "bin"
    lib_dir = root / "lib"
    bin_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    exe = bin_dir / "python3.13"
    exe.write_bytes(b"\x7fELF-fake-python3.13-binary")
    os.chmod(exe, 0o755)
    real_so = lib_dir / "libpython3.13.so.1.0"
    real_so.write_bytes(b"\x7fELF-fake-libpython-shared-object" * 256)
    (lib_dir / "libpython3.13.so").symlink_to("libpython3.13.so.1.0")
    (lib_dir / "libpython3.so").symlink_to("libpython3.13.so")
    # Static archives, gdb scripts, and broken symlinks must not be copied.
    (lib_dir / "libpython3.13.a").write_bytes(b"!<arch>\nstatic-archive")
    (lib_dir / "libpython3.13.so.1.0-gdb.py").write_text("# gdb helper\n", encoding="utf-8")
    (lib_dir / "libpython3.13d.so").symlink_to("missing.so")
    # External symlink inside lib/ must be materialized as a regular file.
    external_dir.mkdir(parents=True, exist_ok=True)
    outside_so = external_dir / "libpython-external.so"
    outside_so.write_bytes(b"\x7fELF-external-libpython")
    (lib_dir / "libpython3.13.so.1").symlink_to(outside_so)
    return exe


def test_collect_and_ensure_shared_runtime_handles_linux_so_symlinks(tmp_path: Path) -> None:
    exe = _make_fake_linux_runtime(tmp_path / "host-py", external_dir=tmp_path / "external")
    runtime_dir = tmp_path / "runtimes"

    spec = collect_runtime_inventory(exe)
    file_paths = [entry.path for entry in spec.record.files]
    link_map = {entry.path: entry.target for entry in spec.record.links}
    assert file_paths == [
        "bin/python3.13",
        "lib/libpython3.13.so.1",
        "lib/libpython3.13.so.1.0",
    ]
    assert link_map == {
        "lib/libpython3.13.so": "libpython3.13.so.1.0",
        "lib/libpython3.so": "libpython3.13.so.1.0",
    }

    stored, record = ensure_shared_runtime(exe, runtime_dir)
    assert stored.parent == runtime_dir.resolve()
    assert stored.name == record.dirname
    assert (runtime_dir.stat().st_mode & 0o777) == 0o700
    assert (stored.stat().st_mode & 0o777) == 0o500
    assert not (stored / "lib" / "libpython3.13.so.1").is_symlink()
    assert (stored / "lib" / "libpython3.13.so").is_symlink()
    assert os.readlink(stored / "lib" / "libpython3.13.so") == "libpython3.13.so.1.0"
    for entry in record.files:
        mode = stat.S_IMODE((stored / entry.path).lstat().st_mode)
        assert mode & 0o222 == 0
        assert mode & 0o077 == 0

    verify_shared_runtime_dir(stored, record, shared_runtime_dir=runtime_dir)

    # Tampering with libpython bytes fails verification even after chmod back to 0o500.
    lib_path = stored / "lib" / "libpython3.13.so.1.0"
    os.chmod(stored / "lib", 0o700)
    os.chmod(lib_path, 0o700)
    lib_path.write_bytes(b"tampered-libpython")
    os.chmod(lib_path, 0o500)
    os.chmod(stored / "lib", 0o500)
    with pytest.raises(RefusalError, match="digest does not reproduce") as exc:
        verify_shared_runtime_dir(stored, record, shared_runtime_dir=runtime_dir)
    assert exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE

    # Re-calling ensure_shared_runtime heals the corrupted directory from the clean source.
    healed, _ = ensure_shared_runtime(exe, runtime_dir)
    assert healed == stored
    verify_shared_runtime_dir(healed, record, shared_runtime_dir=runtime_dir)
    rmtree_readonly(runtime_dir)


def test_shared_runtime_permissions_and_concurrency(tmp_path: Path) -> None:
    exe = _make_fake_linux_runtime(tmp_path / "host-py", external_dir=tmp_path / "external")

    bad_dir = tmp_path / "world-readable"
    bad_dir.mkdir(mode=0o755)
    with pytest.raises(RefusalError) as exc:
        ensure_shared_runtime(exe, bad_dir)
    assert exc.value.code is RefusalCode.CACHE_PERMISSIONS

    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    symlink_dir = tmp_path / "link-dir"
    symlink_dir.symlink_to(real_dir)
    with pytest.raises(RefusalError) as sym_exc:
        ensure_shared_runtime(exe, symlink_dir)
    assert sym_exc.value.code is RefusalCode.CACHE_PERMISSIONS

    runtime_dir = tmp_path / "concurrent-runtimes"
    barrier = threading.Barrier(4)
    results: list[Path] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            root, _ = ensure_shared_runtime(exe, runtime_dir)
            results.append(root)
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    assert len(results) == 4
    assert len(set(results)) == 1
    assert not any(p.name.startswith(".staging-") for p in runtime_dir.iterdir())
    rmtree_readonly(runtime_dir)


def test_shared_runtime_v4_deduplicates_libpython_and_runs_provider(
    sample_repo: tuple[str, Path, DistributionPin, ResolvedSet, MarkerEnvironment],
    tmp_path: Path,
) -> None:
    index_url, lock_path, pin, resolved, _env = sample_repo
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    runtime_dir = tmp_path / "runtimes"

    v3_env = tmp_path / "v3-env"
    v3_env.mkdir()
    UvSyncBuilder(python_executable=sys.executable).build(
        MaterializationRequest(
            target=v3_env,
            resolved=resolved,
            fetcher=fetcher,
            lock_path=lock_path,
            distribution=pin,
        )
    )
    v3_seal = verify_execution_seal(
        v3_env,
        expected_materialization_digest=materialization_digest(
            resolved, distribution_sha256=pin.sha256
        ),
        interpreter_path=v3_env / ".venv" / "bin" / "python",
    )
    assert isinstance(v3_seal, ExecutionSealV3)

    cache = MaterializationCache(tmp_path / "cache", shared_runtime_dir=runtime_dir)
    builder = UvSyncBuilder(python_executable=sys.executable)
    backend = LocalEnvBackend(cache, fetcher, builder)

    digest_1 = "sha256:" + "11" * 32
    digest_2 = "sha256:" + "22" * 32
    env_1 = backend.materialize(digest_1, resolved, lock_path=lock_path, distribution=pin)
    env_2 = backend.materialize(digest_2, resolved, lock_path=lock_path, distribution=pin)

    raw_seal = (env_1 / "execution-seal.json").read_bytes()
    assert raw_seal == canonical_json(json.loads(raw_seal))
    v4_seal = verify_execution_seal(
        env_1,
        expected_materialization_digest=materialization_digest(
            resolved, distribution_sha256=pin.sha256
        ),
        shared_runtime_dir=runtime_dir,
        interpreter_path=builder.interpreter(env_1),
    )
    assert isinstance(v4_seal, ExecutionSealV4)
    assert v4_seal.runtime.link_path == ".venv/bin/python"
    assert not Path(v4_seal.runtime.target).is_absolute()
    assert not list((env_1 / ".venv" / "lib").glob("libpython*"))
    assert builder.interpreter(env_1).is_symlink()
    assert builder.interpreter(env_1).resolve() == builder.interpreter(env_2).resolve()

    runtime_entries = [
        p for p in runtime_dir.iterdir() if p.is_dir() and p.name.startswith("sha256-")
    ]
    assert len(runtime_entries) == 1
    assert _dir_logical_bytes(env_1) < _dir_logical_bytes(v3_env)

    # Sibling python* aliases remain internal relative symlinks to "python".
    for alias in (env_1 / ".venv" / "bin").glob("python*"):
        if alias.name == "python":
            continue
        if alias.is_symlink():
            assert os.readlink(alias) == "python"

    # The sealed interpreter runs the installed provider without ambient env vars.
    proc = subprocess.run(
        [
            str(builder.interpreter(env_1)),
            "-c",
            "import json, sample_provider; print(json.dumps(sample_provider.greet('world')))",
        ],
        env=dict(builder.child_env(env_1)),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"who": "world", "dep": "from-dep"}

    # Cache verify succeeds both with and without explicit shared_runtime_dir on cache.
    assert cache.verify(digest_1) == env_1
    plain_cache = MaterializationCache(tmp_path / "cache")
    assert plain_cache.verify(digest_1) == env_1

    # Wrong configured shared_runtime_dir is refused.
    other_rt = tmp_path / "other-runtimes"
    other_rt.mkdir(mode=0o700)
    with pytest.raises(RefusalError, match="outside the configured shared runtime root"):
        verify_execution_seal(env_1, shared_runtime_dir=other_rt)
    wrong_cache = MaterializationCache(tmp_path / "cache", shared_runtime_dir=other_rt)
    with pytest.raises(RefusalError) as wrong_exc:
        wrong_cache.verify(digest_1)
    assert wrong_exc.value.code is RefusalCode.CACHE_INTEGRITY

    # Relocating the parent state directory preserves v4 verification and execution.
    relocated = tmp_path / "relocated"
    relocated.mkdir()
    shutil.copytree(tmp_path / "cache", relocated / "cache", symlinks=True)
    shutil.copytree(runtime_dir, relocated / "runtimes", symlinks=True)
    os.chmod(relocated / "cache", 0o700)
    os.chmod(relocated / "runtimes", 0o700)
    relocated_cache = MaterializationCache(
        relocated / "cache", shared_runtime_dir=relocated / "runtimes"
    )
    relocated_env = relocated_cache.verify(digest_1)
    verify_execution_seal(
        relocated_env,
        shared_runtime_dir=relocated / "runtimes",
        interpreter_path=builder.interpreter(relocated_env),
    )
    reloc_proc = subprocess.run(
        [
            str(builder.interpreter(relocated_env)),
            "-c",
            "import json, sample_provider; print(json.dumps(sample_provider.greet('moved')))",
        ],
        env=dict(builder.child_env(relocated_env)),
        capture_output=True,
        text=True,
        check=False,
    )
    assert reloc_proc.returncode == 0, reloc_proc.stderr
    assert json.loads(reloc_proc.stdout) == {"who": "moved", "dep": "from-dep"}

    rmtree_readonly(runtime_dir)
    rmtree_readonly(relocated / "runtimes")


def test_tampering_shared_runtime_fails_verify_and_triggers_rebuild(
    sample_repo: tuple[str, Path, DistributionPin, ResolvedSet, MarkerEnvironment],
    tmp_path: Path,
) -> None:
    index_url, lock_path, pin, resolved, _env = sample_repo
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    runtime_dir = tmp_path / "runtimes"
    cache = MaterializationCache(tmp_path / "cache", shared_runtime_dir=runtime_dir)
    builder = UvSyncBuilder(python_executable=sys.executable)
    backend = LocalEnvBackend(cache, fetcher, builder)

    digest = "sha256:" + "aa" * 32
    env_path = backend.materialize(digest, resolved, lock_path=lock_path, distribution=pin)
    runtime_interp = builder.interpreter(env_path).resolve(strict=True)
    runtime_root = runtime_interp.parent.parent
    original_bytes = runtime_interp.read_bytes()

    # 1. Widening permissions without modifying bytes is refused.
    os.chmod(runtime_interp.parent, 0o700)
    os.chmod(runtime_interp, 0o700)
    with pytest.raises(RefusalError, match="read-only") as perm_exc:
        verify_execution_seal(env_path, shared_runtime_dir=runtime_dir)
    assert perm_exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE
    with pytest.raises(RefusalError, match="read-only") as cache_perm_exc:
        cache.verify(digest)
    assert cache_perm_exc.value.code is RefusalCode.CACHE_INTEGRITY

    # 2. Unexpected file or empty directory inside shared runtime root is refused.
    extra = runtime_interp.parent / "rogue"
    extra.write_bytes(b"extra")
    os.chmod(runtime_interp, 0o500)
    os.chmod(runtime_interp.parent, 0o500)
    with pytest.raises(RefusalError, match="inventory differs"):
        verify_execution_seal(env_path, shared_runtime_dir=runtime_dir)
    os.chmod(runtime_interp.parent, 0o700)
    extra.unlink()
    extra_dir = runtime_interp.parent / "rogue-dir"
    extra_dir.mkdir(mode=0o500)
    os.chmod(runtime_interp.parent, 0o500)
    with pytest.raises(RefusalError, match="inventory differs"):
        verify_execution_seal(env_path, shared_runtime_dir=runtime_dir)
    os.chmod(runtime_interp.parent, 0o700)
    extra_dir.rmdir()

    # 3. Modifying the shared interpreter binary fails verify() with digest mismatch.
    os.chmod(runtime_interp, 0o700)
    runtime_interp.write_bytes(original_bytes + b"\x00tamper")
    os.chmod(runtime_interp, 0o500)
    os.chmod(runtime_interp.parent, 0o500)
    with pytest.raises(RefusalError, match="digest does not reproduce") as mod_exc:
        verify_execution_seal(env_path, shared_runtime_dir=runtime_dir)
    assert mod_exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE
    with pytest.raises(RefusalError, match="digest does not reproduce") as cache_mod_exc:
        cache.verify(digest)
    assert cache_mod_exc.value.code is RefusalCode.CACHE_INTEGRITY

    # 4. Also verify a cache without explicit shared_runtime_dir catches the tampering.
    with pytest.raises(RefusalError, match="digest does not reproduce"):
        MaterializationCache(tmp_path / "cache").verify(digest)

    # 5. Re-materializing heals the tampered shared runtime and passes verify().
    rebuilt = backend.materialize(digest, resolved, lock_path=lock_path, distribution=pin)
    assert cache.verify(digest) == rebuilt
    assert runtime_interp.read_bytes() == original_bytes

    # 6. Modifying libpython inside the shared runtime (when present) fails verify().
    lib_files = [
        p for p in (runtime_root / "lib").glob("libpython*") if p.is_file() and not p.is_symlink()
    ]
    if lib_files:
        lib_file = lib_files[0]
        os.chmod(lib_file.parent, 0o700)
        os.chmod(lib_file, 0o700)
        with lib_file.open("r+b") as handle:
            first_byte = handle.read(1)
            handle.seek(0)
            handle.write(bytes([first_byte[0] ^ 0xFF]))
        os.chmod(lib_file, 0o500)
        os.chmod(lib_file.parent, 0o500)
        with pytest.raises(RefusalError, match="digest does not reproduce"):
            cache.verify(digest)
        with pytest.raises(RefusalError, match="digest does not reproduce"):
            verify_execution_seal(rebuilt, shared_runtime_dir=runtime_dir)

    # 7. Deleting the shared runtime directory fails verify() cleanly.
    rmtree_readonly(runtime_root)
    with pytest.raises(RefusalError) as del_exc:
        cache.verify(digest)
    assert del_exc.value.code is RefusalCode.CACHE_INTEGRITY
    with pytest.raises(RefusalError) as del_seal_exc:
        verify_execution_seal(rebuilt, shared_runtime_dir=runtime_dir)
    assert del_seal_exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE


@pytest.mark.parametrize(
    "kind", ["absolute", "relative_escape", "direct_runtime", "bounce", "cycle", "dangling"]
)
def test_arbitrary_external_and_unsafe_symlinks_remain_refused(
    sample_repo: tuple[str, Path, DistributionPin, ResolvedSet, MarkerEnvironment],
    tmp_path: Path,
    kind: str,
) -> None:
    index_url, lock_path, pin, resolved, _env = sample_repo
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    runtime_dir = tmp_path / "runtimes"
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    UvSyncBuilder(python_executable=sys.executable, shared_runtime_dir=runtime_dir).build(
        MaterializationRequest(
            target=env_dir,
            resolved=resolved,
            fetcher=fetcher,
            lock_path=lock_path,
            distribution=pin,
        )
    )
    seal = verify_execution_seal(env_dir, shared_runtime_dir=runtime_dir)
    assert isinstance(seal, ExecutionSealV4)

    rogue = env_dir / ".venv" / "bin" / "rogue-link"
    if kind == "absolute":
        rogue.symlink_to(outside.resolve())
    elif kind == "relative_escape":
        rogue.symlink_to(os.path.relpath(outside.resolve(), rogue.parent.resolve()))
    elif kind == "direct_runtime":
        rogue.symlink_to(seal.runtime.target)
    elif kind == "bounce":
        rogue.symlink_to(f"../../../{env_dir.name}/uv.lock")
    elif kind == "cycle":
        rogue.symlink_to("rogue-link")
    else:
        rogue.symlink_to("does-not-exist")

    with pytest.raises(RefusalError) as exc:
        write_execution_seal(
            env_dir,
            resolved,
            root=pin,
            runtime=seal.runtime,
            shared_runtime_dir=runtime_dir,
        )
    assert exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE
    rmtree_readonly(runtime_dir)
