"""The materialization cache.

Rules the contract fixes:

* keyed by materialization digest;
* a sealed marker file carries the digest of the materialized tree and is
  re-verified before **every** bind — a directory name is never trusted;
* the cache root is user-owned ``0700``; wrong permissions refuse;
* no shared multi-user cache;
* materialize into a temp dir and atomically rename, under a per-digest lock;
* any verification failure refuses and rebuilds — it never falls back.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from .canonical import SHA256_RE
from .errors import RefusalCode, RefusalError, refuse
from .runtime_store import (
    EXECUTION_SEAL_FILENAME,
    atomic_replace_dir,
    ensure_private_dir,
    read_regular_single_link_file,
    rmtree_readonly,
    verify_execution_seal_links_and_runtime,
)

_NON_CORRUPTION_REASONS = frozenset({"unsupported_seal_format", "missing_shared_runtime_dir"})


def _is_non_corruption_refusal(exc: RefusalError) -> bool:
    return (
        exc.code is RefusalCode.CACHE_PERMISSIONS
        or exc.refusal.detail.get("reason") in _NON_CORRUPTION_REASONS
    )


__all__ = ["SEAL_FILENAME", "MaterializationCache", "tree_digest"]

SEAL_FILENAME = ".cruxible-seal.json"
SEAL_VERSION = 1

EnvironmentBuilder = Callable[[Path], None]
"""Populates a fresh directory with a materialized environment."""


def _hash_regular_entry(path: Path) -> tuple[str, str]:
    """Open ``path`` non-blocking without following symlinks and hash its bytes."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise refuse(
            RefusalCode.CACHE_INTEGRITY,
            f"cache entry file {path} is unreadable",
            path=str(path),
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                f"cache entry {path} is a special file, not a regular file",
                path=str(path),
            )
        mode = "x" if st.st_mode & stat.S_IXUSR else "-"
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        return mode, digest
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)


def tree_digest(root: Path) -> str:
    """A content digest over a directory tree.

    Covers every regular file's path, executable bit, and content (opened with
    ``O_NOFOLLOW | O_NONBLOCK`` so FIFOs or special files refuse instead of
    blocking), plus symlink targets. The seal file itself is excluded, since
    it carries this value.
    """

    entries: list[tuple[str, str, str]] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative == SEAL_FILENAME:
            continue
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            entries.append((relative, "link", os.readlink(path)))
            continue
        if stat.S_ISDIR(st.st_mode):
            entries.append((relative, "dir", ""))
            continue
        if not stat.S_ISREG(st.st_mode):
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                f"cache entry {path} is a special file, not a regular file",
                path=str(path),
            )
        mode, digest = _hash_regular_entry(path)
        entries.append((relative, f"file:{mode}", digest))
    hasher = hashlib.sha256()
    for relative, kind, value in entries:
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(kind.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(value.encode("utf-8"))
        hasher.update(b"\n")
    return f"sha256:{hasher.hexdigest()}"


def _digest_dirname(materialization_digest: str) -> str:
    if not SHA256_RE.match(materialization_digest):
        raise refuse(
            RefusalCode.CACHE_INTEGRITY,
            f"materialization digest {materialization_digest!r} is not sha256:<hex>",
            digest=materialization_digest,
        )
    return materialization_digest.replace(":", "-")


class MaterializationCache:
    """A single-user cache of materialized provider environments."""

    def __init__(
        self,
        root: Path,
        *,
        shared_runtime_dir: Path | None = None,
        allow_readonly_hardlinks: bool = False,
    ) -> None:
        self._root = root
        self._shared_runtime_dir = shared_runtime_dir
        self._allow_readonly_hardlinks = allow_readonly_hardlinks

    @property
    def root(self) -> Path:
        return self._root

    @property
    def shared_runtime_dir(self) -> Path | None:
        return self._shared_runtime_dir

    # -- root hygiene ------------------------------------------------------

    def ensure_root(self) -> Path:
        """Create the cache root ``0700`` or refuse an unsafe existing one."""

        return ensure_private_dir(self._root, label="cache root")

    # -- paths -------------------------------------------------------------

    def path_for(self, materialization_digest: str) -> Path:
        return self._root / _digest_dirname(materialization_digest)

    def _lock_path(self, materialization_digest: str) -> Path:
        return self._root / (_digest_dirname(materialization_digest) + ".lock")

    # -- sealing -----------------------------------------------------------

    def _write_seal(self, path: Path, materialization_digest: str) -> None:
        seal: dict[str, Any] = {
            "seal_version": SEAL_VERSION,
            "materialization_digest": materialization_digest,
            "tree_digest": tree_digest(path),
        }
        (path / SEAL_FILENAME).write_text(
            json.dumps(seal, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )

    def _verify_dir(self, path: Path, materialization_digest: str) -> Path:
        seal_path = path / SEAL_FILENAME
        raw = read_regular_single_link_file(
            seal_path,
            code=RefusalCode.CACHE_INTEGRITY,
            label="cache seal",
            missing_message=f"cache entry {path} carries no seal",
        )
        try:
            seal = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                f"cache entry {path} carries an unreadable seal",
                digest=materialization_digest,
            ) from exc
        if not isinstance(seal, dict):
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                f"cache entry {path} carries an unreadable seal",
                digest=materialization_digest,
            )
        if seal.get("seal_version") != SEAL_VERSION:
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                f"cache entry {path} carries an unknown seal version",
                digest=materialization_digest,
                seal_version=seal.get("seal_version"),
                reason="unsupported_seal_format",
            )
        if seal.get("materialization_digest") != materialization_digest:
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                "cache entry seal names a different materialization digest; "
                "a directory name is never trusted",
                digest=materialization_digest,
                sealed=seal.get("materialization_digest"),
            )
        actual = tree_digest(path)
        if seal.get("tree_digest") != actual:
            raise refuse(
                RefusalCode.CACHE_INTEGRITY,
                f"cache entry {path} has been modified since it was sealed",
                digest=materialization_digest,
                sealed=seal.get("tree_digest"),
                actual=actual,
            )
        exec_seal = path / EXECUTION_SEAL_FILENAME
        if exec_seal.exists() or exec_seal.is_symlink():
            verify_execution_seal_links_and_runtime(
                path,
                expected_materialization_digest=materialization_digest,
                shared_runtime_dir=self._shared_runtime_dir,
                allow_readonly_hardlinks=self._allow_readonly_hardlinks,
                code=RefusalCode.CACHE_INTEGRITY,
            )
        return path

    def verify(self, materialization_digest: str) -> Path:
        """Re-verify a sealed tree, refusing on any discrepancy."""

        return self._verify_dir(self.path_for(materialization_digest), materialization_digest)

    # -- locking -----------------------------------------------------------

    @contextmanager
    def _digest_lock(self, materialization_digest: str) -> Iterator[None]:
        import fcntl

        lock_path = self._lock_path(materialization_digest)
        handle = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                os.close(handle)

    # -- the bind path -----------------------------------------------------

    def get_or_materialize(self, materialization_digest: str, builder: EnvironmentBuilder) -> Path:
        """Return a verified cache entry, materializing it once if absent.

        Concurrent binds contend on a per-digest lock: exactly one materializes,
        and both verify the same sealed tree.
        """

        self.ensure_root()
        path = self.path_for(materialization_digest)
        if path.exists() or path.is_symlink():
            try:
                return self.verify(materialization_digest)
            except RefusalError as exc:
                if _is_non_corruption_refusal(exc):
                    raise
                # Verification failure on corrupted entry triggers rebuild; it
                # never falls back to the unverified tree.
            except Exception:
                pass
        with self._digest_lock(materialization_digest):
            needs_replace = False
            if path.exists() or path.is_symlink():
                try:
                    return self.verify(materialization_digest)
                except RefusalError as exc:
                    if _is_non_corruption_refusal(exc):
                        raise
                    needs_replace = True
                except Exception:
                    needs_replace = True
            # Stage, seal, and verify the replacement BEFORE removing or
            # replacing an existing entry so a failed (e.g. offline) rebuild
            # never destroys what was already on disk.
            staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(self._root)))
            try:
                os.chmod(staging, 0o700)
                builder(staging)
                self._write_seal(staging, materialization_digest)
                self._verify_dir(staging, materialization_digest)
                if needs_replace:
                    atomic_replace_dir(staging, path, parent=self._root)
                else:
                    try:
                        os.rename(staging, path)
                    except OSError as exc:
                        if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                            raise
                        rmtree_readonly(staging)
            except Exception:
                rmtree_readonly(staging)
                raise
        return self.verify(materialization_digest)
