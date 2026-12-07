"""Shared content-addressed Python runtimes and execution seals (v3 and v4).

A materialized provider environment can either copy its Python interpreter and
``libpython`` shared libraries directly into ``.venv/`` (sealed under
``cruxible.provider.seal.v3``) or link ``.venv/bin/python`` to a read-only,
content-addressed runtime stored under a single-user ``shared_runtime_dir``
(sealed under ``cruxible.provider.seal.v4``).

In v4, only the single declared ``runtime.link_path`` symlink may target the
external runtime interpreter; sibling aliases such as ``python3`` must remain
relative internal links targeting ``runtime.link_path``. Every other external
symlink inside the environment is refused, and verification checks exact
SHA-256 digests and read-only modes for the interpreter and every pinned
``libpython`` file in the shared runtime directory.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .canonical import SHA256_RE, canonical_json, domain_digest
from .errors import RefusalCode, RefusalError, refuse

__all__ = [
    "CACHE_SEAL_FILENAME",
    "EXECUTION_SEAL_FILENAME",
    "RUNTIME_DIR_MODE",
    "RUNTIME_DOMAIN_TAG",
    "RUNTIME_INTERPRETER_MODE",
    "RUNTIME_LIBRARY_MODE",
    "SEAL_TAG_V2",
    "SEAL_TAG_V3",
    "SEAL_TAG_V4",
    "ExecutionSeal",
    "ExecutionSealV2",
    "ExecutionSealV3",
    "ExecutionSealV4",
    "SealFileEntry",
    "SealLinkEntry",
    "SharedRuntimePin",
    "SharedRuntimeRecord",
    "atomic_replace_dir",
    "collect_runtime_inventory",
    "compute_runtime_digest",
    "ensure_private_dir",
    "ensure_shared_runtime",
    "file_sha256",
    "read_regular_single_link_file",
    "rmtree_readonly",
    "verify_execution_seal_links_and_runtime",
    "verify_runtime_loader_layout",
    "verify_shared_runtime_dir",
]

CACHE_SEAL_FILENAME = ".cruxible-seal.json"
EXECUTION_SEAL_FILENAME = "execution-seal.json"
SEAL_TAG_V2: Literal["cruxible.provider.seal.v2"] = "cruxible.provider.seal.v2"
SEAL_TAG_V3: Literal["cruxible.provider.seal.v3"] = "cruxible.provider.seal.v3"
SEAL_TAG_V4: Literal["cruxible.provider.seal.v4"] = "cruxible.provider.seal.v4"
RUNTIME_DOMAIN_TAG = "cruxible.provider.runtime.v1"

RUNTIME_DIR_MODE = 0o500
RUNTIME_INTERPRETER_MODE = 0o500
RUNTIME_LIBRARY_MODE = 0o400

_DARWIN_RENAME_SWAP = 0x00000002
_LINUX_AT_FDCWD = -100
_LINUX_RENAME_EXCHANGE = 2

_MAX_SYMLINK_DEPTH = 40
_SHARED_LIBPYTHON_RE = re.compile(r"^libpython[^/]*(?:\.dylib(?:\.[0-9]+)*|\.so(?:\.[0-9]+)*)$")

_MACHO_MAGIC_32_BE = 0xFEEDFACE
_MACHO_MAGIC_32_LE = 0xCEFAEDFE
_MACHO_MAGIC_64_BE = 0xFEEDFACF
_MACHO_MAGIC_64_LE = 0xCFFAEDFE
_MACHO_FAT_32_BE = 0xCAFEBABE
_MACHO_FAT_64_BE = 0xCAFEBABF
_MACHO_DYLIB_LOAD_CMDS = frozenset({0x0C, 0x20, 0x80000018, 0x8000001F, 0x80000023})
_MACHO_LC_RPATH = 0x8000001C
_MAX_MACHO_SLICES = 64
_MAX_MACHO_CMDS = 4096
_MAX_MACHO_CMDS_BYTES = 4 * 1024 * 1024

_ELF_PT_LOAD = 1
_ELF_PT_DYNAMIC = 2
_ELF_SHT_STRTAB = 3
_ELF_SHT_DYNAMIC = 6
_ELF_DT_NULL = 0
_ELF_DT_NEEDED = 1
_ELF_DT_STRTAB = 5
_ELF_DT_STRSZ = 10
_ELF_DT_RPATH = 15
_ELF_DT_RUNPATH = 29
_MAX_ELF_HEADERS = 4096
_MAX_ELF_DYNAMIC_BYTES = 4 * 1024 * 1024
_MAX_ELF_STRTAB_BYTES = 16 * 1024 * 1024


class _UnsupportedBinaryFormat(ValueError):
    """Raised when a runtime binary header cannot be verified."""


@dataclass(frozen=True)
class _MachOSliceDeps:
    dylibs: tuple[str, ...]
    rpaths: tuple[str, ...]


@dataclass(frozen=True)
class _ElfDynamicDeps:
    needed: tuple[str, ...]
    rpath: tuple[str, ...]
    runpath: tuple[str, ...]
    has_runpath: bool


def _is_python_runtime_dep(name: str) -> bool:
    basename = name.rsplit("/", 1)[-1]
    return (
        basename.startswith("libpython")
        or basename in {"Python", "Python3"}
        or "Python.framework/" in name
        or "Python3.framework/" in name
    )


def _inventory_dirs(files: set[str], links: dict[str, str]) -> set[str]:
    """Return every directory prefix (including ``""``) present in the published runtime."""

    dirs: set[str] = {""}
    for rel in (*files, *links):
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            dirs.add("/".join(parts[:depth]))
    return dirs


def _normalize_rel_path(
    start_dir: str,
    rel_expr: str,
    *,
    existing_dirs: set[str] | None = None,
) -> str | None:
    stack = [part for part in start_dir.split("/") if part]
    for part in rel_expr.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not stack:
                return None
            if existing_dirs is not None and "/".join(stack) not in existing_dirs:
                return None
            stack.pop()
        else:
            stack.append(part)
    return "/".join(stack)


def _resolve_in_inventory(
    start_dir: str,
    rel_expr: str,
    files: set[str],
    links: dict[str, str],
) -> str | None:
    dirs = _inventory_dirs(files, links)
    stack = [part for part in start_dir.split("/") if part]
    pending = list(rel_expr.split("/"))
    hops = 0
    seen_targets: set[tuple[str, tuple[str, ...]]] = set()
    while pending:
        part = pending.pop(0)
        if part in {"", "."}:
            continue
        if part == "..":
            if not stack:
                return None
            if "/".join(stack) not in dirs:
                return None
            stack.pop()
            continue
        stack.append(part)
        current = "/".join(stack)
        if current in links:
            state = (current, tuple(pending))
            if state in seen_targets or hops >= _MAX_SYMLINK_DEPTH:
                return None
            seen_targets.add(state)
            hops += 1
            stack.pop()
            pending = [*links[current].split("/"), *pending]
    final = "/".join(stack)
    return final if final in files else None


def _extract_cstr(buf: bytes, offset: int, limit: int) -> str:
    if offset < 0 or offset >= limit or limit > len(buf):
        raise _UnsupportedBinaryFormat("load command string offset out of bounds")
    end = buf.find(b"\x00", offset, limit)
    raw = buf[offset:limit] if end == -1 else buf[offset:end]
    if not raw:
        raise _UnsupportedBinaryFormat("empty dynamic library dependency string")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _UnsupportedBinaryFormat("non-UTF-8 dynamic library dependency string") from exc


def _parse_macho_slice(handle: BinaryIO, slice_offset: int, slice_size: int) -> _MachOSliceDeps:
    if slice_size < 28:
        raise _UnsupportedBinaryFormat("truncated Mach-O header")
    handle.seek(slice_offset)
    magic_bytes = handle.read(4)
    if len(magic_bytes) != 4:
        raise _UnsupportedBinaryFormat("truncated Mach-O magic")
    magic_be = struct.unpack(">I", magic_bytes)[0]
    if magic_be == _MACHO_MAGIC_64_BE:
        endian, header_size = ">", 32
    elif magic_be == _MACHO_MAGIC_64_LE:
        endian, header_size = "<", 32
    elif magic_be == _MACHO_MAGIC_32_BE:
        endian, header_size = ">", 28
    elif magic_be == _MACHO_MAGIC_32_LE:
        endian, header_size = "<", 28
    else:
        raise _UnsupportedBinaryFormat(f"unrecognized Mach-O magic {magic_be:#x}")
    if slice_size < header_size:
        raise _UnsupportedBinaryFormat("truncated Mach-O header")
    header_rest = handle.read(header_size - 4)
    if len(header_rest) != header_size - 4:
        raise _UnsupportedBinaryFormat("truncated Mach-O header")
    ncmds, sizeofcmds = struct.unpack_from(f"{endian}II", header_rest, 12)
    if (
        ncmds > _MAX_MACHO_CMDS
        or sizeofcmds > _MAX_MACHO_CMDS_BYTES
        or header_size + sizeofcmds > slice_size
    ):
        raise _UnsupportedBinaryFormat("Mach-O load commands exceed slice bounds")
    cmds = handle.read(sizeofcmds)
    if len(cmds) != sizeofcmds:
        raise _UnsupportedBinaryFormat("truncated Mach-O load commands")
    dylibs: list[str] = []
    rpaths: list[str] = []
    cursor = 0
    for _ in range(ncmds):
        if cursor + 8 > sizeofcmds:
            raise _UnsupportedBinaryFormat("truncated Mach-O load command header")
        cmd, cmdsize = struct.unpack_from(f"{endian}II", cmds, cursor)
        if cmdsize < 8 or cursor + cmdsize > sizeofcmds:
            raise _UnsupportedBinaryFormat("invalid Mach-O load command size")
        if cmd in _MACHO_DYLIB_LOAD_CMDS:
            if cmdsize < 24:
                raise _UnsupportedBinaryFormat("truncated Mach-O dylib load command")
            name_offset = struct.unpack_from(f"{endian}I", cmds, cursor + 8)[0]
            if name_offset < 24 or name_offset >= cmdsize:
                raise _UnsupportedBinaryFormat("invalid Mach-O dylib name offset")
            dylibs.append(_extract_cstr(cmds, cursor + name_offset, cursor + cmdsize))
        elif cmd == _MACHO_LC_RPATH:
            if cmdsize < 12:
                raise _UnsupportedBinaryFormat("truncated Mach-O LC_RPATH command")
            path_offset = struct.unpack_from(f"{endian}I", cmds, cursor + 8)[0]
            if path_offset < 12 or path_offset >= cmdsize:
                raise _UnsupportedBinaryFormat("invalid Mach-O LC_RPATH offset")
            rpaths.append(_extract_cstr(cmds, cursor + path_offset, cursor + cmdsize))
        cursor += cmdsize
    return _MachOSliceDeps(dylibs=tuple(dylibs), rpaths=tuple(rpaths))


def _parse_macho(handle: BinaryIO, file_size: int) -> tuple[_MachOSliceDeps, ...]:
    handle.seek(0)
    magic_be = struct.unpack(">I", handle.read(4))[0]
    if magic_be in {_MACHO_FAT_32_BE, _MACHO_FAT_64_BE}:
        if file_size < 8:
            raise _UnsupportedBinaryFormat("truncated universal Mach-O header")
        nfat = struct.unpack(">I", handle.read(4))[0]
        if nfat < 1 or nfat > _MAX_MACHO_SLICES:
            raise _UnsupportedBinaryFormat(f"invalid universal Mach-O slice count {nfat}")
        is_fat64 = magic_be == _MACHO_FAT_64_BE
        entry_fmt = ">IIQQII" if is_fat64 else ">IIIII"
        entry_size = struct.calcsize(entry_fmt)
        table_bytes = handle.read(nfat * entry_size)
        if len(table_bytes) != nfat * entry_size:
            raise _UnsupportedBinaryFormat("truncated universal Mach-O arch table")
        slices: list[_MachOSliceDeps] = []
        for idx in range(nfat):
            fields = struct.unpack_from(entry_fmt, table_bytes, idx * entry_size)
            offset, size = int(fields[2]), int(fields[3])
            if offset + size > file_size:
                raise _UnsupportedBinaryFormat("universal Mach-O slice exceeds file size")
            slices.append(_parse_macho_slice(handle, offset, size))
        return tuple(slices)
    return (_parse_macho_slice(handle, 0, file_size),)


def _read_elf_section_strtab(
    handle: BinaryIO,
    *,
    file_size: int,
    endian: str,
    is_64: bool,
    shoff: int,
    shentsize: int,
    shnum: int,
) -> tuple[tuple[int, int] | None, bytes | None]:
    if shoff == 0 or shnum == 0:
        return None, None
    min_sh_size = 64 if is_64 else 40
    if shnum > _MAX_ELF_HEADERS or shentsize < min_sh_size or shoff + shnum * shentsize > file_size:
        raise _UnsupportedBinaryFormat("invalid ELF section header table")
    handle.seek(shoff)
    sh_bytes = handle.read(shnum * shentsize)
    if len(sh_bytes) != shnum * shentsize:
        raise _UnsupportedBinaryFormat("truncated ELF section header table")
    sh_fmt = f"{endian}IIQQQQII" if is_64 else f"{endian}IIIIIIII"
    dyn_loc: tuple[int, int] | None = None
    dyn_link: int | None = None
    for idx in range(shnum):
        hdr = struct.unpack_from(sh_fmt, sh_bytes, idx * shentsize)
        sh_type, sh_offset, sh_size, sh_link = int(hdr[1]), int(hdr[4]), int(hdr[5]), int(hdr[6])
        if sh_type == _ELF_SHT_DYNAMIC:
            dyn_loc = (sh_offset, sh_size)
            dyn_link = sh_link
            break
    if dyn_link is None or dyn_link >= shnum:
        return dyn_loc, None
    str_hdr = struct.unpack_from(sh_fmt, sh_bytes, dyn_link * shentsize)
    str_type, str_off, str_sz = int(str_hdr[1]), int(str_hdr[4]), int(str_hdr[5])
    if (
        str_type != _ELF_SHT_STRTAB
        or str_sz > _MAX_ELF_STRTAB_BYTES
        or str_off + str_sz > file_size
    ):
        raise _UnsupportedBinaryFormat("invalid ELF dynamic string table section")
    handle.seek(str_off)
    return dyn_loc, handle.read(str_sz)


def _parse_elf(handle: BinaryIO, file_size: int) -> _ElfDynamicDeps:
    if file_size < 52:
        raise _UnsupportedBinaryFormat("truncated ELF header")
    handle.seek(0)
    ident = handle.read(16)
    ei_class, ei_data = ident[4], ident[5]
    if ei_class == 2:
        is_64, ehdr_size = True, 64
    elif ei_class == 1:
        is_64, ehdr_size = False, 52
    else:
        raise _UnsupportedBinaryFormat(f"unsupported ELF class {ei_class}")
    if ei_data == 1:
        endian = "<"
    elif ei_data == 2:
        endian = ">"
    else:
        raise _UnsupportedBinaryFormat(f"unsupported ELF endianness {ei_data}")
    if file_size < ehdr_size:
        raise _UnsupportedBinaryFormat("truncated ELF header")
    rest = handle.read(ehdr_size - 16)
    if is_64:
        (
            _type,
            _mach,
            _ver,
            _entry,
            phoff,
            shoff,
            _flags,
            _ehsz,
            phentsize,
            phnum,
            shentsize,
            shnum,
        ) = struct.unpack_from(f"{endian}HHIQQQIHHHHH", rest, 0)
    else:
        (
            _type,
            _mach,
            _ver,
            _entry,
            phoff,
            shoff,
            _flags,
            _ehsz,
            phentsize,
            phnum,
            shentsize,
            shnum,
        ) = struct.unpack_from(f"{endian}HHIIIIIHHHHH", rest, 0)

    load_segments: list[tuple[int, int, int]] = []
    dyn_loc: tuple[int, int] | None = None
    if phoff != 0 and phnum != 0:
        min_ph_size = 56 if is_64 else 32
        if (
            phnum > _MAX_ELF_HEADERS
            or phentsize < min_ph_size
            or phoff + phnum * phentsize > file_size
        ):
            raise _UnsupportedBinaryFormat("invalid ELF program header table")
        handle.seek(phoff)
        ph_bytes = handle.read(phnum * phentsize)
        for idx in range(phnum):
            base = idx * phentsize
            if is_64:
                p_type, _p_flags, p_offset, p_vaddr, _p_paddr, p_filesz = struct.unpack_from(
                    f"{endian}IIQQQQ", ph_bytes, base
                )
            else:
                p_type, p_offset, p_vaddr, _p_paddr, p_filesz = struct.unpack_from(
                    f"{endian}IIIII", ph_bytes, base
                )
            if p_type == _ELF_PT_LOAD:
                load_segments.append((int(p_vaddr), int(p_offset), int(p_filesz)))
            elif p_type == _ELF_PT_DYNAMIC:
                dyn_loc = (int(p_offset), int(p_filesz))

    sh_dyn_loc: tuple[int, int] | None = None
    sh_strtab: bytes | None = None
    if dyn_loc is None:
        sh_dyn_loc, sh_strtab = _read_elf_section_strtab(
            handle,
            file_size=file_size,
            endian=endian,
            is_64=is_64,
            shoff=int(shoff),
            shentsize=int(shentsize),
            shnum=int(shnum),
        )
        dyn_loc = sh_dyn_loc

    if dyn_loc is None:
        return _ElfDynamicDeps(needed=(), rpath=(), runpath=(), has_runpath=False)

    dyn_off, dyn_sz = dyn_loc
    if dyn_sz > _MAX_ELF_DYNAMIC_BYTES or dyn_off + dyn_sz > file_size:
        raise _UnsupportedBinaryFormat("invalid ELF dynamic table bounds")
    handle.seek(dyn_off)
    dyn_bytes = handle.read(dyn_sz)
    entry_fmt = f"{endian}qQ" if is_64 else f"{endian}iI"
    entry_sz = struct.calcsize(entry_fmt)

    needed_offsets: list[int] = []
    rpath_offsets: list[int] = []
    runpath_offsets: list[int] = []
    strtab_vaddr: int | None = None
    strtab_sz: int | None = None
    for off in range(0, len(dyn_bytes) - entry_sz + 1, entry_sz):
        d_tag, d_val = struct.unpack_from(entry_fmt, dyn_bytes, off)
        if d_tag == _ELF_DT_NULL:
            break
        if d_tag == _ELF_DT_NEEDED:
            needed_offsets.append(int(d_val))
        elif d_tag == _ELF_DT_RPATH:
            rpath_offsets.append(int(d_val))
        elif d_tag == _ELF_DT_RUNPATH:
            runpath_offsets.append(int(d_val))
        elif d_tag == _ELF_DT_STRTAB:
            strtab_vaddr = int(d_val)
        elif d_tag == _ELF_DT_STRSZ:
            strtab_sz = int(d_val)

    if not needed_offsets and not rpath_offsets and not runpath_offsets:
        return _ElfDynamicDeps(needed=(), rpath=(), runpath=(), has_runpath=False)

    strtab: bytes | None = None
    if strtab_vaddr is not None and strtab_sz is not None:
        if strtab_sz > _MAX_ELF_STRTAB_BYTES:
            raise _UnsupportedBinaryFormat("ELF dynamic string table too large")
        for p_vaddr, p_offset, p_filesz in load_segments:
            if p_vaddr <= strtab_vaddr and strtab_vaddr + strtab_sz <= p_vaddr + p_filesz:
                file_off = p_offset + (strtab_vaddr - p_vaddr)
                if file_off + strtab_sz <= file_size:
                    handle.seek(file_off)
                    strtab = handle.read(strtab_sz)
                    break
    if strtab is None:
        if sh_strtab is None:
            _, sh_strtab = _read_elf_section_strtab(
                handle,
                file_size=file_size,
                endian=endian,
                is_64=is_64,
                shoff=int(shoff),
                shentsize=int(shentsize),
                shnum=int(shnum),
            )
        strtab = sh_strtab
    if strtab is None:
        raise _UnsupportedBinaryFormat("could not locate ELF dynamic string table")

    def _elf_str(offset: int) -> str:
        if offset < 0 or offset >= len(strtab):
            raise _UnsupportedBinaryFormat("ELF string table offset out of bounds")
        end = strtab.find(b"\x00", offset)
        if end == -1:
            raise _UnsupportedBinaryFormat("unterminated ELF dynamic string")
        try:
            return strtab[offset:end].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _UnsupportedBinaryFormat("non-UTF-8 ELF dynamic string") from exc

    needed = tuple(_elf_str(off) for off in needed_offsets)
    rpath_entries: list[str] = []
    for off in rpath_offsets:
        rpath_entries.extend(_elf_str(off).split(":"))
    runpath_entries: list[str] = []
    for off in runpath_offsets:
        runpath_entries.extend(_elf_str(off).split(":"))
    return _ElfDynamicDeps(
        needed=needed,
        rpath=tuple(rpath_entries),
        runpath=tuple(runpath_entries),
        has_runpath=bool(runpath_offsets),
    )


def _refuse_unsupported_layout(
    code: RefusalCode, message: str, *, binary: str, dependency: str | None = None
) -> RefusalError:
    detail: dict[str, object] = {"reason": "unsupported_runtime_layout", "binary": binary}
    if dependency is not None:
        detail["dependency"] = dependency
    return refuse(code, f"unsupported shared runtime layout: {message}", **detail)


def _verify_macho_deps(
    slices: tuple[_MachOSliceDeps, ...],
    *,
    binary_rel: str,
    exe_dir: str,
    files: set[str],
    links: dict[str, str],
    code: RefusalCode,
) -> None:
    loader_dir = binary_rel.rsplit("/", 1)[0] if "/" in binary_rel else ""
    for slc in slices:
        for dep in slc.dylibs:
            if dep.rsplit("/", 1)[-1] == "libxcselect.dylib":
                raise _refuse_unsupported_layout(
                    code,
                    f"{binary_rel} is an xcselect launcher shim rather than a direct Python binary",
                    binary=binary_rel,
                    dependency=dep,
                )
            is_py = _is_python_runtime_dep(dep)
            is_rel_token = dep.startswith(("@executable_path/", "@loader_path/", "@rpath/"))
            if not is_py and not is_rel_token:
                continue
            if dep.startswith("@executable_path/"):
                if (
                    _resolve_in_inventory(
                        exe_dir, dep.removeprefix("@executable_path/"), files, links
                    )
                    is None
                ):
                    raise _refuse_unsupported_layout(
                        code,
                        f"{binary_rel} loads {dep!r}, which does not resolve inside the runtime",
                        binary=binary_rel,
                        dependency=dep,
                    )
            elif dep.startswith("@loader_path/"):
                if (
                    _resolve_in_inventory(
                        loader_dir, dep.removeprefix("@loader_path/"), files, links
                    )
                    is None
                ):
                    raise _refuse_unsupported_layout(
                        code,
                        f"{binary_rel} loads {dep!r}, which does not resolve inside the runtime",
                        binary=binary_rel,
                        dependency=dep,
                    )
            elif dep.startswith("@rpath/"):
                suffix = dep.removeprefix("@rpath/")
                if not slc.rpaths:
                    raise _refuse_unsupported_layout(
                        code,
                        f"{binary_rel} loads {dep!r} without LC_RPATH",
                        binary=binary_rel,
                        dependency=dep,
                    )
                matched = False
                for rpath in slc.rpaths:
                    if rpath == "@executable_path":
                        base_dir, sub = exe_dir, ""
                    elif rpath.startswith("@executable_path/"):
                        base_dir, sub = exe_dir, rpath.removeprefix("@executable_path/")
                    elif rpath == "@loader_path":
                        base_dir, sub = loader_dir, ""
                    elif rpath.startswith("@loader_path/"):
                        base_dir, sub = loader_dir, rpath.removeprefix("@loader_path/")
                    else:
                        raise _refuse_unsupported_layout(
                            code,
                            f"{binary_rel} searches external LC_RPATH {rpath!r} first",
                            binary=binary_rel,
                            dependency=dep,
                        )
                    if (
                        _normalize_rel_path(
                            base_dir, sub, existing_dirs=_inventory_dirs(files, links)
                        )
                        is None
                    ):
                        raise _refuse_unsupported_layout(
                            code,
                            f"{binary_rel} LC_RPATH {rpath!r} escapes the shared runtime",
                            binary=binary_rel,
                            dependency=dep,
                        )
                    candidate = f"{sub}/{suffix}" if sub else suffix
                    if _resolve_in_inventory(base_dir, candidate, files, links) is not None:
                        matched = True
                        break
                if not matched:
                    raise _refuse_unsupported_layout(
                        code,
                        f"{binary_rel} loads {dep!r}, unresolved via LC_RPATH inside the runtime",
                        binary=binary_rel,
                        dependency=dep,
                    )
            else:
                raise _refuse_unsupported_layout(
                    code,
                    f"{binary_rel} loads Python runtime {dep!r} outside the shared runtime",
                    binary=binary_rel,
                    dependency=dep,
                )


def _verify_elf_deps(
    deps: _ElfDynamicDeps,
    *,
    binary_rel: str,
    files: set[str],
    links: dict[str, str],
    code: RefusalCode,
) -> None:
    origin_dir = binary_rel.rsplit("/", 1)[0] if "/" in binary_rel else ""
    search_paths = deps.runpath if deps.has_runpath else deps.rpath
    for needed in deps.needed:
        is_py = _is_python_runtime_dep(needed)
        has_origin = "$ORIGIN" in needed or "${ORIGIN}" in needed
        if not is_py and not has_origin:
            continue
        if "/" in needed:
            if needed.startswith("$ORIGIN/"):
                sub = needed.removeprefix("$ORIGIN/")
            elif needed.startswith("${ORIGIN}/"):
                sub = needed.removeprefix("${ORIGIN}/")
            else:
                raise _refuse_unsupported_layout(
                    code,
                    f"{binary_rel} loads Python runtime {needed!r} outside the shared runtime",
                    binary=binary_rel,
                    dependency=needed,
                )
            if _resolve_in_inventory(origin_dir, sub, files, links) is None:
                raise _refuse_unsupported_layout(
                    code,
                    f"{binary_rel} loads {needed!r}, which does not resolve inside the runtime",
                    binary=binary_rel,
                    dependency=needed,
                )
            continue
        if not search_paths:
            raise _refuse_unsupported_layout(
                code,
                f"{binary_rel} requires {needed!r} without DT_RUNPATH or DT_RPATH",
                binary=binary_rel,
                dependency=needed,
            )
        matched = False
        for entry in search_paths:
            if entry in {"$ORIGIN", "${ORIGIN}"}:
                sub = ""
            elif entry.startswith("$ORIGIN/"):
                sub = entry.removeprefix("$ORIGIN/")
            elif entry.startswith("${ORIGIN}/"):
                sub = entry.removeprefix("${ORIGIN}/")
            else:
                raise _refuse_unsupported_layout(
                    code,
                    f"{binary_rel} searches non-$ORIGIN runpath {entry!r} before shared runtime",
                    binary=binary_rel,
                    dependency=needed,
                )
            if (
                _normalize_rel_path(origin_dir, sub, existing_dirs=_inventory_dirs(files, links))
                is None
            ):
                raise _refuse_unsupported_layout(
                    code,
                    f"{binary_rel} runpath {entry!r} escapes the shared runtime",
                    binary=binary_rel,
                    dependency=needed,
                )
            candidate = f"{sub}/{needed}" if sub else needed
            if _resolve_in_inventory(origin_dir, candidate, files, links) is not None:
                matched = True
                break
        if not matched:
            raise _refuse_unsupported_layout(
                code,
                f"{binary_rel} requires {needed!r}, which does not resolve inside the runtime",
                binary=binary_rel,
                dependency=needed,
            )


def verify_runtime_loader_layout(
    sources: Mapping[str, Path],
    record: SharedRuntimeRecord,
    *,
    code: RefusalCode = RefusalCode.ENVIRONMENT_DIVERGENCE,
) -> None:
    """Confirm each Mach-O / ELF binary loads ``libpython`` strictly inside the runtime."""

    files = {entry.path for entry in record.files}
    links = {entry.path: entry.target for entry in record.links}
    exe_dir = record.interpreter.rsplit("/", 1)[0] if "/" in record.interpreter else ""
    macho_magics = {
        _MACHO_MAGIC_32_BE,
        _MACHO_MAGIC_32_LE,
        _MACHO_MAGIC_64_BE,
        _MACHO_MAGIC_64_LE,
        _MACHO_FAT_32_BE,
        _MACHO_FAT_64_BE,
    }
    for entry in record.files:
        binary_path = sources[entry.path]
        try:
            file_size = binary_path.stat().st_size
            with binary_path.open("rb") as handle:
                magic = handle.read(4)
                if len(magic) != 4:
                    raise _UnsupportedBinaryFormat("binary is shorter than 4 bytes")
                if magic == b"\x7fELF":
                    elf_deps = _parse_elf(handle, file_size)
                    _verify_elf_deps(
                        elf_deps,
                        binary_rel=entry.path,
                        files=files,
                        links=links,
                        code=code,
                    )
                elif struct.unpack(">I", magic)[0] in macho_magics:
                    slices = _parse_macho(handle, file_size)
                    _verify_macho_deps(
                        slices,
                        binary_rel=entry.path,
                        exe_dir=exe_dir,
                        files=files,
                        links=links,
                        code=code,
                    )
                else:
                    raise _UnsupportedBinaryFormat(f"unrecognized executable header {magic!r}")
        except _UnsupportedBinaryFormat as exc:
            raise _refuse_unsupported_layout(code, str(exc), binary=entry.path) from exc
        except OSError as exc:
            raise refuse(
                code,
                f"shared runtime binary {entry.path} is unreadable",
                binary=entry.path,
            ) from exc


def read_regular_single_link_file(
    path: Path,
    *,
    code: RefusalCode,
    label: str,
    missing_message: str | None = None,
) -> bytes:
    """Open ``path`` with ``O_NOFOLLOW`` and confirm it is a regular, singly-linked file."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise refuse(
                code,
                f"{label} at {path} must not be a symlink",
                path=str(path),
            ) from exc
        if exc.errno == errno.ENOENT and missing_message is not None:
            raise refuse(code, missing_message, path=str(path)) from exc
        raise refuse(
            code,
            f"{label} at {path} is absent or unreadable",
            path=str(path),
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise refuse(
                code,
                f"{label} at {path} is not a regular file",
                path=str(path),
            )
        if st.st_nlink != 1:
            raise refuse(
                code,
                f"{label} at {path} must not share hard links",
                path=str(path),
                nlink=st.st_nlink,
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _try_exchange_dirs(staging: Path, target: Path) -> bool:
    """Atomically swap ``staging`` and ``target`` directories when the OS supports it."""

    src = os.fsencode(staging)
    dst = os.fsencode(target)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return False
    platform_name: str = sys.platform
    if platform_name == "darwin":
        fn = getattr(libc, "renamex_np", None)
        if fn is None:
            return False
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        ctypes.set_errno(0)
        return bool(fn(src, dst, ctypes.c_uint(_DARWIN_RENAME_SWAP)) == 0)
    if platform_name.startswith("linux"):
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            return False
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        fn.restype = ctypes.c_int
        ctypes.set_errno(0)
        return bool(
            fn(
                ctypes.c_int(_LINUX_AT_FDCWD),
                src,
                ctypes.c_int(_LINUX_AT_FDCWD),
                dst,
                ctypes.c_uint(_LINUX_RENAME_EXCHANGE),
            )
            == 0
        )
    return False


def atomic_replace_dir(staging: Path, target: Path, *, parent: Path) -> None:
    """Publish already-verified ``staging`` at ``target`` without losing ``target`` on error.

    When ``target`` does not exist, performs ``os.rename(staging, target)``.
    When ``target`` already exists, prefers an atomic kernel directory swap
    (``renamex_np(RENAME_SWAP)`` on macOS, ``renameat2(RENAME_EXCHANGE)`` on
    Linux) so concurrent readers never observe an absent ``target``, falling
    back to a sibling backup rename with rollback when exchange is unsupported.
    """

    if not target.exists() and not target.is_symlink():
        os.rename(staging, target)
        return
    if _try_exchange_dirs(staging, target):
        rmtree_readonly(staging)
        return
    raise refuse(
        RefusalCode.CACHE_INTEGRITY,
        f"cannot atomically replace existing directory {target}: "
        "kernel directory exchange unavailable",
        target=str(target),
        parent=str(parent),
        reason="atomic_exchange_unavailable",
    )


def file_sha256(path: Path) -> str:
    """Return ``sha256:<hex>`` for ``path`` using streaming reads."""

    with path.open("rb") as handle:
        return "sha256:" + hashlib.file_digest(handle, "sha256").hexdigest()


def ensure_private_dir(root: Path, *, label: str = "cache root") -> Path:
    """Create ``root`` with mode ``0700`` or refuse an unsafe existing one."""

    if root.is_symlink():
        raise refuse(
            RefusalCode.CACHE_PERMISSIONS,
            f"{label} {root} must not be a symlink",
            root=str(root),
        )
    if not root.exists():
        # Create the chain explicitly. `mkdir(parents=True, mode=...)` applies
        # the mode to the leaf only; intermediate directories inherit umask and
        # could expose the root through a group-readable parent.
        missing = [parent for parent in root.parents if not parent.exists()]
        for parent in reversed(missing):
            with contextlib.suppress(FileExistsError):
                parent.mkdir(mode=0o700)
        try:
            root.mkdir(mode=0o700)
            return root
        except FileExistsError:
            if root.is_symlink():
                raise refuse(
                    RefusalCode.CACHE_PERMISSIONS,
                    f"{label} {root} must not be a symlink",
                    root=str(root),
                ) from None
    if not root.is_dir():
        raise refuse(
            RefusalCode.CACHE_PERMISSIONS,
            f"{label} {root} is not a directory",
            root=str(root),
        )
    info = root.stat()
    if info.st_uid != os.getuid():
        raise refuse(
            RefusalCode.CACHE_PERMISSIONS,
            f"{label} {root} is not owned by the current user; no shared multi-user cache",
            root=str(root),
            owner_uid=info.st_uid,
            current_uid=os.getuid(),
        )
    if info.st_mode & 0o077:
        raise refuse(
            RefusalCode.CACHE_PERMISSIONS,
            f"{label} {root} is group- or world-accessible; 0700 is required",
            root=str(root),
            mode=oct(info.st_mode & 0o777),
        )
    return root


def rmtree_readonly(path: Path) -> None:
    """Remove ``path`` even when directories or files inside it are read-only."""

    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
        return
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    for current_root, dirnames, _filenames in os.walk(path, topdown=True, followlinks=False):
        root_path = Path(current_root)
        for dirname in dirnames:
            candidate = root_path / dirname
            if not candidate.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(candidate, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def _validate_normalized_path(value: str) -> str:
    if (
        not value
        or value.startswith("/")
        or value.endswith("/")
        or "\\" in value
        or "\x00" in value
    ):
        raise ValueError("seal path must be normalized and relative")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("seal path must not contain empty, '.' or '..' segments")
    return value


def _validate_relative_link_target(value: str) -> str:
    if not value or Path(value).is_absolute() or "\\" in value or "\x00" in value:
        raise ValueError("installation links must be relative")
    return value


def _validate_sha256(value: str) -> str:
    if not SHA256_RE.match(value):
        raise ValueError(f"digest must be sha256:<64 lowercase hex>, got {value!r}")
    return value


class SealFileEntry(BaseModel):
    """One normalized relative file byte commitment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    sha256: str

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return _validate_normalized_path(value)

    @field_validator("sha256")
    @classmethod
    def _digest(cls, value: str) -> str:
        return _validate_sha256(value)


class SealLinkEntry(BaseModel):
    """One normalized relative symlink target commitment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    target: str

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return _validate_normalized_path(value)

    @field_validator("target")
    @classmethod
    def _target(cls, value: str) -> str:
        return _validate_relative_link_target(value)


def compute_runtime_digest(
    interpreter: str,
    files: tuple[SealFileEntry, ...],
    links: tuple[SealLinkEntry, ...],
) -> str:
    """Compute the content-addressed digest of a shared Python runtime."""

    return domain_digest(
        RUNTIME_DOMAIN_TAG,
        {
            "interpreter": interpreter,
            "files": [entry.model_dump(mode="json") for entry in files],
            "links": [entry.model_dump(mode="json") for entry in links],
        },
    )


def _check_sorted_unique_files(files: tuple[SealFileEntry, ...]) -> None:
    paths = tuple(item.path for item in files)
    if paths != tuple(sorted(set(paths), key=str.encode)):
        raise ValueError("seal files must be byte-sorted and unique")


def _check_sorted_unique_links(
    files: tuple[SealFileEntry, ...], links: tuple[SealLinkEntry, ...]
) -> None:
    link_paths = tuple(item.path for item in links)
    if link_paths != tuple(sorted(set(link_paths), key=str.encode)):
        raise ValueError("installation links must be byte-sorted and unique")
    if set(link_paths).intersection(item.path for item in files):
        raise ValueError("installation links must be separate from files")


class SharedRuntimeRecord(BaseModel):
    """Content-addressed inventory of a shared read-only Python runtime."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    digest: str
    interpreter: str
    files: tuple[SealFileEntry, ...]
    links: tuple[SealLinkEntry, ...]

    @field_validator("digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        return _validate_sha256(value)

    @field_validator("interpreter")
    @classmethod
    def _interpreter(cls, value: str) -> str:
        return _validate_normalized_path(value)

    @model_validator(mode="after")
    def _inventory(self) -> SharedRuntimeRecord:
        _check_sorted_unique_files(self.files)
        _check_sorted_unique_links(self.files, self.links)
        if self.interpreter not in {item.path for item in self.files}:
            raise ValueError("runtime interpreter must appear in runtime files")
        expected = compute_runtime_digest(self.interpreter, self.files, self.links)
        if self.digest != expected:
            raise ValueError("runtime digest does not match runtime inventory")
        return self

    @property
    def dirname(self) -> str:
        return self.digest.replace(":", "-")

    def pin_for(self, *, link_path: str, target: str) -> SharedRuntimePin:
        """Bind this shared runtime record to a single environment symlink."""

        return SharedRuntimePin(
            digest=self.digest,
            interpreter=self.interpreter,
            link_path=link_path,
            target=target,
            files=self.files,
            links=self.links,
        )


class SharedRuntimePin(SharedRuntimeRecord):
    """Per-environment commitment binding one venv symlink to a shared runtime."""

    link_path: str
    target: str

    @field_validator("link_path")
    @classmethod
    def _link_path(cls, value: str) -> str:
        return _validate_normalized_path(value)

    @field_validator("target")
    @classmethod
    def _target(cls, value: str) -> str:
        return _validate_relative_link_target(value)


class ExecutionSealV2(BaseModel):
    """Frozen legacy v2 execution seal (file commitments without separate links list)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible.provider.seal.v2"]
    materialization_digest: str
    lock_sha256: str
    installed_distributions: dict[str, str]
    files: tuple[SealFileEntry, ...]

    @field_validator("materialization_digest", "lock_sha256")
    @classmethod
    def _digest(cls, value: str) -> str:
        return _validate_sha256(value)

    @model_validator(mode="after")
    def _inventory(self) -> ExecutionSealV2:
        _check_sorted_unique_files(self.files)
        return self


class ExecutionSealV3(BaseModel):
    """Self-contained installation inventory (no external symlinks)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible.provider.seal.v3"]
    materialization_digest: str
    lock_sha256: str
    installed_distributions: dict[str, str]
    files: tuple[SealFileEntry, ...]
    links: tuple[SealLinkEntry, ...]

    @field_validator("materialization_digest", "lock_sha256")
    @classmethod
    def _digest(cls, value: str) -> str:
        return _validate_sha256(value)

    @model_validator(mode="after")
    def _inventory(self) -> ExecutionSealV3:
        _check_sorted_unique_files(self.files)
        _check_sorted_unique_links(self.files, self.links)
        return self


class ExecutionSealV4(BaseModel):
    """Installation inventory with a single pinned external shared runtime link."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible.provider.seal.v4"]
    materialization_digest: str
    lock_sha256: str
    installed_distributions: dict[str, str]
    files: tuple[SealFileEntry, ...]
    links: tuple[SealLinkEntry, ...]
    runtime: SharedRuntimePin

    @field_validator("materialization_digest", "lock_sha256")
    @classmethod
    def _digest(cls, value: str) -> str:
        return _validate_sha256(value)

    @model_validator(mode="after")
    def _inventory(self) -> ExecutionSealV4:
        _check_sorted_unique_files(self.files)
        _check_sorted_unique_links(self.files, self.links)
        if self.runtime.link_path in {item.path for item in self.files} or (
            self.runtime.link_path in {item.path for item in self.links}
        ):
            raise ValueError("runtime link_path must be disjoint from seal files and links")
        return self


ExecutionSeal = Annotated[
    ExecutionSealV2 | ExecutionSealV3 | ExecutionSealV4, Field(discriminator="tag")
]


@dataclass(frozen=True)
class _RuntimeSpec:
    record: SharedRuntimeRecord
    sources: dict[str, Path]


def iter_tree_entries(root: Path) -> Iterator[Path]:
    """Yield every path below ``root`` in deterministic UTF-8 order without following symlinks."""

    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as listing:
            entries = sorted(listing, key=lambda item: item.name.encode("utf-8"))
        subdirs: list[Path] = []
        for entry in entries:
            entry_path = Path(entry.path)
            yield entry_path
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(entry_path)
        stack.extend(reversed(subdirs))


def collect_runtime_inventory(executable_source: Path) -> _RuntimeSpec:
    """Inspect a host Python executable and its adjacent ``libpython`` shared libraries."""

    try:
        resolved_exe = executable_source.resolve(strict=True)
    except OSError as exc:
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            f"python interpreter source {executable_source} cannot be resolved",
            executable=str(executable_source),
        ) from exc
    if not resolved_exe.is_file():
        raise refuse(
            RefusalCode.ENVIRONMENT_DIVERGENCE,
            f"python interpreter source {resolved_exe} is not a regular file",
            executable=str(resolved_exe),
        )

    interpreter_rel = f"bin/{resolved_exe.name}"
    sources: dict[str, Path] = {interpreter_rel: resolved_exe}
    file_entries: dict[str, str] = {interpreter_rel: file_sha256(resolved_exe)}
    link_entries: dict[str, str] = {}

    lib_dir = resolved_exe.parent.parent / "lib"
    if lib_dir.is_dir():
        resolved_lib_dir = lib_dir.resolve()
        with os.scandir(lib_dir) as listing:
            candidates = sorted(listing, key=lambda item: item.name.encode("utf-8"))
        for entry in candidates:
            if not _SHARED_LIBPYTHON_RE.match(entry.name):
                continue
            entry_path = Path(entry.path)
            rel = f"lib/{entry.name}"
            if entry.is_symlink():
                try:
                    resolved_lib = entry_path.resolve(strict=True)
                except OSError:
                    continue
                if not resolved_lib.is_file():
                    continue
                if resolved_lib.parent == resolved_lib_dir and _SHARED_LIBPYTHON_RE.match(
                    resolved_lib.name
                ):
                    link_entries[rel] = resolved_lib.name
                    target_rel = f"lib/{resolved_lib.name}"
                    if target_rel not in file_entries:
                        sources[target_rel] = resolved_lib
                        file_entries[target_rel] = file_sha256(resolved_lib)
                else:
                    sources[rel] = resolved_lib
                    file_entries[rel] = file_sha256(resolved_lib)
            elif entry.is_file(follow_symlinks=False):
                if rel not in file_entries:
                    sources[rel] = entry_path
                    file_entries[rel] = file_sha256(entry_path)

    files = tuple(
        SealFileEntry(path=path, sha256=digest)
        for path, digest in sorted(file_entries.items(), key=lambda item: item[0].encode("utf-8"))
    )
    links = tuple(
        SealLinkEntry(path=path, target=target)
        for path, target in sorted(link_entries.items(), key=lambda item: item[0].encode("utf-8"))
    )
    digest = compute_runtime_digest(interpreter_rel, files, links)
    record = SharedRuntimeRecord(
        digest=digest,
        interpreter=interpreter_rel,
        files=files,
        links=links,
    )
    verify_runtime_loader_layout(sources, record)
    return _RuntimeSpec(record=record, sources=sources)


def _check_internal_symlink(
    root: Path,
    link: Path,
    *,
    allowed_external_link: str | None = None,
    allowed_external_target: Path | None = None,
    code: RefusalCode = RefusalCode.ENVIRONMENT_DIVERGENCE,
) -> str:
    """Validate that ``link`` stays inside ``root`` (stopping at ``allowed_external_link``)."""

    raw_first = os.readlink(link)
    try:
        _validate_relative_link_target(raw_first)
    except ValueError as exc:
        raise refuse(
            code,
            "execution seal cannot pin an external or absolute link",
            path=link.relative_to(root).as_posix(),
            target=raw_first,
        ) from exc

    current_parts = list(link.relative_to(root).parts)
    seen: set[str] = set()
    hops = 0

    while True:
        current_rel = "/".join(current_parts)
        if allowed_external_link is not None and current_rel == allowed_external_link:
            ext_path = root.joinpath(*current_parts)
            if not ext_path.is_symlink():
                raise refuse(
                    code,
                    "declared runtime link is not a symlink",
                    path=current_rel,
                )
            try:
                resolved_ext = ext_path.resolve(strict=True)
            except OSError as exc:
                raise refuse(
                    code,
                    "declared runtime link target is missing",
                    path=current_rel,
                ) from exc
            if allowed_external_target is not None and resolved_ext != allowed_external_target:
                raise refuse(
                    code,
                    "declared runtime link resolves to an unexpected target",
                    path=current_rel,
                    expected=str(allowed_external_target),
                    actual=str(resolved_ext),
                )
            return raw_first

        current_path = root.joinpath(*current_parts)
        if not current_path.is_symlink():
            if not current_path.exists():
                raise refuse(
                    code,
                    "execution seal cannot pin a dangling link",
                    path=link.relative_to(root).as_posix(),
                )
            try:
                resolved = current_path.resolve(strict=True)
            except OSError as exc:
                raise refuse(
                    code,
                    "execution seal cannot resolve link target",
                    path=link.relative_to(root).as_posix(),
                ) from exc
            if not resolved.is_relative_to(root):
                raise refuse(
                    code,
                    "execution seal cannot pin an external link",
                    path=link.relative_to(root).as_posix(),
                )
            return raw_first

        if current_rel in seen or hops >= _MAX_SYMLINK_DEPTH:
            raise refuse(
                code,
                "execution seal cannot pin a cyclic link",
                path=link.relative_to(root).as_posix(),
            )
        seen.add(current_rel)
        hops += 1

        hop_target = os.readlink(current_path)
        try:
            _validate_relative_link_target(hop_target)
        except ValueError as exc:
            raise refuse(
                code,
                "execution seal cannot pin an external or absolute link",
                path=link.relative_to(root).as_posix(),
                target=hop_target,
            ) from exc

        base = current_parts[:-1]
        pending = list(hop_target.split("/"))
        while pending:
            part = pending.pop(0)
            if part in {"", "."}:
                continue
            if part == "..":
                if not base:
                    raise refuse(
                        code,
                        "execution seal cannot pin an external link",
                        path=link.relative_to(root).as_posix(),
                        target=hop_target,
                    )
                base.pop()
                continue
            base.append(part)
            if pending:
                intermediate = root.joinpath(*base)
                if intermediate.is_symlink():
                    inter_rel = "/".join(base)
                    if allowed_external_link is not None and inter_rel == allowed_external_link:
                        raise refuse(
                            code,
                            "execution seal cannot traverse through the runtime link",
                            path=link.relative_to(root).as_posix(),
                        )
                    if hops >= _MAX_SYMLINK_DEPTH:
                        raise refuse(
                            code,
                            "execution seal cannot pin a cyclic link",
                            path=link.relative_to(root).as_posix(),
                        )
                    hops += 1
                    inter_target = os.readlink(intermediate)
                    try:
                        _validate_relative_link_target(inter_target)
                    except ValueError as exc:
                        raise refuse(
                            code,
                            "execution seal cannot pin an external or absolute link",
                            path=link.relative_to(root).as_posix(),
                            target=inter_target,
                        ) from exc
                    base.pop()
                    pending = [*inter_target.split("/"), *pending]

        if not base:
            return raw_first
        current_parts = base


def verify_shared_runtime_dir(
    runtime_root: Path,
    expected: SharedRuntimeRecord,
    *,
    shared_runtime_dir: Path | None,
    check_dirname: bool = True,
    code: RefusalCode = RefusalCode.ENVIRONMENT_DIVERGENCE,
) -> Path:
    """Verify a content-addressed read-only Python runtime directory against ``expected``."""

    if shared_runtime_dir is None:
        raise refuse(
            code,
            "v4 shared runtime verification requires an explicit trusted shared_runtime_dir",
            reason="missing_shared_runtime_dir",
        )
    ensure_private_dir(shared_runtime_dir, label="shared runtime root")
    trusted_parent = shared_runtime_dir.resolve(strict=True)

    if runtime_root.is_symlink() or not runtime_root.is_dir():
        raise refuse(
            code,
            f"shared runtime directory {runtime_root} is absent or not a real directory",
            runtime_root=str(runtime_root),
        )

    resolved_root = runtime_root.resolve(strict=True)
    if check_dirname and resolved_root.name != expected.dirname:
        raise refuse(
            code,
            "shared runtime directory name does not match its content digest",
            runtime_root=str(resolved_root),
            expected_dirname=expected.dirname,
        )
    if resolved_root.parent != trusted_parent:
        raise refuse(
            code,
            "shared runtime directory lies outside the configured shared runtime root",
            runtime_root=str(resolved_root),
            shared_runtime_dir=str(trusted_parent),
        )

    expected_digest = compute_runtime_digest(expected.interpreter, expected.files, expected.links)
    if expected.digest != expected_digest:
        raise refuse(
            code,
            "shared runtime digest does not match its declared inventory",
            expected=expected_digest,
            actual=expected.digest,
        )

    root_stat = resolved_root.lstat()
    if root_stat.st_uid != os.getuid():
        raise refuse(
            code,
            f"shared runtime directory {resolved_root} is not owned by the current user",
            runtime_root=str(resolved_root),
            owner_uid=root_stat.st_uid,
            current_uid=os.getuid(),
        )

    allowed_dirs: set[str] = set()
    for rel_path in (
        *(item.path for item in expected.files),
        *(item.path for item in expected.links),
    ):
        parts = rel_path.split("/")
        for depth in range(1, len(parts)):
            allowed_dirs.add("/".join(parts[:depth]))

    observed_files: dict[str, os.stat_result] = {}
    observed_links: dict[str, str] = {}
    observed_dirs: dict[str, os.stat_result] = {}

    try:
        entries = list(iter_tree_entries(resolved_root))
    except OSError as exc:
        raise refuse(
            code,
            f"shared runtime directory {resolved_root} is not readable or traversable",
            runtime_root=str(resolved_root),
        ) from exc

    for entry in entries:
        rel = entry.relative_to(resolved_root).as_posix()
        st = entry.lstat()
        if stat.S_ISLNK(st.st_mode):
            observed_links[rel] = _check_internal_symlink(resolved_root, entry, code=code)
        elif stat.S_ISREG(st.st_mode):
            if st.st_nlink != 1:
                raise refuse(
                    code,
                    "shared runtime files must not share hard links",
                    path=rel,
                    nlink=st.st_nlink,
                )
            observed_files[rel] = st
        elif stat.S_ISDIR(st.st_mode):
            observed_dirs[rel] = st
        else:
            raise refuse(
                code,
                "shared runtime contains a special file",
                path=rel,
            )

    declared_files = {item.path: item.sha256 for item in expected.files}
    declared_links = {item.path: item.target for item in expected.links}
    if (
        set(observed_files) != set(declared_files)
        or observed_links != declared_links
        or set(observed_dirs) != allowed_dirs
    ):
        raise refuse(
            code,
            "shared runtime inventory differs from sealed runtime pin",
            runtime_root=str(resolved_root),
        )

    # Check content digests before mode bits so byte tampering is always
    # reported clearly even if write bits were left set after modification.
    for item in expected.files:
        try:
            actual_sha = file_sha256(resolved_root / item.path)
        except OSError as exc:
            raise refuse(
                code,
                f"shared runtime file {item.path} is unreadable",
                path=item.path,
            ) from exc
        if actual_sha != item.sha256:
            raise refuse(
                code,
                "shared runtime file digest does not reproduce",
                path=item.path,
                expected=item.sha256,
                actual=actual_sha,
            )

    for rel, st in observed_files.items():
        actual_mode = stat.S_IMODE(st.st_mode)
        if rel == expected.interpreter:
            if actual_mode != RUNTIME_INTERPRETER_MODE:
                raise refuse(
                    code,
                    "shared runtime interpreter mode must be 0o500 (read-only executable)",
                    path=rel,
                    expected_mode=oct(RUNTIME_INTERPRETER_MODE),
                    mode=oct(actual_mode),
                )
        elif actual_mode != RUNTIME_LIBRARY_MODE:
            raise refuse(
                code,
                "shared runtime library mode must be 0o400 (read-only non-executable)",
                path=rel,
                expected_mode=oct(RUNTIME_LIBRARY_MODE),
                mode=oct(actual_mode),
            )

    root_mode = stat.S_IMODE(root_stat.st_mode)
    if root_mode != RUNTIME_DIR_MODE:
        raise refuse(
            code,
            "shared runtime directory mode must be 0o500 (read-only single-user)",
            runtime_root=str(resolved_root),
            expected_mode=oct(RUNTIME_DIR_MODE),
            mode=oct(root_mode),
        )
    for rel, st in observed_dirs.items():
        dir_mode = stat.S_IMODE(st.st_mode)
        if dir_mode != RUNTIME_DIR_MODE:
            raise refuse(
                code,
                "shared runtime subdirectory mode must be 0o500 (read-only single-user)",
                path=rel,
                expected_mode=oct(RUNTIME_DIR_MODE),
                mode=oct(dir_mode),
            )

    verify_runtime_loader_layout(
        {item.path: resolved_root / item.path for item in expected.files},
        expected,
        code=code,
    )

    return resolved_root


@contextmanager
def _runtime_lock(shared_runtime_dir: Path, dirname: str) -> Iterator[None]:
    lock_path = shared_runtime_dir / f"{dirname}.lock"
    handle = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)


def ensure_shared_runtime(
    executable_source: Path,
    shared_runtime_dir: Path,
) -> tuple[Path, SharedRuntimeRecord]:
    """Store ``executable_source`` and its ``libpython`` once under ``shared_runtime_dir``.

    Returns ``(runtime_root, record)``. The runtime directory and its files are
    read-only (``0500``), content-addressed by canonical digest, written into a
    staging directory, verified, and atomically renamed under a per-digest lock.
    """

    ensure_private_dir(shared_runtime_dir, label="shared runtime root")
    spec = collect_runtime_inventory(executable_source)
    record = spec.record
    runtime_root = shared_runtime_dir / record.dirname

    if runtime_root.exists():
        try:
            verified = verify_shared_runtime_dir(
                runtime_root, record, shared_runtime_dir=shared_runtime_dir
            )
            return verified, record
        except RefusalError:
            pass

    resolved_exe = executable_source.resolve(strict=True)
    with _runtime_lock(shared_runtime_dir, record.dirname):
        needs_replace = False
        if runtime_root.exists() or runtime_root.is_symlink():
            try:
                verified = verify_shared_runtime_dir(
                    runtime_root, record, shared_runtime_dir=shared_runtime_dir
                )
                return verified, record
            except RefusalError:
                if (
                    runtime_root.exists()
                    and not runtime_root.is_symlink()
                    and resolved_exe.is_relative_to(runtime_root.resolve())
                ):
                    raise
                needs_replace = True

        # Stage and verify the full replacement BEFORE replacing runtime_root so
        # failed repairs leave any existing directory untouched and concurrent
        # readers never observe a half-removed runtime directory.
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(shared_runtime_dir)))
        try:
            os.chmod(staging, 0o700)
            created_dirs: set[Path] = set()
            for entry in record.files:
                dest = staging / entry.path
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                parent = dest.parent
                while parent != staging:
                    created_dirs.add(parent)
                    parent = parent.parent
                shutil.copy2(spec.sources[entry.path], dest)
                file_mode = (
                    RUNTIME_INTERPRETER_MODE
                    if entry.path == record.interpreter
                    else RUNTIME_LIBRARY_MODE
                )
                os.chmod(dest, file_mode)
            for link in record.links:
                dest = staging / link.path
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                parent = dest.parent
                while parent != staging:
                    created_dirs.add(parent)
                    parent = parent.parent
                os.symlink(link.target, dest)
            for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
                os.chmod(directory, RUNTIME_DIR_MODE)
            os.chmod(staging, RUNTIME_DIR_MODE)
            verify_shared_runtime_dir(
                staging,
                record,
                shared_runtime_dir=shared_runtime_dir,
                check_dirname=False,
            )
            if needs_replace:
                atomic_replace_dir(staging, runtime_root, parent=shared_runtime_dir)
            else:
                try:
                    os.rename(staging, runtime_root)
                except OSError as exc:
                    if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                        raise
                    rmtree_readonly(staging)
        except Exception:
            rmtree_readonly(staging)
            raise

    verified = verify_shared_runtime_dir(
        runtime_root, record, shared_runtime_dir=shared_runtime_dir
    )
    return verified, record


def parse_execution_seal(
    seal_path: Path,
    *,
    code: RefusalCode = RefusalCode.ENVIRONMENT_DIVERGENCE,
) -> ExecutionSealV2 | ExecutionSealV3 | ExecutionSealV4:
    """Read, check canonical JSON, and validate a v2, v3, or v4 execution seal."""

    raw = read_regular_single_link_file(seal_path, code=code, label="execution seal")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise refuse(
            code,
            f"execution seal at {seal_path} is unreadable or malformed",
            seal_path=str(seal_path),
        ) from exc
    if not isinstance(parsed, dict) or canonical_json(parsed) != raw:
        raise refuse(
            code,
            f"execution seal at {seal_path} is not canonical JSON",
            seal_path=str(seal_path),
        )
    tag = parsed.get("tag")
    try:
        if tag == SEAL_TAG_V2:
            return ExecutionSealV2.model_validate(parsed)
        if tag == SEAL_TAG_V3:
            return ExecutionSealV3.model_validate(parsed)
        if tag == SEAL_TAG_V4:
            return ExecutionSealV4.model_validate(parsed)
    except ValueError as exc:
        raise refuse(
            code,
            f"execution seal at {seal_path} is invalid: {exc}",
            seal_path=str(seal_path),
        ) from exc
    raise refuse(
        code,
        f"execution seal at {seal_path} carries an unsupported tag {tag!r}",
        seal_path=str(seal_path),
        tag=tag,
        reason="unsupported_seal_format",
    )


def resolve_sealed_runtime_root(
    env_root: Path,
    runtime: SharedRuntimePin,
    *,
    code: RefusalCode = RefusalCode.ENVIRONMENT_DIVERGENCE,
) -> tuple[Path, Path]:
    """Resolve ``runtime.link_path`` to ``(runtime_root, resolved_interpreter)``."""

    link_path = env_root / runtime.link_path
    if not link_path.is_symlink():
        raise refuse(
            code,
            "sealed runtime link_path is missing or not a symlink",
            path=runtime.link_path,
        )
    actual_target = os.readlink(link_path)
    if actual_target != runtime.target:
        raise refuse(
            code,
            "sealed runtime symlink target differs from execution seal",
            path=runtime.link_path,
            expected=runtime.target,
            actual=actual_target,
        )
    try:
        resolved_interpreter = link_path.resolve(strict=True)
    except OSError as exc:
        raise refuse(
            code,
            "sealed runtime interpreter target is missing",
            path=runtime.link_path,
            target=runtime.target,
        ) from exc

    lexical_target = Path(os.path.normpath(os.path.join(link_path.parent, runtime.target)))
    if lexical_target != resolved_interpreter:
        raise refuse(
            code,
            "sealed runtime link must not traverse an intermediate symlink",
            path=runtime.link_path,
            target=runtime.target,
            resolved=str(resolved_interpreter),
        )

    interp_parts = tuple(runtime.interpreter.split("/"))
    if len(resolved_interpreter.parts) <= len(interp_parts) or (
        resolved_interpreter.parts[-len(interp_parts) :] != interp_parts
    ):
        raise refuse(
            code,
            "sealed runtime interpreter path does not match declared relative path",
            interpreter=runtime.interpreter,
            resolved=str(resolved_interpreter),
        )
    runtime_root = resolved_interpreter
    for _ in interp_parts:
        runtime_root = runtime_root.parent
    return runtime_root, resolved_interpreter


def scan_environment_tree(
    env_root: Path,
    *,
    runtime: SharedRuntimePin | None,
    resolved_runtime_interpreter: Path | None,
    allow_readonly_hardlinks: bool = False,
    code: RefusalCode = RefusalCode.ENVIRONMENT_DIVERGENCE,
) -> tuple[list[str], dict[str, str]]:
    """Scan ``env_root`` into sorted regular-file paths and internal relative links."""

    seal_path = env_root / EXECUTION_SEAL_FILENAME
    cache_seal_path = env_root / CACHE_SEAL_FILENAME
    runtime_link = runtime.link_path if runtime is not None else None
    saw_runtime_link = False
    observed_files: list[str] = []
    observed_links: dict[str, str] = {}

    for entry in iter_tree_entries(env_root):
        if entry in (seal_path, cache_seal_path):
            meta_stat = entry.lstat()
            if not stat.S_ISREG(meta_stat.st_mode) or meta_stat.st_nlink != 1:
                raise refuse(
                    code,
                    f"seal file {entry.name} must be a singly-linked regular file",
                    path=entry.relative_to(env_root).as_posix(),
                )
            continue
        rel = entry.relative_to(env_root).as_posix()
        st = entry.lstat()
        if stat.S_ISLNK(st.st_mode):
            if runtime is not None and rel == runtime_link:
                actual_target = os.readlink(entry)
                if actual_target != runtime.target:
                    raise refuse(
                        code,
                        "sealed runtime symlink target differs from execution seal",
                        path=rel,
                        expected=runtime.target,
                        actual=actual_target,
                    )
                try:
                    resolved = entry.resolve(strict=True)
                except OSError as exc:
                    raise refuse(
                        code,
                        "sealed runtime interpreter target is missing",
                        path=rel,
                    ) from exc
                if (
                    resolved_runtime_interpreter is not None
                    and resolved != resolved_runtime_interpreter
                ):
                    raise refuse(
                        code,
                        "sealed runtime symlink resolves to an unexpected interpreter",
                        path=rel,
                    )
                saw_runtime_link = True
                continue
            observed_links[rel] = _check_internal_symlink(
                env_root,
                entry,
                allowed_external_link=runtime_link,
                allowed_external_target=resolved_runtime_interpreter,
                code=code,
            )
        elif stat.S_ISREG(st.st_mode):
            if st.st_nlink != 1 and (not allow_readonly_hardlinks or bool(st.st_mode & 0o222)):
                raise refuse(
                    code,
                    "installation files must not share mutable hard links",
                    path=rel,
                    nlink=st.st_nlink,
                )
            observed_files.append(rel)
        elif not stat.S_ISDIR(st.st_mode):
            raise refuse(
                code,
                "installation contains a special file",
                path=rel,
            )

    if runtime is not None and not saw_runtime_link:
        raise refuse(
            code,
            "sealed runtime link_path is absent from the environment",
            path=runtime.link_path,
        )

    observed_files.sort(key=str.encode)
    return observed_files, observed_links


def verify_v2_seal_entries(
    env_root: Path,
    seal: ExecutionSealV2,
    observed_files: set[str],
    observed_links: dict[str, str],
    *,
    check_digests: bool,
    code: RefusalCode,
) -> None:
    """Verify frozen legacy v2 seal entries (regular files and internal file symlinks)."""

    v2_file_paths = set(observed_files)
    for rel_link in observed_links:
        target_path = (env_root / rel_link).resolve(strict=True)
        if target_path.is_file():
            v2_file_paths.add(rel_link)
    declared = {item.path: item.sha256 for item in seal.files}
    if set(declared) != v2_file_paths:
        raise refuse(
            code,
            "legacy v2 execution seal inventory differs from environment",
            env_path=str(env_root),
        )
    if "uv.lock" in declared and declared["uv.lock"] != seal.lock_sha256:
        raise refuse(
            code,
            "uv.lock digest does not match legacy v2 execution seal",
            env_path=str(env_root),
        )
    if check_digests:
        for item in seal.files:
            actual_sha = file_sha256(env_root / item.path)
            if actual_sha != item.sha256:
                raise refuse(
                    code,
                    "installation file digest does not reproduce",
                    path=item.path,
                    expected=item.sha256,
                    actual=actual_sha,
                )


def verify_execution_seal_links_and_runtime(
    env_path: Path,
    *,
    expected_materialization_digest: str | None = None,
    shared_runtime_dir: Path | None = None,
    allow_readonly_hardlinks: bool = False,
    code: RefusalCode = RefusalCode.CACHE_INTEGRITY,
) -> ExecutionSealV2 | ExecutionSealV3 | ExecutionSealV4:
    """Verify digest match, symlink containment, coverage, and any pinned v4 shared runtime.

    Intended for callers like :class:`MaterializationCache` that have already
    verified every regular file's bytes inside ``env_path`` via ``tree_digest``
    and now need external-link containment plus full SHA-256 verification of the
    pinned shared runtime directory without double-hashing ``site-packages``.
    """

    env_root = env_path.resolve(strict=True)
    seal = parse_execution_seal(env_root / EXECUTION_SEAL_FILENAME, code=code)
    if (
        expected_materialization_digest is not None
        and seal.materialization_digest != expected_materialization_digest
    ):
        raise refuse(
            code,
            "execution seal materialization digest differs from requested digest",
            expected=expected_materialization_digest,
            actual=seal.materialization_digest,
        )
    runtime_pin: SharedRuntimePin | None = None
    resolved_interpreter: Path | None = None
    if isinstance(seal, ExecutionSealV4):
        runtime_pin = seal.runtime
        runtime_root, resolved_interpreter = resolve_sealed_runtime_root(
            env_root, runtime_pin, code=code
        )
        verify_shared_runtime_dir(
            runtime_root,
            runtime_pin,
            shared_runtime_dir=shared_runtime_dir,
            code=code,
        )
    observed_files, observed_links = scan_environment_tree(
        env_root,
        runtime=runtime_pin,
        resolved_runtime_interpreter=resolved_interpreter,
        allow_readonly_hardlinks=allow_readonly_hardlinks,
        code=code,
    )
    if isinstance(seal, ExecutionSealV2):
        verify_v2_seal_entries(
            env_root,
            seal,
            set(observed_files),
            observed_links,
            check_digests=True,
            code=code,
        )
        return seal
    if observed_files != [item.path for item in seal.files] or observed_links != {
        item.path: item.target for item in seal.links
    }:
        raise refuse(
            code,
            "execution seal inventory coverage differs from environment",
            env_path=str(env_root),
        )
    return seal
