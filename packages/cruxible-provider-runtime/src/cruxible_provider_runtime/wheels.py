"""Read transferred wheel metadata without importing provider code."""

from __future__ import annotations

import csv
import hashlib
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from email.parser import BytesParser
from importlib.metadata import PathDistribution
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from .registration import RegistrationBundle, registration_from_distribution
from .resolution import ResolvedDistribution

MAX_ENTRIES = 4096
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200.0


def _member_chunks(archive: ZipFile, item: ZipInfo) -> Iterator[bytes]:
    """Check the declared size early and enforce the limits again as bytes arrive."""

    def check(size: int) -> None:
        if size > MAX_MEMBER_BYTES:
            raise ValueError("wheel member exceeds its size limit")
        if size > item.compress_size * MAX_COMPRESSION_RATIO:
            raise ValueError("wheel member exceeds its compression ratio limit")

    # zipfile bounds inflate for deflate. Its other decompressors may produce
    # an entire block before honoring the requested read size.
    if item.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise ValueError("wheel uses unsupported compression")
    check(item.file_size)
    size = 0
    with archive.open(item) as source:
        while chunk := source.read(65536):
            size += len(chunk)
            check(size)
            yield chunk
    if size != item.file_size:
        raise ValueError("wheel member size differs from its metadata")


def _check_metadata(archive: ZipFile, path: Path) -> tuple[str, str]:
    name, version, _build, _tags = parse_wheel_filename(path.name)
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES:
        raise ValueError("wheel exceeds its entry count limit")
    metadata = [item for item in entries if item.filename.endswith(".dist-info/METADATA")]
    if len(metadata) != 1:
        raise ValueError("wheel must carry exactly one distribution metadata record")
    record = BytesParser().parsebytes(b"".join(_member_chunks(archive, metadata[0])))
    if canonicalize_name(record["Name"]) != name or Version(record["Version"]) != version:
        raise ValueError("wheel filename and distribution metadata disagree")
    return str(name), str(version)


def wheel_pin(path: Path) -> ResolvedDistribution:
    with ZipFile(path) as archive:
        name, version = _check_metadata(archive, path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return ResolvedDistribution(
        name=name,
        version=version,
        kind="wheel",
        filename=path.name,
        artifact_id="sha256:" + digest,
        url=path.resolve().as_uri(),
    )


def _check_record(metadata: Path, members: set[str]) -> None:
    # PathDistribution.files can consult the filesystem for each RECORD
    # entry. Restrict that lookup to the members we actually extracted.
    record = metadata / "RECORD"
    if not record.is_file():
        raise ValueError("provider wheel has no RECORD")
    try:
        with record.open(encoding="utf-8", newline="") as stream:
            for number, row in enumerate(csv.reader(stream), start=1):
                if number > MAX_ENTRIES or len(row) != 3 or row[0] not in members:
                    raise ValueError("wheel RECORD must name only extracted members")
    except csv.Error as exc:
        raise ValueError("invalid wheel RECORD") from exc


@contextmanager
def wheel_registration(path: Path) -> Iterator[RegistrationBundle]:
    """Inspect one wheel's data in disposable storage; execute no entry point."""
    with TemporaryDirectory(prefix="cruxible-wheel-") as temporary, ZipFile(path) as archive:
        _check_metadata(archive, path)
        root = Path(temporary)
        seen: set[str] = set()
        total = 0
        if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES:
            raise ValueError("provider wheel metadata inspection exceeds its unpacked size limit")
        for item in archive.infolist():
            member = PurePosixPath(item.filename)
            if (
                not member.parts
                or member.is_absolute()
                or ".." in member.parts
                or "\\" in item.filename
                or str(member) in seen
                or stat.S_ISLNK(item.external_attr >> 16)
            ):
                raise ValueError("wheel contains an unsafe or duplicate member")
            seen.add(str(member))
            destination = root.joinpath(*member.parts)
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("xb") as output:
                    for chunk in _member_chunks(archive, item):
                        total += len(chunk)
                        if total > MAX_UNPACKED_BYTES:
                            raise ValueError("provider wheel exceeds its unpacked size limit")
                        output.write(chunk)
        metadata = tuple(root.glob("*.dist-info"))
        if len(metadata) != 1:
            raise ValueError("wheel must carry exactly one top-level distribution")
        _check_record(metadata[0], seen)
        yield registration_from_distribution(PathDistribution(metadata[0]))
