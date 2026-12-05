"""The two backend kinds.

One provider artifact, two backend kinds:

``local_env``
    The uv-locked package entrypoint, materialized into an isolated environment
    at bind time. Isolation here is *dependency* isolation, not a security
    boundary.

``container``
    A digest-pinned image. The image digest is authoritative for this backend
    and the build is **not** claimed bit-reproducible; what makes the image
    trustworthy is that its recorded provenance — provider artifact digest,
    materialization digest, base image digest, builder identity — must match the
    accepted Provider artifact, and the executor refuses it otherwise.

Both drivers are injected. Nothing here shells out to a container engine, and no
test in this repo requires one: the container path is covered at protocol level
against a fake driver.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .artifact import DistributionPin, ImageProvenance, ProviderArtifactPayload, artifact_digest
from .budget import ProcessOutcome, minimal_env, run_with_budget
from .cache import MaterializationCache
from .canonical import canonical_json
from .digests import materialization_digest
from .errors import RefusalCode, RefusalError, refuse
from .index import ArtifactFetcher
from .protocol import Budgets
from .resolution import ResolvedSet
from .runtime_store import (
    EXECUTION_SEAL_FILENAME,
    SEAL_TAG_V3,
    SEAL_TAG_V4,
    ExecutionSealV2,
    ExecutionSealV3,
    ExecutionSealV4,
    SealFileEntry,
    SealLinkEntry,
    SharedRuntimePin,
    SharedRuntimeRecord,
    ensure_shared_runtime,
    file_sha256,
    iter_tree_entries,
    parse_execution_seal,
    resolve_sealed_runtime_root,
    scan_environment_tree,
    verify_shared_runtime_dir,
    verify_v2_seal_entries,
)

UvLinkMode = Literal["clone", "hardlink", "copy"]
LinkMode = Literal["clone", "auto", "hardlink", "copy"]

_VALID_LINK_MODES: frozenset[str] = frozenset({"clone", "auto", "hardlink", "copy"})
_HASH_FAILURE_TOKENS: tuple[str, ...] = (
    "mismatch",
    "do not match",
    "did not match",
    "required hashes",
    "--require-hashes",
    "in the hashes",
)
_TERMINAL_INSTALL_RE = re.compile(
    r"not (?:a )?supported(?: wheel)? on this platform"
    r"|no solution found"
    r"|invalid value .*--link-mode"
)
_CLONE_FAILURE_RE = re.compile(
    r"failed to (?:clone|reflink)\b"
    r"|\b(?:clonefile|ficlone|reflink)\b.{0,80}"
    r"(?:not supported|unsupported|failed|os error (?:18|22|38|45|95)"
    r"|enotsup|eopnotsupp|exdev|enosys|einval)"
    r"|\bclone(?:d|ing)?\b.{0,80}"
    r"(?:operation not supported|cross-device link|os error (?:18|38|45|95)"
    r"|enotsup|eopnotsupp|exdev|enosys)"
    r"|\b(?:invalid )?cross-device link\b"
)
_HARDLINK_FAILURE_RE = re.compile(
    r"failed to (?:hard[- ]?link|link)\b"
    r"|\bhard[- ]?link(?:ing)?\b.{0,80}"
    r"(?:not supported|unsupported|failed|cross-device|too many links|"
    r"os error (?:18|31|38|45|95)|exdev|emlink|enotsup|eopnotsupp|enosys)"
    r"|\b(?:invalid )?cross-device link\b"
    r"|\btoo many links\b"
)


def _link_mode_candidates(link_mode: LinkMode) -> tuple[UvLinkMode, ...]:
    if link_mode == "clone":
        return ("clone", "copy")
    if link_mode == "auto":
        return ("clone", "hardlink", "copy")
    if link_mode == "hardlink":
        return ("hardlink", "copy")
    return ("copy",)


def _is_link_mode_failure(stderr: bytes, *, mode: UvLinkMode | None = None) -> bool:
    """Return True only when ``stderr`` reports a filesystem link-operation failure."""

    text = stderr.decode("utf-8", "replace").lower()
    if "hash" in text and any(token in text for token in _HASH_FAILURE_TOKENS):
        return False
    if _TERMINAL_INSTALL_RE.search(text):
        return False
    if mode == "clone":
        return _CLONE_FAILURE_RE.search(text) is not None
    if mode == "hardlink":
        return _HARDLINK_FAILURE_RE.search(text) is not None
    if mode == "copy":
        return False
    return (
        _CLONE_FAILURE_RE.search(text) is not None or _HARDLINK_FAILURE_RE.search(text) is not None
    )


def _run_with_link_mode_fallback(
    candidates: tuple[UvLinkMode, ...],
    build_argv: Callable[[UvLinkMode], list[str]],
    *,
    budgets: Budgets,
    env: Mapping[str, str],
) -> tuple[ProcessOutcome, UvLinkMode]:
    last_outcome: ProcessOutcome | None = None
    last_mode: UvLinkMode = candidates[-1]
    for index, mode in enumerate(candidates):
        outcome = run_with_budget(
            build_argv(mode),
            stdin_bytes=b"",
            budgets=budgets,
            env=env,
        )
        last_outcome = outcome
        last_mode = mode
        if outcome.returncode == 0:
            return outcome, mode
        if index + 1 < len(candidates) and _is_link_mode_failure(outcome.stderr, mode=mode):
            continue
        return outcome, mode
    assert last_outcome is not None
    return last_outcome, last_mode


def _harden_hardlinked_files(venv_path: Path) -> bool:
    """Remove write bits on any regular file under ``venv_path`` with ``st_nlink > 1``."""

    saw_hardlinks = False
    for entry in iter_tree_entries(venv_path):
        st = entry.lstat()
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            saw_hardlinks = True
            if st.st_mode & 0o222:
                os.chmod(entry, stat.S_IMODE(st.st_mode) & ~0o222)
    return saw_hardlinks


__all__ = [
    "CHILD_MODULE",
    "ContainerBackend",
    "ContainerDriver",
    "EnvironmentBuilder",
    "ExecutionSealV2",
    "ExecutionSealV3",
    "ExecutionSealV4",
    "LinkMode",
    "LocalEnvBackend",
    "MaterializationRequest",
    "SharedRuntimePin",
    "SharedRuntimeRecord",
    "UvLinkMode",
    "UvSyncBuilder",
    "ensure_shared_runtime",
    "find_site_packages",
    "installed_distributions",
    "verify_environment",
    "verify_execution_seal",
    "write_execution_seal",
]


def write_execution_seal(
    env_path: Path,
    resolved: ResolvedSet,
    *,
    root: DistributionPin,
    runtime: SharedRuntimePin | None = None,
    shared_runtime_dir: Path | None = None,
    allow_readonly_hardlinks: bool = False,
) -> Path:
    """Inventory an installation for verification when it is prepared.

    V3 commits regular files and internal relative links with no external
    symlinks. V4 additionally pins a single external symlink (``runtime``) to a
    content-addressed read-only Python runtime directory whose interpreter and
    ``libpython`` shared libraries are verified by exact SHA-256 digest.
    """
    env_root = env_path.resolve(strict=True)
    seal = env_root / EXECUTION_SEAL_FILENAME
    resolved_interpreter: Path | None = None
    if runtime is not None:
        runtime_root, resolved_interpreter = resolve_sealed_runtime_root(env_root, runtime)
        verify_shared_runtime_dir(
            runtime_root,
            runtime,
            shared_runtime_dir=shared_runtime_dir,
        )
    observed_files, observed_links = scan_environment_tree(
        env_root,
        runtime=runtime,
        resolved_runtime_interpreter=resolved_interpreter,
        allow_readonly_hardlinks=allow_readonly_hardlinks,
    )
    files = tuple(
        SealFileEntry(path=rel, sha256=file_sha256(env_root / rel)) for rel in observed_files
    )
    links = tuple(
        SealLinkEntry(path=rel, target=target)
        for rel, target in sorted(observed_links.items(), key=lambda item: item[0].encode("utf-8"))
    )
    lock_sha = file_sha256(env_root / "uv.lock")
    mat_digest = materialization_digest(resolved, distribution_sha256=root.sha256)
    installed = installed_distributions(find_site_packages(env_root))
    document: ExecutionSealV3 | ExecutionSealV4
    if runtime is None:
        document = ExecutionSealV3(
            tag=SEAL_TAG_V3,
            materialization_digest=mat_digest,
            lock_sha256=lock_sha,
            installed_distributions=installed,
            files=files,
            links=links,
        )
    else:
        document = ExecutionSealV4(
            tag=SEAL_TAG_V4,
            materialization_digest=mat_digest,
            lock_sha256=lock_sha,
            installed_distributions=installed,
            files=files,
            links=links,
            runtime=runtime,
        )
    seal.write_bytes(canonical_json(document.model_dump(mode="json")))
    return seal


def verify_execution_seal(
    env_path: Path,
    *,
    expected_materialization_digest: str | None = None,
    expected_lock_sha256: str | None = None,
    shared_runtime_dir: Path | None = None,
    interpreter_path: Path | None = None,
    allow_readonly_hardlinks: bool = False,
) -> ExecutionSealV2 | ExecutionSealV3 | ExecutionSealV4:
    """Verify ``execution-seal.json`` (v2, v3, or v4), including any pinned shared runtime."""

    try:
        env_root = env_path.resolve(strict=True)
    except OSError as exc:
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            f"materialized environment {env_path} cannot be resolved",
            env_path=str(env_path),
        ) from exc

    seal = parse_execution_seal(env_root / EXECUTION_SEAL_FILENAME)
    if (
        expected_materialization_digest is not None
        and seal.materialization_digest != expected_materialization_digest
    ):
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            "execution seal materialization digest differs from expected pin",
            expected=expected_materialization_digest,
            actual=seal.materialization_digest,
        )
    if expected_lock_sha256 is not None and seal.lock_sha256 != expected_lock_sha256:
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            "execution seal lock digest differs from expected pin",
            expected=expected_lock_sha256,
            actual=seal.lock_sha256,
        )

    runtime_pin: SharedRuntimePin | None = None
    resolved_interpreter: Path | None = None
    if isinstance(seal, ExecutionSealV4):
        runtime_pin = seal.runtime
        runtime_root, resolved_interpreter = resolve_sealed_runtime_root(env_root, runtime_pin)
        verify_shared_runtime_dir(
            runtime_root,
            runtime_pin,
            shared_runtime_dir=shared_runtime_dir,
        )

    observed_files, observed_links = scan_environment_tree(
        env_root,
        runtime=runtime_pin,
        resolved_runtime_interpreter=resolved_interpreter,
        allow_readonly_hardlinks=allow_readonly_hardlinks,
    )
    declared_files = {item.path: item.sha256 for item in seal.files}
    if isinstance(seal, ExecutionSealV2):
        verify_v2_seal_entries(
            env_root,
            seal,
            set(observed_files),
            observed_links,
            check_digests=True,
            code=RefusalCode.ENVIRONMENT_DIVERGENCE,
        )
        lock_file = env_root / "uv.lock"
        if (
            not lock_file.is_file()
            or lock_file.is_symlink()
            or (file_sha256(lock_file) != seal.lock_sha256)
        ):
            raise refuse(
                RefusalCode.ENVIRONMENT_DIVERGENCE,
                "uv.lock digest does not match execution seal",
                env_path=str(env_root),
            )
    else:
        if observed_files != [item.path for item in seal.files] or observed_links != {
            item.path: item.target for item in seal.links
        }:
            raise refuse(
                RefusalCode.ENVIRONMENT_DIVERGENCE,
                "installation inventory coverage differs from environment",
                env_path=str(env_root),
            )
        if declared_files.get("uv.lock") != seal.lock_sha256:
            raise refuse(
                RefusalCode.ENVIRONMENT_DIVERGENCE,
                "uv.lock digest does not match execution seal",
                env_path=str(env_root),
            )
        for item in seal.files:
            actual_sha = file_sha256(env_root / item.path)
            if actual_sha != item.sha256:
                raise refuse(
                    RefusalCode.ENVIRONMENT_DIVERGENCE,
                    "installation file digest does not reproduce",
                    path=item.path,
                    expected=item.sha256,
                    actual=actual_sha,
                )

    if installed_distributions(find_site_packages(env_root)) != seal.installed_distributions:
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            "installed distributions differ from execution seal",
            env_path=str(env_root),
        )

    if interpreter_path is not None:
        try:
            rel_interp = interpreter_path.relative_to(env_path).as_posix()
        except ValueError:
            try:
                rel_interp = (
                    interpreter_path.parent.resolve(strict=True)
                    .joinpath(interpreter_path.name)
                    .relative_to(env_root)
                    .as_posix()
                )
            except (OSError, ValueError) as exc:
                raise refuse(
                    RefusalCode.ENVIRONMENT_DIVERGENCE,
                    "interpreter path escapes the environment",
                    interpreter=str(interpreter_path),
                ) from exc
        if isinstance(seal, ExecutionSealV4):
            if rel_interp != seal.runtime.link_path and rel_interp not in observed_links:
                raise refuse(
                    RefusalCode.ENVIRONMENT_DIVERGENCE,
                    "interpreter is absent from the sealed runtime inventory",
                    interpreter=rel_interp,
                )
            try:
                if (env_root / rel_interp).resolve(strict=True) != resolved_interpreter:
                    raise refuse(
                        RefusalCode.ENVIRONMENT_DIVERGENCE,
                        "interpreter does not resolve to the sealed shared runtime",
                        interpreter=rel_interp,
                    )
            except OSError as exc:
                raise refuse(
                    RefusalCode.ENVIRONMENT_DIVERGENCE,
                    "interpreter target is missing",
                    interpreter=rel_interp,
                ) from exc
        elif rel_interp not in declared_files and rel_interp not in observed_links:
            raise refuse(
                RefusalCode.ENVIRONMENT_DIVERGENCE,
                "interpreter is absent from the file inventory",
                interpreter=rel_interp,
            )

    return seal


CHILD_MODULE = "cruxible_provider_runtime.child"


@dataclass(frozen=True)
class MaterializationRequest:
    """Everything a builder needs to populate one staging directory.

    ``project_dir`` and ``lock_path`` come from the bind, not from the builder's
    constructor. A builder holding its own idea of which project to sync can
    materialize a tree that has nothing to do with the lock the bind verified,
    and then seal it under that lock's digest.

    ``distribution`` is the accepted artifact's root pin. It travels with the
    request for the same reason: the sha256 that feeds the implementation digest
    is a fact the *bind* established, and a builder that fetched the root from
    anywhere else would be installing something the digest does not describe.
    """

    target: Path
    resolved: ResolvedSet
    fetcher: ArtifactFetcher
    project_dir: Path | None = None
    lock_path: Path | None = None
    distribution: DistributionPin | None = None
    shared_runtime_dir: Path | None = None


@runtime_checkable
class EnvironmentBuilder(Protocol):
    """Populates a staging directory with a materialized provider environment.

    A builder MUST verify its own output against ``request.resolved`` before
    returning. The cache seals whatever the builder leaves behind, so a builder
    that returns without checking has sealed an unverified tree under a verified
    digest — which is the one thing the whole pinning apparatus exists to
    prevent.
    """

    def build(self, request: MaterializationRequest) -> None: ...

    def interpreter(self, env_path: Path) -> Path: ...

    def child_env(self, env_path: Path) -> Mapping[str, str]: ...


def installed_distributions(site_packages: Path) -> dict[str, str]:
    """Read ``name -> version`` from the ``.dist-info`` directories in a tree."""

    installed: dict[str, str] = {}
    for entry in sorted(site_packages.glob("*.dist-info")):
        stem = entry.name.removesuffix(".dist-info")
        name, _, version = stem.rpartition("-")
        if not name:
            continue
        installed[canonicalize_name(name)] = version
    return installed


def find_site_packages(env_path: Path) -> Path:
    """Locate the ``site-packages`` of a materialized virtual environment."""

    candidates = sorted(env_path.glob(".venv/lib/python*/site-packages"))
    if not candidates:
        candidates = sorted(env_path.glob(".venv/Lib/site-packages"))
    if not candidates:
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            f"materialized environment at {env_path} contains no site-packages",
            env_path=str(env_path),
        )
    return candidates[0]


def _same_version(installed: str, expected: str) -> bool:
    """Whether two version strings name the same release under PEP 440.

    The two sides come from different places and normalise differently: a
    manifest is written by a person and may say ``1.0``, while the ``.dist-info``
    a build backend produced says ``1.0.0``. Those are one version, and refusing
    the environment over the spelling would report divergence where there is
    none — which is the expensive kind of false alarm, because the answer to it
    is to stop believing the check.

    An unparseable version on either side falls back to an exact comparison
    rather than being waved through: a version nobody can parse is not a version
    this can vouch for.
    """

    if installed == expected:
        return True
    try:
        return Version(installed) == Version(expected)
    except InvalidVersion:
        return False


def verify_environment(
    env_path: Path, resolved: ResolvedSet, *, root: DistributionPin | None = None
) -> None:
    """Refuse unless the materialized tree matches the resolution it claims.

    Compares the installed ``(name, version)`` set against the resolution's
    registry entries, plus the root distribution when one was pinned. The root
    is checked separately because it is not a resolved entry: the resolution
    covers the closure, and the accepted artifact pins the root. A tree missing
    it is a dependency-only environment sealed under a digest that names a
    provider, which is precisely the failure this argument exists to catch.
    Local sources admitted under the dev-only escape hatch are exempt, because
    they have no pinned version to compare against.

    Known limit, stated rather than papered over: ``.dist-info`` records a name
    and a version, not the sha256 of the artifact the file came from. This check
    therefore catches "this tree is not that resolution" at name-and-version
    granularity. The artifact-hash guarantee comes from the installer being
    given hash-pinned requirements and from the root being hash-verified before
    it is installed — see :class:`UvSyncBuilder` — and this is the independent
    check that the installer did what it was told.
    """

    installed = installed_distributions(find_site_packages(env_path))
    expected = {
        canonicalize_name(entry.name): entry.version
        for entry in resolved.distributions
        if not entry.is_local_source
    }
    if root is not None:
        expected[canonicalize_name(root.name)] = root.version
    missing = sorted(name for name in expected if name not in installed)
    mismatched = sorted(
        name
        for name, version in expected.items()
        if name in installed and not _same_version(installed[name], version)
    )
    if missing or mismatched:
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            "the materialized environment does not match the resolution it was built from",
            env_path=str(env_path),
            missing=missing,
            mismatched={
                name: {"expected": expected[name], "installed": installed[name]}
                for name in mismatched
            },
        )


class UvSyncBuilder:
    """Build from the resolved, hash-checked wheel closure.

    Repository and transferred local packages share the resolver, fetcher,
    environment verification and seals. Installing uses no source checkout,
    editable dependency, build hook or second dependency resolution. Every
    dependency and the root distribution are fetched and checked before uv
    installs them with indexes disabled.
    """

    def __init__(
        self,
        uv_executable: str = "uv",
        *,
        python_executable: str | None = None,
        shared_runtime_dir: Path | None = None,
        retain_dependency_wheels: bool = False,
        link_mode: LinkMode = "clone",
    ) -> None:
        if link_mode not in _VALID_LINK_MODES:
            raise ValueError(
                f"link_mode must be one of {sorted(_VALID_LINK_MODES)}, got {link_mode!r}"
            )
        self._uv = uv_executable
        self._python = python_executable
        self._shared_runtime_dir = shared_runtime_dir
        self._retain_dependency_wheels = retain_dependency_wheels
        self._link_mode: LinkMode = link_mode

    @property
    def shared_runtime_dir(self) -> Path | None:
        return self._shared_runtime_dir

    # -- argument construction (pure, and therefore testable) ---------------

    @staticmethod
    def sync_argv(
        uv: str,
        interpreter: Path,
        requirements: Path,
        *,
        link_mode: UvLinkMode = "clone",
        find_links: Path | None = None,
    ) -> list[str]:
        return [
            uv,
            "pip",
            "sync",
            "--require-hashes",
            "--no-index",
            *(["--find-links", str(find_links)] if find_links is not None else []),
            "--no-config",
            "--link-mode",
            link_mode,
            "--python",
            str(interpreter),
            str(requirements),
        ]

    @staticmethod
    def install_root_argv(
        uv: str,
        interpreter: Path,
        artifact: Path,
        *,
        link_mode: UvLinkMode = "clone",
    ) -> list[str]:
        """Install the fetched root artifact and nothing else.

        ``--no-deps`` because the closure is already installed and pinned;
        ``--no-index`` because this install must not be able to reach a registry
        at all - the bytes on disk have already been hash-checked against the
        accepted pin, and anything an index could contribute here would be
        unpinned by construction.
        """

        return [
            uv,
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            "--no-config",
            "--link-mode",
            link_mode,
            "--python",
            str(interpreter),
            str(artifact),
        ]

    # -- the build ---------------------------------------------------------

    def build(self, request: MaterializationRequest) -> None:
        if request.fetcher.config.air_gapped:
            raise refuse(
                RefusalCode.AIR_GAPPED_CACHE_MISS,
                "air-gapped mode is cache-only; refusing to materialize a new environment",
                materialization=request.resolved.marker_environment.id,
            )
        if request.lock_path is None:
            raise refuse(
                RefusalCode.LOCK_MISMATCH,
                "a uv-synced environment needs the lock the bind verified",
            )
        if request.distribution is None:
            raise refuse(
                RefusalCode.UNRESOLVABLE_SOURCE,
                "a uv-synced environment needs the root distribution the accepted "
                "artifact pinned; there is no other way to install the provider itself",
                root=request.resolved.root_name,
            )
        executable = shutil.which(self._uv)
        if executable is None:
            raise refuse(
                RefusalCode.NETWORK_DISABLED,
                f"{self._uv!r} is not on the path; cannot materialize a local environment",
            )

        target = request.target
        pin = request.distribution
        shutil.copyfile(request.lock_path, target / "uv.lock")
        (target / "resolution.json").write_bytes(canonical_json(request.resolved.triples()))
        requirements = target / "requirements.txt"
        budgets = Budgets(wall_clock_seconds=900.0, output_bytes=4_000_000)
        env = minimal_env({"UV_NO_CONFIG": "1"})

        # Fetched before anything is built. The fetcher refuses an unpinned
        # index, a redirect, and a hash mismatch, so reaching the next line means
        # the bytes on disk are the ones the accepted artifact names — and the
        # sealed tree keeps them, so what was installed stays inspectable.
        artifact = target / "artifact" / pin.filename
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(request.fetcher.fetch_url(pin.url, pin.sha256, pin.name))

        deps_dir = target / "dependencies"
        requirements_lines: list[str] = []
        for dependency in request.resolved.distributions:
            if (
                dependency.kind != "wheel"
                or not dependency.filename
                or Path(dependency.filename).name != dependency.filename
            ):
                raise refuse(
                    RefusalCode.UNRESOLVABLE_SOURCE,
                    "local execution requires exact dependency wheels",
                    package=dependency.name,
                )
            destination = deps_dir / dependency.filename
            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(request.fetcher.fetch(dependency))
            requirements_lines.append(
                f"{dependency.name}=={dependency.version} --hash={dependency.artifact_id}"
            )
        # Keep requirements.txt portable (no ephemeral staging file:// URIs) in
        # both retain_dependency_wheels modes; offline sync locates wheels via
        # --find-links against dependencies/.
        requirements.write_text("\n".join(requirements_lines) + "\n", encoding="utf-8")

        candidates = _link_mode_candidates(self._link_mode)
        find_links = deps_dir if deps_dir.is_dir() else None
        try:
            created = run_with_budget(
                [
                    executable,
                    "venv",
                    "--no-config",
                    *(["--python", self._python] if self._python is not None else []),
                    str(target / ".venv"),
                ],
                stdin_bytes=b"",
                budgets=budgets,
                env=env,
            )
            if created.returncode != 0:
                raise refuse(
                    RefusalCode.ENVIRONMENT_DIVERGENCE,
                    "could not create the isolated environment",
                    returncode=created.returncode,
                    stderr=created.stderr.decode("utf-8", "replace")[-2000:],
                )

            synced, _sync_mode = _run_with_link_mode_fallback(
                candidates,
                lambda mode: self.sync_argv(
                    executable,
                    self.interpreter(target),
                    requirements,
                    link_mode=mode,
                    find_links=find_links,
                ),
                budgets=budgets,
                env=env,
            )
            if synced.returncode != 0:
                raise refuse(
                    RefusalCode.ARTIFACT_HASH_MISMATCH,
                    "uv pip sync --require-hashes refused the exported requirements",
                    returncode=synced.returncode,
                    stderr=synced.stderr.decode("utf-8", "replace")[-2000:],
                )
        finally:
            if not self._retain_dependency_wheels and deps_dir.exists():
                shutil.rmtree(deps_dir)

        installed, _install_mode = _run_with_link_mode_fallback(
            candidates,
            lambda mode: self.install_root_argv(
                executable,
                self.interpreter(target),
                artifact,
                link_mode=mode,
            ),
            budgets=budgets,
            env=env,
        )
        if installed.returncode != 0:
            raise refuse(
                RefusalCode.ENVIRONMENT_DIVERGENCE,
                f"the pinned root distribution {pin.name!r} could not be installed",
                returncode=installed.returncode,
                artifact=pin.filename,
                stderr=installed.stderr.decode("utf-8", "replace")[-2000:],
            )

        allow_readonly_hardlinks = (
            _harden_hardlinked_files(target / ".venv")
            if self._link_mode in ("auto", "hardlink")
            else False
        )

        # Nothing seals unchecked.
        verify_environment(target, request.resolved, root=pin)
        # Pin the interpreter inside the sealed closure: either in a shared
        # content-addressed read-only daemon runtime directory (seal v4) or by
        # copying it alongside libpython inside the environment (seal v3).
        interpreter = self.interpreter(target)
        executable_source = interpreter.resolve(strict=True)
        resolved_target = target.resolve(strict=True)
        shared_runtime_dir = (
            self._shared_runtime_dir
            if self._shared_runtime_dir is not None
            else request.shared_runtime_dir
        )
        runtime_pin: SharedRuntimePin | None = None
        if not executable_source.is_relative_to(resolved_target):
            shared_result: tuple[Path, SharedRuntimeRecord] | None = None
            if shared_runtime_dir is not None:
                try:
                    shared_result = ensure_shared_runtime(executable_source, shared_runtime_dir)
                except RefusalError as exc:
                    if exc.refusal.detail.get("reason") != "unsupported_runtime_layout":
                        raise
            if shared_result is not None:
                runtime_root, record = shared_result
                runtime_interpreter = (runtime_root / record.interpreter).resolve(strict=True)
                relative_target = Path(
                    os.path.relpath(runtime_interpreter, interpreter.parent.resolve(strict=True))
                ).as_posix()
                interpreter.unlink()
                interpreter.symlink_to(relative_target)
                runtime_pin = record.pin_for(
                    link_path=interpreter.relative_to(target).as_posix(),
                    target=relative_target,
                )
            else:
                interpreter.unlink()
                shutil.copy2(executable_source, interpreter)
                # Standalone Python distributions locate libpython relative to the
                # executable. Retain that library alongside the copied interpreter.
                for library in (executable_source.parent.parent / "lib").glob("libpython*"):
                    if library.is_file():
                        destination = interpreter.parent.parent / "lib" / library.name
                        destination.parent.mkdir(exist_ok=True)
                        shutil.copy2(library.resolve(), destination)
        for alias in sorted(interpreter.parent.glob("python*")):
            if alias == interpreter or not alias.is_symlink():
                continue
            if os.readlink(alias) == interpreter.name:
                continue
            if not alias.resolve(strict=True).is_relative_to(resolved_target):
                alias.unlink()
                alias.symlink_to(interpreter.name)
        write_execution_seal(
            target,
            request.resolved,
            root=pin,
            runtime=runtime_pin,
            shared_runtime_dir=shared_runtime_dir,
            allow_readonly_hardlinks=allow_readonly_hardlinks,
        )

    def interpreter(self, env_path: Path) -> Path:
        return env_path / ".venv" / "bin" / "python"

    def child_env(self, env_path: Path) -> Mapping[str, str]:
        # Nothing is injected on the path, and that is now a claim rather than an
        # oversight: the provider distribution is installed into this
        # environment's own site-packages from the pinned artifact, and the
        # runtime arrives as its ordinary dependency. An environment that needed
        # a source path injected here would be one where the provider was never
        # installed.
        del env_path
        return minimal_env()


@runtime_checkable
class ContainerDriver(Protocol):
    """The container-engine seam. No engine is invoked by this repo's tests.

    Contract for ``run``: ``argv`` is the complete command the provider process
    runs under — it displaces the image's ``CMD``, never adds to it. An image
    whose ``ENTRYPOINT`` invoked the child harness itself would therefore run it
    twice, with the inner process reading an already-consumed stdin.

    Provider images satisfy that by putting
    :mod:`cruxible_provider_runtime.container_entry` in ``ENTRYPOINT`` and the
    harness in ``CMD``. The shim runs nothing of its own: it consumes its own
    leading flags — the memory-backed secret delivery, which is the one thing a
    container cannot inherit — and ``execv``s the rest, so ``argv`` still decides
    what runs. A driver arranging a secret channel prepends the shim's flags to
    ``argv``; one that does not passes ``argv`` alone and gets exactly the
    process an image without the shim would have started.

    **A driver that delivers a secret owes the shim a mount private to the
    run.** The shim verifies that the delivery is memory-backed and refuses when
    it cannot, but memory-backed is not private: a ``/dev/shm`` shared through
    ``--ipc=host`` or a shared IPC namespace passes the check while another
    container reads the bundle out of it, and ``/dev`` (devtmpfs) passes it too.
    The check is a necessary condition, not a sufficient one. The delivery must
    be on a tmpfs mounted for this container alone, in a directory nothing else
    can write to, and the run context's descriptor number must come from
    :func:`~cruxible_provider_runtime.container_entry.container_secret_channel`
    rather than a literal.
    """

    def inspect(self, image_digest: str) -> ImageProvenance: ...

    def run(
        self,
        image_digest: str,
        *,
        argv: Sequence[str],
        stdin_bytes: bytes,
        budgets: Budgets,
        pass_fds: Sequence[int],
    ) -> ProcessOutcome: ...


class LocalEnvBackend:
    """Materialize-then-invoke against a locally isolated environment."""

    kind = "local_env"

    def __init__(
        self,
        cache: MaterializationCache,
        fetcher: ArtifactFetcher,
        builder: EnvironmentBuilder,
    ) -> None:
        self._cache = cache
        self._fetcher = fetcher
        self._builder = builder

    @property
    def shared_runtime_dir(self) -> Path | None:
        return self._cache.shared_runtime_dir

    def materialize(
        self,
        materialization_digest: str,
        resolved: ResolvedSet,
        *,
        project_dir: Path | None = None,
        lock_path: Path | None = None,
        distribution: DistributionPin | None = None,
    ) -> Path:
        def _build(target: Path) -> None:
            self._builder.build(
                MaterializationRequest(
                    target=target,
                    resolved=resolved,
                    fetcher=self._fetcher,
                    project_dir=project_dir,
                    lock_path=lock_path,
                    distribution=distribution,
                    shared_runtime_dir=self._cache.shared_runtime_dir,
                )
            )

        return self._cache.get_or_materialize(materialization_digest, _build)

    def invoke(
        self,
        env_path: Path,
        *,
        entrypoint: str,
        stdin_bytes: bytes,
        budgets: Budgets,
        pass_fds: Sequence[int] = (),
    ) -> ProcessOutcome:
        interpreter = self._builder.interpreter(env_path)
        if not interpreter.exists():
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                f"materialized environment at {env_path} has no interpreter",
                env_path=str(env_path),
                interpreter=str(interpreter),
            )
        return run_with_budget(
            [str(interpreter), "-m", CHILD_MODULE, "--entrypoint", entrypoint],
            stdin_bytes=stdin_bytes,
            budgets=budgets,
            pass_fds=pass_fds,
            env=self._builder.child_env(env_path),
        )


class ContainerBackend:
    """Invoke a digest-pinned image after checking its recorded provenance."""

    kind = "container"

    def __init__(self, driver: ContainerDriver) -> None:
        self._driver = driver

    def verify_image(self, payload: ProviderArtifactPayload) -> ImageProvenance:
        if payload.container is None:
            raise refuse(
                RefusalCode.UNSUPPORTED_BACKEND,
                f"provider {payload.provider_id!r} carries no container pin",
                provider_id=payload.provider_id,
            )
        recorded = self._driver.inspect(payload.container.image_digest)
        expected_artifact = artifact_digest(payload)
        mismatches: dict[str, dict[str, str]] = {}
        if recorded.provider_artifact_digest != expected_artifact:
            mismatches["provider_artifact_digest"] = {
                "image": recorded.provider_artifact_digest,
                "accepted": expected_artifact,
            }
        expected = payload.container.provenance
        for name in ("materialization_digest", "base_image_digest", "builder_identity"):
            if getattr(recorded, name) != getattr(expected, name):
                mismatches[name] = {
                    "image": str(getattr(recorded, name)),
                    "accepted": str(getattr(expected, name)),
                }
        if mismatches:
            raise refuse(
                RefusalCode.IMAGE_PROVENANCE_MISMATCH,
                "container image provenance does not match the accepted Provider artifact",
                provider_id=payload.provider_id,
                image_digest=payload.container.image_digest,
                mismatches=mismatches,
            )
        return recorded

    def invoke(
        self,
        image_digest: str,
        *,
        entrypoint: str,
        stdin_bytes: bytes,
        budgets: Budgets,
        pass_fds: Sequence[int] = (),
    ) -> ProcessOutcome:
        """Run the harness in the image. ``pass_fds`` is still the *host's*.

        A descriptor cannot cross the container boundary, so a container run's
        secret channel is the driver's to arrange: the shim's delivery flags in
        front of ``argv``, on a mount private to the run, and the run context's
        descriptor number from
        :func:`~cruxible_provider_runtime.container_entry.container_secret_channel`.
        Until a driver does that, this forwards the host numbers it was given
        and a container child finds nothing on them — which fails closed, and is
        the seam to read before either side changes.
        """

        return self._driver.run(
            image_digest,
            argv=["python", "-m", CHILD_MODULE, "--entrypoint", entrypoint],
            stdin_bytes=stdin_bytes,
            budgets=budgets,
            pass_fds=pass_fds,
        )
