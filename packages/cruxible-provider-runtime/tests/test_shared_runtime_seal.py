"""Shared content-addressed read-only Python runtime and v4 execution seals."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from cruxible_provider_runtime.artifact import DistributionPin
from cruxible_provider_runtime.backends import (
    ExecutionSealV2,
    ExecutionSealV3,
    ExecutionSealV4,
    LocalEnvBackend,
    MaterializationRequest,
    UvSyncBuilder,
    ensure_shared_runtime,
    verify_execution_seal,
    write_execution_seal,
)
from cruxible_provider_runtime.cache import SEAL_FILENAME, MaterializationCache, tree_digest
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
    RUNTIME_DIR_MODE,
    RUNTIME_INTERPRETER_MODE,
    RUNTIME_LIBRARY_MODE,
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


def _build_elf64(
    *,
    needed: tuple[str, ...] = (),
    runpath: str | None = None,
    rpath: str | None = None,
    static: bool = False,
) -> bytes:
    """Build a minimal, structurally valid little-endian 64-bit ELF binary."""
    ident = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\x00" * 8
    if static:
        ehdr = ident + struct.pack("<HHIQQQIHHHHHH", 2, 62, 1, 0, 0, 0, 0, 64, 56, 0, 64, 0, 0)
        return ehdr

    strtab = bytearray(b"\x00")
    entries: list[tuple[int, int]] = []

    def add_str(value: str) -> int:
        offset = len(strtab)
        strtab.extend(value.encode("utf-8") + b"\x00")
        return offset

    for dep in needed:
        entries.append((1, add_str(dep)))  # DT_NEEDED
    if rpath is not None:
        entries.append((15, add_str(rpath)))  # DT_RPATH
    if runpath is not None:
        entries.append((29, add_str(runpath)))  # DT_RUNPATH

    phnum = 2
    phoff = 64
    dyn_off = phoff + phnum * 56
    # +3 entries: DT_STRTAB, DT_STRSZ, DT_NULL
    dyn_size = (len(entries) + 3) * 16
    str_off = dyn_off + dyn_size
    total_size = str_off + len(strtab)
    vaddr_base = 0x400000

    entries.append((5, vaddr_base + str_off))  # DT_STRTAB
    entries.append((10, len(strtab)))  # DT_STRSZ
    entries.append((0, 0))  # DT_NULL

    ehdr = ident + struct.pack("<HHIQQQIHHHHHH", 2, 62, 1, 0, phoff, 0, 0, 64, 56, phnum, 64, 0, 0)
    ph_load = struct.pack(
        "<IIQQQQQQ", 1, 5, 0, vaddr_base, vaddr_base, total_size, total_size, 0x1000
    )
    ph_dyn = struct.pack(
        "<IIQQQQQQ",
        2,
        6,
        dyn_off,
        vaddr_base + dyn_off,
        vaddr_base + dyn_off,
        dyn_size,
        dyn_size,
        8,
    )
    dyn_bytes = b"".join(struct.pack("<qQ", tag, val) for tag, val in entries)
    return ehdr + ph_load + ph_dyn + dyn_bytes + bytes(strtab)


def _pad8(data: bytes) -> bytes:
    rem = len(data) % 8
    return data if rem == 0 else data + b"\x00" * (8 - rem)


def _build_macho64(
    *,
    dylibs: tuple[str, ...] = (),
    rpaths: tuple[str, ...] = (),
    install_name: str | None = None,
) -> bytes:
    """Build a minimal, structurally valid little-endian 64-bit Mach-O binary."""
    cmds: list[bytes] = []
    if install_name is not None:
        raw = install_name.encode("utf-8") + b"\x00"
        size = len(_pad8(b"\x00" * 24 + raw))
        cmds.append(_pad8(struct.pack("<IIIIII", 0x0D, size, 24, 0, 0, 0) + raw))
    for dep in dylibs:
        raw = dep.encode("utf-8") + b"\x00"
        size = len(_pad8(b"\x00" * 24 + raw))
        cmds.append(_pad8(struct.pack("<IIIIII", 0x0C, size, 24, 0, 0, 0) + raw))
    for rp in rpaths:
        raw = rp.encode("utf-8") + b"\x00"
        size = len(_pad8(b"\x00" * 12 + raw))
        cmds.append(_pad8(struct.pack("<III", 0x8000001C, size, 12) + raw))
    cmd_blob = b"".join(cmds)
    header = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, len(cmds), len(cmd_blob), 0, 0)
    return header + cmd_blob


def _build_macho_fat(slices: tuple[bytes, ...]) -> bytes:
    """Wrap Mach-O slices in a minimal 32-bit universal fat Mach-O container."""
    offset = 8 + len(slices) * 20
    arch_entries: list[bytes] = []
    for idx, slc in enumerate(slices):
        arch_entries.append(struct.pack(">IIIII", 0x0100000C + idx, 0, offset, len(slc), 3))
        offset += len(slc)
    return struct.pack(">II", 0xCAFEBABE, len(slices)) + b"".join(arch_entries) + b"".join(slices)


def _make_fake_linux_runtime(root: Path, *, external_dir: Path) -> Path:
    """Create a synthetic Linux-like runtime tree with valid ELF64 binaries and .so symlinks."""
    bin_dir = root / "bin"
    lib_dir = root / "lib"
    bin_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    exe = bin_dir / "python3.13"
    exe.write_bytes(
        _build_elf64(needed=("libpython3.13.so.1.0", "libc.so.6"), runpath="$ORIGIN/../lib")
    )
    os.chmod(exe, 0o755)
    real_so = lib_dir / "libpython3.13.so.1.0"
    real_so.write_bytes(_build_elf64(needed=("libc.so.6", "libm.so.6")) + b"\x00" * 2048)
    (lib_dir / "libpython3.13.so").symlink_to("libpython3.13.so.1.0")
    (lib_dir / "libpython3.so").symlink_to("libpython3.13.so")
    # Static archives, gdb scripts, and broken symlinks must not be copied.
    (lib_dir / "libpython3.13.a").write_bytes(b"!<arch>\nstatic-archive")
    (lib_dir / "libpython3.13.so.1.0-gdb.py").write_text("# gdb helper\n", encoding="utf-8")
    (lib_dir / "libpython3.13d.so").symlink_to("missing.so")
    # External symlink inside lib/ must be materialized as a regular file.
    external_dir.mkdir(parents=True, exist_ok=True)
    outside_so = external_dir / "libpython-external.so"
    outside_so.write_bytes(_build_elf64(needed=("libc.so.6",)))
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
        expected_mode = (
            RUNTIME_INTERPRETER_MODE if entry.path == record.interpreter else RUNTIME_LIBRARY_MODE
        )
        assert mode == expected_mode

    verify_shared_runtime_dir(stored, record, shared_runtime_dir=runtime_dir)

    # Exact mode verification: non-executable interpreter (0o400) and executable lib (0o500) refuse.
    exe_path = stored / record.interpreter
    os.chmod(stored / "bin", 0o700)
    os.chmod(exe_path, 0o400)
    os.chmod(stored / "bin", RUNTIME_DIR_MODE)
    with pytest.raises(RefusalError, match="0o500"):
        verify_shared_runtime_dir(stored, record, shared_runtime_dir=runtime_dir)
    os.chmod(stored / "bin", 0o700)
    os.chmod(exe_path, RUNTIME_INTERPRETER_MODE)
    os.chmod(stored / "bin", RUNTIME_DIR_MODE)

    lib_path = stored / "lib" / "libpython3.13.so.1.0"
    os.chmod(stored / "lib", 0o700)
    os.chmod(lib_path, 0o500)
    os.chmod(stored / "lib", RUNTIME_DIR_MODE)
    with pytest.raises(RefusalError, match="0o400"):
        verify_shared_runtime_dir(stored, record, shared_runtime_dir=runtime_dir)

    # Tampering with libpython bytes fails verification even after chmod back to 0o400.
    os.chmod(stored / "lib", 0o700)
    os.chmod(lib_path, 0o700)
    lib_path.write_bytes(b"tampered-libpython")
    os.chmod(lib_path, RUNTIME_LIBRARY_MODE)
    os.chmod(stored / "lib", RUNTIME_DIR_MODE)
    with pytest.raises(RefusalError, match="digest does not reproduce") as exc:
        verify_shared_runtime_dir(stored, record, shared_runtime_dir=runtime_dir)
    assert exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE

    # Re-calling ensure_shared_runtime heals the corrupted directory atomically without leftovers.
    healed, _ = ensure_shared_runtime(exe, runtime_dir)
    assert healed == stored
    assert not any(p.name.startswith((".staging-", ".replacing-")) for p in runtime_dir.iterdir())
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

    # Two genuinely distinct resolutions (with sample-dep vs without sample-dep)
    # produce distinct materialization digests while sharing one runtime dir.
    resolved_no_deps = resolved.model_copy(update={"distributions": ()})
    digest_1 = materialization_digest(resolved, distribution_sha256=pin.sha256)
    digest_2 = materialization_digest(resolved_no_deps, distribution_sha256=pin.sha256)
    assert digest_1 != digest_2
    env_1 = backend.materialize(digest_1, resolved, lock_path=lock_path, distribution=pin)
    env_2 = backend.materialize(digest_2, resolved_no_deps, lock_path=lock_path, distribution=pin)
    assert env_1 != env_2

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

    # Cache verify succeeds with explicit shared_runtime_dir and refuses when omitted
    # without deleting the healthy v4 cache entry.
    assert cache.verify(digest_1) == env_1
    plain_cache = MaterializationCache(tmp_path / "cache")
    with pytest.raises(RefusalError, match="shared_runtime_dir") as missing_rt_exc:
        plain_cache.verify(digest_1)
    assert missing_rt_exc.value.code is RefusalCode.CACHE_INTEGRITY
    assert missing_rt_exc.value.refusal.detail.get("reason") == "missing_shared_runtime_dir"
    with pytest.raises(RefusalError, match="shared_runtime_dir"):
        plain_cache.get_or_materialize(
            digest_1, lambda _t: pytest.fail("must not rebuild when shared_runtime_dir is unset")
        )
    assert env_1.exists()

    with pytest.raises(RefusalError, match="shared_runtime_dir"):
        verify_execution_seal(env_1)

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

    digest = materialization_digest(resolved, distribution_sha256=pin.sha256)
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

    # 4. A cache without explicit shared_runtime_dir also refuses v4 verification.
    with pytest.raises(RefusalError, match="shared_runtime_dir"):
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
        assert stat.S_IMODE(lib_file.lstat().st_mode) == RUNTIME_LIBRARY_MODE
        os.chmod(lib_file.parent, 0o700)
        os.chmod(lib_file, 0o700)
        with lib_file.open("r+b") as handle:
            first_byte = handle.read(1)
            handle.seek(0)
            handle.write(bytes([first_byte[0] ^ 0xFF]))
        os.chmod(lib_file, RUNTIME_LIBRARY_MODE)
        os.chmod(lib_file.parent, RUNTIME_DIR_MODE)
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


def _write_legacy_v2_entry(cache: MaterializationCache, digest: str) -> Path:
    """Create a sealed cache entry carrying a frozen legacy v2 execution seal."""
    cache.ensure_root()
    entry = cache.path_for(digest)
    (entry / ".venv" / "bin").mkdir(parents=True)
    site_packages = entry / ".venv" / "lib" / "python3.12" / "site-packages"
    (site_packages / "sample_provider-0.1.0.dist-info").mkdir(parents=True)
    interp = entry / ".venv" / "bin" / "python"
    interp.write_bytes(b"legacy-python-binary")
    os.chmod(interp, 0o755)
    (entry / ".venv" / "bin" / "python3").symlink_to("python")
    lock_file = entry / "uv.lock"
    lock_file.write_bytes(b"version = 1\n")
    files = []
    for path in sorted(entry.rglob("*"), key=lambda p: p.relative_to(entry).as_posix().encode()):
        if path.is_file():
            files.append(
                {
                    "path": path.relative_to(entry).as_posix(),
                    "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )
    (entry / "execution-seal.json").write_bytes(
        canonical_json(
            {
                "tag": "cruxible.provider.seal.v2",
                "materialization_digest": digest,
                "lock_sha256": "sha256:" + hashlib.sha256(lock_file.read_bytes()).hexdigest(),
                "installed_distributions": {"sample-provider": "0.1.0"},
                "files": files,
            }
        )
    )
    (entry / SEAL_FILENAME).write_text(
        json.dumps(
            {
                "seal_version": 1,
                "materialization_digest": digest,
                "tree_digest": tree_digest(entry),
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return entry


def test_offline_cache_hit_preserves_and_verifies_legacy_v2_entry(tmp_path: Path) -> None:
    digest = "sha256:" + "2a" * 32
    cache = MaterializationCache(tmp_path / "cache")
    entry = _write_legacy_v2_entry(cache, digest)

    def offline_builder(_target: Path) -> None:
        raise RefusalError(RefusalCode.AIR_GAPPED_CACHE_MISS, "offline")

    assert cache.get_or_materialize(digest, offline_builder) == entry
    assert entry.exists()
    v2_seal = verify_execution_seal(
        entry,
        expected_materialization_digest=digest,
        interpreter_path=entry / ".venv" / "bin" / "python",
    )
    assert isinstance(v2_seal, ExecutionSealV2)


def test_unsupported_seal_tag_and_failed_offline_rebuild_preserve_existing_entry(
    tmp_path: Path,
) -> None:
    digest = "sha256:" + "9f" * 32
    cache = MaterializationCache(tmp_path / "cache")
    entry = _write_legacy_v2_entry(cache, digest)

    # Unsupported future seal tag refuses cleanly without deleting or rebuilding.
    (entry / "execution-seal.json").write_bytes(
        canonical_json({"tag": "cruxible.provider.seal.v99", "materialization_digest": digest})
    )
    (entry / SEAL_FILENAME).write_text(
        json.dumps(
            {
                "seal_version": 1,
                "materialization_digest": digest,
                "tree_digest": tree_digest(entry),
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    with pytest.raises(RefusalError, match="unsupported tag") as tag_exc:
        cache.get_or_materialize(
            digest, lambda _t: pytest.fail("must not rebuild unsupported seal format")
        )
    assert tag_exc.value.refusal.detail.get("reason") == "unsupported_seal_format"
    assert entry.exists()

    # True corruption whose offline rebuild fails leaves the existing entry on disk.
    corrupt_digest = "sha256:" + "8e" * 32
    corrupt_entry = _write_legacy_v2_entry(cache, corrupt_digest)
    (corrupt_entry / ".venv" / "bin" / "python").write_bytes(b"corrupted")

    def air_gapped_builder(_target: Path) -> None:
        raise RefusalError(RefusalCode.AIR_GAPPED_CACHE_MISS, "air-gapped")

    with pytest.raises(RefusalError) as offline_exc:
        cache.get_or_materialize(corrupt_digest, air_gapped_builder)
    assert offline_exc.value.code is RefusalCode.AIR_GAPPED_CACHE_MISS
    assert corrupt_entry.exists()
    assert not any(p.name.startswith((".staging-", ".replacing-")) for p in cache.root.iterdir())


def test_cache_verify_rejects_mismatched_execution_seal_digest_and_unsafe_seal_files(
    tmp_path: Path,
) -> None:
    requested = "sha256:" + "3b" * 32
    other = "sha256:" + "4c" * 32
    cache = MaterializationCache(tmp_path / "cache")
    entry = _write_legacy_v2_entry(cache, requested)

    # Rewrite execution-seal.json to name a different materialization_digest and re-seal cache.
    raw = json.loads((entry / "execution-seal.json").read_text(encoding="utf-8"))
    raw["materialization_digest"] = other
    (entry / "execution-seal.json").write_bytes(canonical_json(raw))
    (entry / SEAL_FILENAME).write_text(
        json.dumps(
            {
                "seal_version": 1,
                "materialization_digest": requested,
                "tree_digest": tree_digest(entry),
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    with pytest.raises(RefusalError, match="differs from requested digest") as mismatch_exc:
        cache.verify(requested)
    assert mismatch_exc.value.code is RefusalCode.CACHE_INTEGRITY

    # Restore valid entry, then test symlinked and hardlinked .cruxible-seal.json.
    shutil.rmtree(entry)
    entry = _write_legacy_v2_entry(cache, requested)
    seal_file = entry / SEAL_FILENAME
    seal_copy = tmp_path / "external-seal.json"
    seal_copy.write_bytes(seal_file.read_bytes())

    seal_file.unlink()
    seal_file.symlink_to(seal_copy)
    with pytest.raises(RefusalError, match="symlink"):
        cache.verify(requested)
    with pytest.raises(RefusalError, match="singly-linked regular file"):
        verify_execution_seal(entry)

    seal_file.unlink()
    os.link(seal_copy, seal_file)
    with pytest.raises(RefusalError, match="hard links"):
        cache.verify(requested)
    with pytest.raises(RefusalError, match="singly-linked regular file"):
        verify_execution_seal(entry)


def test_failed_runtime_repair_does_not_delete_existing_runtime_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = _make_fake_linux_runtime(tmp_path / "host-py", external_dir=tmp_path / "external")
    runtime_dir = tmp_path / "runtimes"
    stored, _record = ensure_shared_runtime(exe, runtime_dir)

    # Corrupt a library so ensure_shared_runtime attempts repair.
    lib_path = stored / "lib" / "libpython3.13.so.1.0"
    os.chmod(stored / "lib", 0o700)
    os.chmod(lib_path, 0o700)
    lib_path.write_bytes(b"damaged")
    os.chmod(lib_path, RUNTIME_LIBRARY_MODE)
    os.chmod(stored / "lib", RUNTIME_DIR_MODE)

    def boom(_src: object, _dst: object) -> None:
        raise OSError("disk full during staging")

    monkeypatch.setattr("cruxible_provider_runtime.runtime_store.shutil.copy2", boom)
    with pytest.raises(OSError, match="disk full during staging"):
        ensure_shared_runtime(exe, runtime_dir)

    # Existing runtime directory remains intact and no staging leftovers remain.
    assert stored.is_dir()
    assert lib_path.read_bytes() == b"damaged"
    assert not any(p.name.startswith((".staging-", ".replacing-")) for p in runtime_dir.iterdir())
    rmtree_readonly(runtime_dir)


def test_second_invocation_on_same_binding_catches_shared_runtime_byte_drift(
    sample_repo: tuple[str, Path, DistributionPin, ResolvedSet, MarkerEnvironment],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revalidation checks the v4 shared runtime BEFORE the env_path fingerprint gate."""
    from cruxible_provider_runtime.artifact import (
        LocalEnvBackendPin,
        ProviderArtifactPayload,
    )
    from cruxible_provider_runtime.binding import BindRequest, bind
    from cruxible_provider_runtime.budget import ProcessOutcome
    from cruxible_provider_runtime.execute import invoke
    from cruxible_provider_runtime.manifest import load_manifest, manifest_digest
    from cruxible_provider_runtime.operations import ProviderOperation
    from cruxible_provider_runtime.protocol import Budgets, ResultEnvelope
    from cruxible_provider_runtime.registry import StubRegistry
    from cruxible_provider_runtime.resolution import environment_pin_key

    index_url, lock_path, pin, resolved, marker_env = sample_repo
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        "schema_version: 2\n"
        "provider_id: sample-provider\n"
        "distribution:\n"
        f"  name: {ROOT_NAME}\n"
        f"  version: '{VERSION}'\n"
        "supported_protocol_majors: [2]\n"
        "implementations:\n"
        "  - entrypoint: sample_provider:greet\n"
        "    backends: [local_env]\n"
        "    deterministic: true\n"
        "    declared_endpoints: []\n"
        "    requires_extras: []\n",
        encoding="utf-8",
    )
    manifest = load_manifest(manifest_path)
    m_digest = manifest_digest(manifest)
    lock_sha = "sha256:" + hashlib.sha256(lock_path.read_bytes()).hexdigest()
    mat_digest = materialization_digest(resolved, distribution_sha256=pin.sha256)
    artifact = ProviderArtifactPayload(
        provider_id=manifest.provider_id,
        status="accepted",
        manifest=manifest,
        manifest_digest=m_digest,
        distribution=pin,
        local_env=LocalEnvBackendPin(
            lock_sha256=lock_sha,
            materialization_digests={environment_pin_key(marker_env.id, ()): mat_digest},
        ),
    )
    operation = ProviderOperation.model_validate(
        {
            "name": "sample.greet",
            "description": "Greets caller.",
            "source": {"path": "src/sample_provider/__init__.py"},
            "serves": ["sample.greet"],
            "in": "sample.greet.request@1",
            "out": "sample.greet.result@1",
            "effect": "pure",
            "refusals": {},
            "entrypoint": "sample_provider:greet",
        }
    )
    registry = StubRegistry()
    registry.register_provider(artifact, (operation,))

    # Local-index lock spells wheel URLs relative to index; return our exact resolved set.
    monkeypatch.setattr(
        "cruxible_provider_runtime.binding.resolve",
        lambda *_args, **_kwargs: resolved,
    )

    runtime_dir = tmp_path / "runtimes"
    cache = MaterializationCache(tmp_path / "cache", shared_runtime_dir=runtime_dir)
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    builder = UvSyncBuilder(python_executable=sys.executable)
    backend = LocalEnvBackend(cache, fetcher, builder)

    binding = bind(
        registry,
        BindRequest(
            provider_id="sample-provider",
            operation="sample.greet",
            backend_kind="local_env",
            manifest_path=manifest_path,
            lock_path=lock_path,
            marker_environment=marker_env,
        ),
        local_backend=backend,
    )
    assert binding.shared_runtime_pin is not None
    assert binding.shared_runtime_dir == runtime_dir
    assert binding.env_path is not None

    spawn_calls: list[str] = []

    def fake_invoke(
        _self: LocalEnvBackend,
        _env_path: Path,
        *,
        entrypoint: str,
        stdin_bytes: bytes,
        budgets: Budgets,
        pass_fds: tuple[int, ...] = (),
    ) -> ProcessOutcome:
        del entrypoint, budgets, pass_fds
        ctx = json.loads(stdin_bytes.decode("utf-8"))
        spawn_calls.append(ctx["run_id"])
        env_out = ResultEnvelope(
            protocol_version="2.0",
            run_id=ctx["run_id"],
            status="ok",
            output={"who": "ok"},
        )
        return ProcessOutcome(
            stdout=env_out.model_dump_json().encode("utf-8"),
            stderr=b"",
            returncode=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(LocalEnvBackend, "invoke", fake_invoke)

    budgets = Budgets(wall_clock_seconds=10.0, output_bytes=65536)
    first = invoke(
        binding,
        registry=registry,
        payload={"who": "alice"},
        budgets=budgets,
        run_id="run-1",
        local_backend=backend,
    )
    assert first.status == "ok"
    assert spawn_calls == ["run-1"]
    # Confirm env_path fingerprint is cached in tree_watch (second call would take fast path).
    assert str(binding.env_path) in binding.tree_watch

    # Mutate shared libpython (or shared interpreter on static builds) AND restore exact mtime!
    runtime_interp = builder.interpreter(binding.env_path).resolve(strict=True)
    runtime_root = runtime_interp.parent.parent
    lib_files = sorted(
        p for p in (runtime_root / "lib").glob("libpython*") if p.is_file() and not p.is_symlink()
    )
    victim = lib_files[0] if lib_files else runtime_interp
    victim_mode = RUNTIME_LIBRARY_MODE if lib_files else RUNTIME_INTERPRETER_MODE
    orig_dir_stat = victim.parent.lstat()
    orig_file_stat = victim.lstat()

    os.chmod(victim.parent, 0o700)
    os.chmod(victim, 0o700)
    with victim.open("r+b") as handle:
        b0 = handle.read(1)
        handle.seek(0)
        handle.write(bytes([b0[0] ^ 0xFF]))
    os.chmod(victim, victim_mode)
    os.utime(victim, ns=(orig_file_stat.st_atime_ns, orig_file_stat.st_mtime_ns))
    os.chmod(victim.parent, RUNTIME_DIR_MODE)
    os.utime(victim.parent, ns=(orig_dir_stat.st_atime_ns, orig_dir_stat.st_mtime_ns))

    # Second invocation on the SAME binding MUST refuse without spawning the child.
    with pytest.raises(RefusalError, match="digest does not reproduce") as exc:
        invoke(
            binding,
            registry=registry,
            payload={"who": "bob"},
            budgets=budgets,
            run_id="run-2",
            local_backend=backend,
        )
    assert exc.value.code is RefusalCode.CACHE_INTEGRITY
    assert spawn_calls == ["run-1"]
    rmtree_readonly(runtime_dir)


def test_macho_and_elf_supported_loader_layouts(tmp_path: Path) -> None:
    # 1. Mach-O with @executable_path/../lib/libpython3.13.dylib and LC_ID_DYLIB on dylib.
    m1 = tmp_path / "macho-exec"
    (m1 / "bin").mkdir(parents=True)
    (m1 / "lib").mkdir()
    (m1 / "lib" / "libpython3.13.dylib").write_bytes(
        _build_macho64(
            dylibs=("/usr/lib/libSystem.B.dylib",),
            install_name="/abs/host/path/lib/libpython3.13.dylib",
        )
    )
    m1_exe = m1 / "bin" / "python3.13"
    m1_exe.write_bytes(
        _build_macho64(
            dylibs=(
                "@executable_path/../lib/libpython3.13.dylib",
                "/usr/lib/libSystem.B.dylib",
            )
        )
    )
    stored, record = ensure_shared_runtime(m1_exe, tmp_path / "rt-m1")
    verify_shared_runtime_dir(stored, record, shared_runtime_dir=tmp_path / "rt-m1")

    # 2. Mach-O with @rpath/libpython3.13.dylib and LC_RPATH=@executable_path/../lib.
    m2 = tmp_path / "macho-rpath"
    (m2 / "bin").mkdir(parents=True)
    (m2 / "lib").mkdir()
    (m2 / "lib" / "libpython3.13.dylib").write_bytes(
        _build_macho64(dylibs=("/usr/lib/libSystem.B.dylib",))
    )
    m2_exe = m2 / "bin" / "python3.13"
    m2_exe.write_bytes(
        _build_macho64(
            dylibs=("@rpath/libpython3.13.dylib",),
            rpaths=("@executable_path/../lib", "/opt/fallback/lib"),
        )
    )
    collect_runtime_inventory(m2_exe)

    # 3. Static Mach-O and static ELF (no libpython dependency at all).
    ms = tmp_path / "macho-static" / "bin"
    ms.mkdir(parents=True)
    ms_exe = ms / "python3.13"
    ms_exe.write_bytes(_build_macho64(dylibs=("/usr/lib/libSystem.B.dylib",)))
    collect_runtime_inventory(ms_exe)

    es = tmp_path / "elf-static" / "bin"
    es.mkdir(parents=True)
    es_exe = es / "python3.13"
    es_exe.write_bytes(_build_elf64(static=True))
    collect_runtime_inventory(es_exe)

    # 4. ELF resolving through DT_RPATH and version symlink + ${ORIGIN}.
    e1 = tmp_path / "elf-rpath"
    (e1 / "bin").mkdir(parents=True)
    (e1 / "lib").mkdir()
    (e1 / "lib" / "libpython3.13.so.1.0").write_bytes(_build_elf64(needed=("libc.so.6",)))
    (e1 / "lib" / "libpython3.13.so").symlink_to("libpython3.13.so.1.0")
    e1_exe = e1 / "bin" / "python3.13"
    e1_exe.write_bytes(_build_elf64(needed=("libpython3.13.so",), rpath="${ORIGIN}/../lib"))
    collect_runtime_inventory(e1_exe)

    # 5. ELF direct $ORIGIN path in DT_NEEDED.
    e2_exe = e1 / "bin" / "python3.13-direct"
    e2_exe.write_bytes(_build_elf64(needed=("$ORIGIN/../lib/libpython3.13.so.1.0",)))
    collect_runtime_inventory(e2_exe)

    # 6. Real host interpreter passes inspection.
    collect_runtime_inventory(Path(sys.executable))
    rmtree_readonly(tmp_path / "rt-m1")


@pytest.mark.parametrize(
    ("case", "exe_bytes"),
    [
        (
            "macho_absolute_libpython",
            _build_macho64(dylibs=("/usr/local/lib/libpython3.13.dylib",)),
        ),
        (
            "macho_framework_python",
            _build_macho64(dylibs=("/Library/Frameworks/Python.framework/Versions/3.13/Python",)),
        ),
        (
            "macho_uninventoried_relative",
            _build_macho64(dylibs=("@executable_path/../Python",)),
        ),
        (
            "macho_rpath_missing",
            _build_macho64(dylibs=("@rpath/libpython3.13.dylib",)),
        ),
        (
            "macho_rpath_external_first",
            _build_macho64(
                dylibs=("@rpath/libpython3.13.dylib",),
                rpaths=("/opt/host/lib", "@executable_path/../lib"),
            ),
        ),
        (
            "macho_rpath_escape_first",
            _build_macho64(
                dylibs=("@rpath/libpython3.13.dylib",),
                rpaths=("@executable_path/../../escape", "@executable_path/../lib"),
            ),
        ),
        (
            "macho_fat_second_slice_bad",
            _build_macho_fat(
                (
                    _build_macho64(dylibs=("@executable_path/../lib/libpython3.13.dylib",)),
                    _build_macho64(dylibs=("/usr/local/lib/libpython3.13.dylib",)),
                )
            ),
        ),
        (
            "elf_no_runpath",
            _build_elf64(needed=("libpython3.13.so.1.0",)),
        ),
        (
            "elf_host_runpath_first",
            _build_elf64(needed=("libpython3.13.so.1.0",), runpath="/usr/lib:$ORIGIN/../lib"),
        ),
        (
            "elf_empty_cwd_runpath_first",
            _build_elf64(needed=("libpython3.13.so.1.0",), runpath=":$ORIGIN/../lib"),
        ),
        (
            "elf_wrong_subdir_runpath",
            _build_elf64(needed=("libpython3.13.so.1.0",), runpath="$ORIGIN/../lib64"),
        ),
        (
            "elf_empty_runpath_overrides_rpath",
            _build_elf64(
                needed=("libpython3.13.so.1.0",),
                runpath="",
                rpath="$ORIGIN/../lib",
            ),
        ),
        (
            "elf_absolute_needed",
            _build_elf64(needed=("/usr/lib/libpython3.13.so.1.0",)),
        ),
        (
            "shell_wrapper",
            b'#!/bin/sh\nexec /usr/bin/python3 "$@"\n',
        ),
    ],
)
def test_unsupported_loader_layouts_refuse_for_v4(
    tmp_path: Path, case: str, exe_bytes: bytes
) -> None:
    root = tmp_path / case
    (root / "bin").mkdir(parents=True)
    (root / "lib").mkdir()
    (root / "lib" / "libpython3.13.dylib").write_bytes(
        _build_macho64(dylibs=("/usr/lib/libSystem.B.dylib",))
    )
    (root / "lib" / "libpython3.13.so.1.0").write_bytes(_build_elf64(needed=("libc.so.6",)))
    exe = root / "bin" / "python3.13"
    exe.write_bytes(exe_bytes)
    with pytest.raises(RefusalError, match="unsupported shared runtime layout") as exc:
        ensure_shared_runtime(exe, tmp_path / "runtimes")
    assert exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE
    assert exc.value.refusal.detail.get("reason") == "unsupported_runtime_layout"


def test_uv_sync_builder_refuses_unsupported_runtime_layout_without_v3_downgrade(
    sample_repo: tuple[str, Path, DistributionPin, ResolvedSet, MarkerEnvironment],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index_url, lock_path, pin, resolved, _env = sample_repo
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    runtime_dir = tmp_path / "runtimes"

    def refuse_unsupported(_exe: Path, _dir: Path) -> object:
        raise RefusalError(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            "unsupported shared runtime layout: synthetic host framework",
            reason="unsupported_runtime_layout",
        )

    monkeypatch.setattr(
        "cruxible_provider_runtime.backends.ensure_shared_runtime",
        refuse_unsupported,
    )
    cache = MaterializationCache(tmp_path / "cache", shared_runtime_dir=runtime_dir)
    builder = UvSyncBuilder(python_executable=sys.executable)
    backend = LocalEnvBackend(cache, fetcher, builder)
    digest = materialization_digest(resolved, distribution_sha256=pin.sha256)

    with pytest.raises(RefusalError, match="unsupported shared runtime layout") as layout_exc:
        backend.materialize(digest, resolved, lock_path=lock_path, distribution=pin)
    assert layout_exc.value.code is RefusalCode.ENVIRONMENT_DIVERGENCE
    assert layout_exc.value.refusal.detail.get("reason") == "unsupported_runtime_layout"
    assert not cache.path_for(digest).exists()

    # Non-layout failures (e.g. bad permissions on shared_runtime_dir) also propagate.
    def refuse_perms(_exe: Path, _dir: Path) -> object:
        raise RefusalError(RefusalCode.CACHE_PERMISSIONS, "unsafe runtime dir")

    monkeypatch.setattr(
        "cruxible_provider_runtime.backends.ensure_shared_runtime",
        refuse_perms,
    )
    target_fail = tmp_path / "fail-env"
    target_fail.mkdir()
    with pytest.raises(RefusalError) as perm_exc:
        UvSyncBuilder(python_executable=sys.executable, shared_runtime_dir=runtime_dir).build(
            MaterializationRequest(
                target=target_fail,
                resolved=resolved,
                fetcher=fetcher,
                lock_path=lock_path,
                distribution=pin,
            )
        )
    assert perm_exc.value.code is RefusalCode.CACHE_PERMISSIONS


def test_recheck2_fixes_nonexistent_parent_dotdot_v2_extra_file_fifo_and_no_non_atomic_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_provider_runtime.runtime_store import (
        atomic_replace_dir,
        file_sha256,
        verify_execution_seal_links_and_runtime,
    )

    # 1. ELF search entry traversing a nonexistent directory before '..' must refuse.
    rt = tmp_path / "rt-dotdot"
    (rt / "bin").mkdir(parents=True)
    (rt / "lib").mkdir()
    (rt / "lib" / "libpython3.13.so.1.0").write_bytes(_build_elf64(needed=("libc.so.6",)))
    exe = rt / "bin" / "python3.13"
    exe.write_bytes(
        _build_elf64(
            needed=("libpython3.13.so.1.0",),
            runpath="$ORIGIN/nonexistent/../lib",
        )
    )
    with pytest.raises(RefusalError, match="unsupported shared runtime layout"):
        ensure_shared_runtime(exe, tmp_path / "runtimes-dotdot")

    # 2. Legacy v2 seal must reject unlisted extra regular files (exact inventory equality).
    env_v2 = tmp_path / "env-v2"
    env_v2.mkdir()
    (env_v2 / "uv.lock").write_bytes(b"lock")
    (env_v2 / "extra.py").write_bytes(b"unlisted")
    lock_sha = file_sha256(env_v2 / "uv.lock")
    v2_seal = {
        "tag": "cruxible.provider.seal.v2",
        "materialization_digest": "sha256:" + "a" * 64,
        "lock_sha256": lock_sha,
        "installed_distributions": {"demo": "1.0.0"},
        "files": [{"path": "uv.lock", "sha256": lock_sha}],
    }
    (env_v2 / "execution-seal.json").write_bytes(canonical_json(v2_seal))
    with pytest.raises(RefusalError, match="legacy v2 execution seal inventory differs"):
        verify_execution_seal_links_and_runtime(env_v2)

    # 3. FIFO at execution-seal.json must refuse immediately without blocking tree_digest.
    fifo_dir = tmp_path / "fifo-cache"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "execution-seal.json")
    with pytest.raises(RefusalError, match="special file"):
        tree_digest(fifo_dir)

    # 4. atomic_replace_dir refuses when kernel directory exchange is unavailable,
    # leaving existing target untouched.
    parent = tmp_path / "swap-parent"
    parent.mkdir()
    existing = parent / "target"
    existing.mkdir()
    (existing / "keep.txt").write_text("original", encoding="utf-8")
    staging = parent / ".staging-1"
    staging.mkdir()
    (staging / "keep.txt").write_text("new", encoding="utf-8")
    monkeypatch.setattr(
        "cruxible_provider_runtime.runtime_store._try_exchange_dirs", lambda _s, _t: False
    )
    with pytest.raises(RefusalError, match="kernel directory exchange unavailable"):
        atomic_replace_dir(staging, existing, parent=parent)
    assert (existing / "keep.txt").read_text(encoding="utf-8") == "original"
