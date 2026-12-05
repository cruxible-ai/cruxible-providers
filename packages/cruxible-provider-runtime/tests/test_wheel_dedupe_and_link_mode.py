"""Dependency wheel deduplication and uv link-mode fallback behavior (P3)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from cruxible_provider_runtime.artifact import DistributionPin
from cruxible_provider_runtime.backends import (
    ExecutionSealV4,
    LinkMode,
    LocalEnvBackend,
    MaterializationRequest,
    UvLinkMode,
    UvSyncBuilder,
    _is_link_mode_failure,
    _link_mode_candidates,
    _run_with_link_mode_fallback,
    verify_execution_seal,
    write_execution_seal,
)
from cruxible_provider_runtime.budget import ProcessOutcome
from cruxible_provider_runtime.cache import MaterializationCache
from cruxible_provider_runtime.digests import materialization_digest
from cruxible_provider_runtime.errors import RefusalCode, RefusalError
from cruxible_provider_runtime.index import ArtifactFetcher, IndexConfig, TransportResponse
from cruxible_provider_runtime.protocol import Budgets
from cruxible_provider_runtime.resolution import (
    MarkerEnvironment,
    ResolvedDistribution,
    ResolvedSet,
)
from cruxible_provider_runtime.runtime_store import rmtree_readonly

ROOT_NAME = "sample-provider"
DEP_NAME = "sample-dep"
VERSION = "0.1.0"
PAYLOAD_BYTES = 512 * 1024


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


@pytest.fixture(scope="module")
def wheel_repo(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, Path, DistributionPin, ResolvedSet, Path]:
    if shutil.which("uv") is None:
        pytest.skip("uv executable is required")
    workspace = tmp_path_factory.mktemp("p3-wheel-repo")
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
        (pkg / "src" / module / "__init__.py").write_text("OK = True\n", encoding="utf-8")
        if name == DEP_NAME:
            # Deterministic incompressible payload so wheel size matches unpacked bytes closely.
            data = bytearray()
            counter = 0
            while len(data) < PAYLOAD_BYTES:
                data.extend(hashlib.sha256(counter.to_bytes(8, "big")).digest())
                counter += 1
            (pkg / "src" / module / "payload.bin").write_bytes(bytes(data[:PAYLOAD_BYTES]))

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
    return simple.as_uri(), project / "uv.lock", pin, resolved, dep_wheel


def test_argv_defaults_to_clone_and_validates_link_mode() -> None:
    sync = UvSyncBuilder.sync_argv("uv", Path("/env/bin/python"), Path("/env/req.txt"))
    assert sync[sync.index("--link-mode") + 1] == "clone"
    install = UvSyncBuilder.install_root_argv("uv", Path("/env/bin/python"), Path("/env/a.whl"))
    assert install[install.index("--link-mode") + 1] == "clone"

    for mode in ("clone", "hardlink", "copy"):
        typed_mode = cast(UvLinkMode, mode)
        s_argv = UvSyncBuilder.sync_argv(
            "uv", Path("/env/bin/python"), Path("/env/req.txt"), link_mode=typed_mode
        )
        i_argv = UvSyncBuilder.install_root_argv(
            "uv", Path("/env/bin/python"), Path("/env/a.whl"), link_mode=typed_mode
        )
        assert s_argv[s_argv.index("--link-mode") + 1] == mode
        assert i_argv[i_argv.index("--link-mode") + 1] == mode

    with pytest.raises(ValueError, match="link_mode"):
        UvSyncBuilder(link_mode=cast(LinkMode, "symlink"))


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("clone", ("clone", "copy")),
        ("auto", ("clone", "hardlink", "copy")),
        ("hardlink", ("hardlink", "copy")),
        ("copy", ("copy",)),
    ],
)
def test_link_mode_candidate_order(mode: LinkMode, expected: tuple[UvLinkMode, ...]) -> None:
    assert _link_mode_candidates(mode) == expected


def test_link_mode_fallback_retries_only_link_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    tried: list[str] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> ProcessOutcome:
        mode = argv[argv.index("--link-mode") + 1]
        tried.append(mode)
        if mode == "clone":
            return ProcessOutcome(
                stdout=b"",
                stderr=b"error: Failed to clone files: Operation not supported (os error 45)",
                returncode=2,
                duration_seconds=0.01,
            )
        if mode == "hardlink":
            return ProcessOutcome(
                stdout=b"",
                stderr=b"error: Failed to hardlink file: Invalid cross-device link (os error 18)",
                returncode=2,
                duration_seconds=0.01,
            )
        return ProcessOutcome(stdout=b"", stderr=b"", returncode=0, duration_seconds=0.01)

    monkeypatch.setattr("cruxible_provider_runtime.backends.run_with_budget", fake_run)
    outcome, used = _run_with_link_mode_fallback(
        _link_mode_candidates("auto"),
        lambda m: ["uv", "pip", "sync", "--link-mode", m],
        budgets=Budgets(wall_clock_seconds=10.0, output_bytes=1024),
        env={},
    )
    assert outcome.returncode == 0
    assert used == "copy"
    assert tried == ["clone", "hardlink", "copy"]

    # Default "clone" mode falls back directly to "copy" (keeps st_nlink == 1).
    tried.clear()
    outcome_clone, used_clone = _run_with_link_mode_fallback(
        _link_mode_candidates("clone"),
        lambda m: ["uv", "pip", "sync", "--link-mode", m],
        budgets=Budgets(wall_clock_seconds=10.0, output_bytes=1024),
        env={},
    )
    assert outcome_clone.returncode == 0
    assert used_clone == "copy"
    assert tried == ["clone", "copy"]

    # Hash verification failure must never retry under a different link mode.
    tried.clear()

    def fake_hash_fail(argv: list[str], **_kwargs: Any) -> ProcessOutcome:
        tried.append(argv[argv.index("--link-mode") + 1])
        return ProcessOutcome(
            stdout=b"",
            stderr=b"error: Hash mismatch in --require-hashes mode (failed to link archive)",
            returncode=1,
            duration_seconds=0.01,
        )

    monkeypatch.setattr("cruxible_provider_runtime.backends.run_with_budget", fake_hash_fail)
    assert not _is_link_mode_failure(b"error: hash mismatch for package foo")
    failed, failed_mode = _run_with_link_mode_fallback(
        _link_mode_candidates("auto"),
        lambda m: ["uv", "pip", "sync", "--link-mode", m],
        budgets=Budgets(wall_clock_seconds=10.0, output_bytes=1024),
        env={},
    )
    assert failed.returncode == 1
    assert failed_mode == "clone"
    assert tried == ["clone"]

    # Unrelated or ambiguous install errors must be terminal without retrying every link mode.
    terminal_messages = [
        b"error: package foo-1.0 is not supported on this platform",
        b"error: wheel foo-1.0-cp311-win_amd64.whl is not a supported wheel on this platform",
        b"error: invalid value 'clone' for '--link-mode <LINK_MODE>'",
        b"error: failed to install wheel: permission denied (os error 13)",
        b"error: function not implemented while reading archive metadata",
        b"error: no solution found when resolving dependencies",
        b"error: hardlink mentioned in package README error description",
    ]
    for msg in terminal_messages:
        tried.clear()

        def fake_terminal(argv: list[str], _msg: bytes = msg, **_kwargs: Any) -> ProcessOutcome:
            tried.append(argv[argv.index("--link-mode") + 1])
            return ProcessOutcome(stdout=b"", stderr=_msg, returncode=1, duration_seconds=0.01)

        monkeypatch.setattr("cruxible_provider_runtime.backends.run_with_budget", fake_terminal)
        res, used_mode = _run_with_link_mode_fallback(
            _link_mode_candidates("auto"),
            lambda m: ["uv", "pip", "sync", "--link-mode", m],
            budgets=Budgets(wall_clock_seconds=10.0, output_bytes=1024),
            env={},
        )
        assert res.returncode == 1
        assert used_mode == "clone"
        assert tried == ["clone"], f"unexpected retry for stderr: {msg!r}"

    # Mode-specific link errors: too many links (EMLINK) applies to hardlink, not clone.
    assert not _is_link_mode_failure(b"error: Too many links (os error 31)", mode="clone")
    assert _is_link_mode_failure(b"error: Too many links (os error 31)", mode="hardlink")
    assert _is_link_mode_failure(
        b"error: Failed to clone files: Operation not supported (os error 45)", mode="clone"
    )
    assert _is_link_mode_failure(b"error: Invalid cross-device link (os error 18)", mode="hardlink")


def test_dependency_wheels_removed_by_default_and_retained_when_requested(
    wheel_repo: tuple[str, Path, DistributionPin, ResolvedSet, Path],
    tmp_path: Path,
) -> None:
    index_url, lock_path, pin, resolved, dep_wheel = wheel_repo
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    runtime_dir = tmp_path / "runtimes"

    deduped = tmp_path / "deduped"
    deduped.mkdir()
    UvSyncBuilder(
        python_executable=sys.executable,
        shared_runtime_dir=runtime_dir,
    ).build(
        MaterializationRequest(
            target=deduped,
            resolved=resolved,
            fetcher=fetcher,
            lock_path=lock_path,
            distribution=pin,
        )
    )
    assert not (deduped / "dependencies").exists()
    assert not (deduped / ".sync-requirements.txt").exists()
    assert (deduped / "artifact" / pin.filename).is_file()
    assert (
        json.loads((deduped / "resolution.json").read_text(encoding="utf-8")) == resolved.triples()
    )
    req_text = (deduped / "requirements.txt").read_text(encoding="utf-8")
    dep = resolved.distributions[0]
    assert req_text.strip() == f"{dep.name}=={dep.version} --hash={dep.artifact_id}"
    assert "file://" not in req_text

    deduped_seal = verify_execution_seal(deduped, shared_runtime_dir=runtime_dir)
    deduped_paths = {entry.path for entry in deduped_seal.files}
    assert not any(path.startswith("dependencies/") for path in deduped_paths)
    assert "resolution.json" in deduped_paths
    assert "requirements.txt" in deduped_paths
    # Default link_mode="clone" keeps st_nlink == 1 on every sealed file.
    for entry in deduped_seal.files:
        assert (deduped / entry.path).lstat().st_nlink == 1

    archived = tmp_path / "archived"
    archived.mkdir()
    UvSyncBuilder(
        python_executable=sys.executable,
        shared_runtime_dir=runtime_dir,
        retain_dependency_wheels=True,
    ).build(
        MaterializationRequest(
            target=archived,
            resolved=resolved,
            fetcher=fetcher,
            lock_path=lock_path,
            distribution=pin,
        )
    )
    retained_wheel = archived / "dependencies" / dep_wheel.name
    assert retained_wheel.read_bytes() == dep_wheel.read_bytes()
    archived_req = (archived / "requirements.txt").read_text(encoding="utf-8")
    assert archived_req == req_text
    assert "file://" not in archived_req
    assert ".staging-" not in archived_req
    archived_seal = verify_execution_seal(archived, shared_runtime_dir=runtime_dir)
    assert f"dependencies/{dep_wheel.name}" in {entry.path for entry in archived_seal.files}

    saved = _dir_logical_bytes(archived) - _dir_logical_bytes(deduped)
    assert saved >= dep_wheel.stat().st_size

    # Replay archived requirements.txt offline after MaterializationCache publication
    # (staging dir has been renamed to sha256-<digest>).
    cache = MaterializationCache(tmp_path / "archive-cache", shared_runtime_dir=runtime_dir)
    archive_builder = UvSyncBuilder(
        python_executable=sys.executable,
        shared_runtime_dir=runtime_dir,
        retain_dependency_wheels=True,
    )
    backend = LocalEnvBackend(cache, fetcher, archive_builder)
    digest = materialization_digest(resolved, distribution_sha256=pin.sha256)
    published = backend.materialize(digest, resolved, lock_path=lock_path, distribution=pin)
    published_req = (published / "requirements.txt").read_text(encoding="utf-8")
    assert "file://" not in published_req
    assert ".staging-" not in published_req

    replay_venv = tmp_path / "replay-venv"
    uv = shutil.which("uv")
    assert uv is not None
    mk = subprocess.run(
        [uv, "venv", "--no-config", "--python", sys.executable, str(replay_venv)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mk.returncode == 0, mk.stderr
    replay = subprocess.run(
        UvSyncBuilder.sync_argv(
            uv,
            replay_venv / "bin" / "python",
            published / "requirements.txt",
            find_links=published / "dependencies",
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert replay.returncode == 0, replay.stderr
    check_import = subprocess.run(
        [str(replay_venv / "bin" / "python"), "-c", "import sample_dep; assert sample_dep.OK"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_import.returncode == 0, check_import.stderr

    rmtree_readonly(runtime_dir)


def test_hardlink_mode_hardens_shared_files_and_refuses_mutable_hardlinks(
    wheel_repo: tuple[str, Path, DistributionPin, ResolvedSet, Path],
    tmp_path: Path,
) -> None:
    index_url, lock_path, pin, resolved, _dep_wheel = wheel_repo
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    runtime_dir = tmp_path / "runtimes"
    cache = MaterializationCache(
        tmp_path / "cache",
        shared_runtime_dir=runtime_dir,
        allow_readonly_hardlinks=True,
    )
    builder = UvSyncBuilder(
        python_executable=sys.executable,
        shared_runtime_dir=runtime_dir,
        link_mode="hardlink",
    )
    backend = LocalEnvBackend(cache, fetcher, builder)

    digest = materialization_digest(resolved, distribution_sha256=pin.sha256)
    env_path = backend.materialize(digest, resolved, lock_path=lock_path, distribution=pin)
    assert cache.verify(digest) == env_path
    seal = verify_execution_seal(
        env_path,
        shared_runtime_dir=runtime_dir,
        allow_readonly_hardlinks=True,
    )

    hardlinked = [
        env_path / entry.path
        for entry in seal.files
        if (env_path / entry.path).lstat().st_nlink > 1
    ]
    for path in hardlinked:
        assert stat.S_IMODE(path.lstat().st_mode) & 0o222 == 0

    if hardlinked:
        # Both verify_execution_seal and MaterializationCache default to strict st_nlink == 1.
        with pytest.raises(RefusalError, match="hard links"):
            verify_execution_seal(env_path, shared_runtime_dir=runtime_dir)
        default_cache = MaterializationCache(tmp_path / "cache", shared_runtime_dir=runtime_dir)
        with pytest.raises(RefusalError, match="hard links") as strict_exc:
            default_cache.verify(digest)
        assert strict_exc.value.code is RefusalCode.CACHE_INTEGRITY

    assert isinstance(seal, ExecutionSealV4)
    # A writable shared hardlink is ALWAYS refused, even with allow_readonly_hardlinks=True.
    outside = tmp_path / "mutable-shared.txt"
    outside.write_text("mutable", encoding="utf-8")
    os.chmod(outside, 0o644)
    linked = env_path / "mutable-link.txt"
    os.link(outside, linked)
    with pytest.raises(RefusalError, match="hard links"):
        write_execution_seal(
            env_path,
            resolved,
            root=pin,
            runtime=seal.runtime,
            shared_runtime_dir=runtime_dir,
            allow_readonly_hardlinks=True,
        )
    linked.unlink()
    with pytest.raises(RefusalError, match="hard links"):
        if hardlinked:
            os.chmod(hardlinked[0], 0o644)
            try:
                verify_execution_seal(
                    env_path,
                    shared_runtime_dir=runtime_dir,
                    allow_readonly_hardlinks=True,
                )
            finally:
                os.chmod(hardlinked[0], 0o444)
        else:
            # On filesystems where uv could not create hardlinks, synthesize one directly.
            os.link(outside, linked)
            try:
                write_execution_seal(
                    env_path,
                    resolved,
                    root=pin,
                    runtime=seal.runtime,
                    shared_runtime_dir=runtime_dir,
                    allow_readonly_hardlinks=True,
                )
            finally:
                linked.unlink()

    rmtree_readonly(runtime_dir)


def test_zero_dependency_build_succeeds_without_dependencies_dir(
    wheel_repo: tuple[str, Path, DistributionPin, ResolvedSet, Path],
    tmp_path: Path,
) -> None:
    index_url, lock_path, pin, resolved, _dep_wheel = wheel_repo
    empty_resolved = resolved.model_copy(update={"distributions": ()})
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(index_url,)), _FilesystemTransport())
    runtime_dir = tmp_path / "runtimes"
    env_dir = tmp_path / "empty-deps"
    env_dir.mkdir()
    UvSyncBuilder(python_executable=sys.executable, shared_runtime_dir=runtime_dir).build(
        MaterializationRequest(
            target=env_dir,
            resolved=empty_resolved,
            fetcher=fetcher,
            lock_path=lock_path,
            distribution=pin,
        )
    )
    assert not (env_dir / "dependencies").exists()
    assert not (env_dir / ".sync-requirements.txt").exists()
    assert (env_dir / "requirements.txt").read_text(encoding="utf-8") == "\n"
    verify_execution_seal(env_dir, shared_runtime_dir=runtime_dir)
    rmtree_readonly(runtime_dir)
