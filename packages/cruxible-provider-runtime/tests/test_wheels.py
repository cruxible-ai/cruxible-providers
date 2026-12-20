"""Inspection limits apply to both metadata pins and provider registrations."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest
from cruxible_provider_runtime import wheels

METADATA = "sample-1.0.dist-info/METADATA"
RECORD = b"Metadata-Version: 2.1\nName: sample\nVersion: 1.0\n"


def _wheel(tmp_path: Path, metadata: bytes = RECORD) -> Path:
    path = tmp_path / "sample-1.0-py3-none-any.whl"
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(METADATA, metadata)
    return path


def test_wheel_pin_streams_the_file_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _wheel(tmp_path)
    expected = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(ZipFile, "read", lambda *args: pytest.fail("unbounded archive read"))
    monkeypatch.setattr(Path, "read_bytes", lambda *args: pytest.fail("unbounded wheel read"))
    assert wheels.wheel_pin(path).artifact_id == expected


def test_wheel_entry_limit(tmp_path: Path) -> None:
    path = _wheel(tmp_path)
    with ZipFile(path, "a") as archive:
        for i in range(wheels.MAX_ENTRIES):
            archive.writestr(f"file-{i}", b"")
    with pytest.raises(ValueError, match="entry count"):
        wheels.wheel_pin(path)
    with pytest.raises(ValueError, match="entry count"), wheels.wheel_registration(path):
        pytest.fail("excess entries were accepted")


@pytest.mark.parametrize("member", [METADATA, "sample/data"])
def test_compression_ratio_is_bounded(tmp_path: Path, member: str) -> None:
    body = b"x" * 100_000
    if member == METADATA:
        path = _wheel(tmp_path, RECORD + body)
        with pytest.raises(ValueError, match="compression ratio"):
            wheels.wheel_pin(path)
    else:
        path = _wheel(tmp_path)
        with ZipFile(path, "a", compression=ZIP_DEFLATED) as archive:
            archive.writestr(member, body)
    with pytest.raises(ValueError, match="compression ratio"), wheels.wheel_registration(path):
        pytest.fail("excess compression ratio was accepted")


@pytest.mark.parametrize("limit", ["member", "total", "metadata"])
def test_stream_limits_do_not_trust_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    path = _wheel(tmp_path)
    with ZipFile(path, "a") as archive:
        archive.writestr("sample/file", b"x" * 1024)
    target = METADATA if limit == "metadata" else "sample/file"
    original = ZipFile.open

    class Oversized(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert size == 65536
            return super().read(size)

    def open_member(self: ZipFile, item: ZipInfo, *args: Any, **kwargs: Any) -> Any:
        if item.filename == target:
            return Oversized(b"x" * 65537)
        return original(self, item, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", open_member)
    monkeypatch.setattr(wheels, "MAX_COMPRESSION_RATIO", 10000)
    if limit == "total":
        monkeypatch.setattr(wheels, "MAX_UNPACKED_BYTES", 65536 + len(RECORD))
    else:
        monkeypatch.setattr(wheels, "MAX_MEMBER_BYTES", 65536)
    if limit == "metadata":
        with pytest.raises(ValueError, match="member exceeds its size"):
            wheels.wheel_pin(path)
    else:
        message = "unpacked size" if limit == "total" else "member exceeds its size"
        with pytest.raises(ValueError, match=message), wheels.wheel_registration(path):
            pytest.fail("accepted a stream longer than its limit")


@pytest.mark.parametrize(
    "entry", ["../other/registration.json", "/other/registration.json", "absent/registration.json"]
)
def test_wheel_record_can_only_reference_extracted_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    path = _wheel(tmp_path)
    with ZipFile(path, "a") as archive:
        archive.writestr("sample-1.0.dist-info/RECORD", f"{entry},,\n")
    monkeypatch.setattr(wheels, "PathDistribution", lambda *_: pytest.fail("unchecked RECORD"))
    with pytest.raises(ValueError, match="extracted members"), wheels.wheel_registration(path):
        pytest.fail("accepted a path outside the wheel")


def test_wheel_record_has_a_row_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _wheel(tmp_path)
    with ZipFile(path, "a") as archive:
        archive.writestr("sample-1.0.dist-info/RECORD", f"{METADATA},,\n" * 3)
    monkeypatch.setattr(wheels, "MAX_ENTRIES", 2)
    with pytest.raises(ValueError, match="RECORD"), wheels.wheel_registration(path):
        pytest.fail("unbounded RECORD rows")


@pytest.mark.parametrize("name", [".", "./"])
def test_wheel_member_must_name_a_path_below_the_root(tmp_path: Path, name: str) -> None:
    path = _wheel(tmp_path)
    with ZipFile(path, "a") as archive:
        archive.writestr(name, b"")
    with (
        pytest.raises(ValueError, match="unsafe or duplicate member"),
        wheels.wheel_registration(path),
    ):
        pytest.fail("accepted an empty member path")
