"""Drive the real streaming response path without a socket."""

from __future__ import annotations

import gzip
import zlib
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from cruxible_provider_runtime.egress import EgressRecorder
from cruxible_provider_runtime.errors import Declined
from cruxible_provider_web.http import RecordingClient, ResponseTooLarge


class _Body(httpx.SyncByteStream):
    def __init__(self, *chunks: bytes):
        self.chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks


def _read(encoding: str, *chunks: bytes, cap: int) -> bytes:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "gzip, deflate"
        return httpx.Response(200, headers={"content-encoding": encoding}, stream=_Body(*chunks))

    with RecordingClient(
        EgressRecorder(), timeout_seconds=1, transport=httpx.MockTransport(serve)
    ) as client:
        return client.get("https://example.com/", cap_bytes=cap).body


def test_inflate_is_bounded_before_the_first_byte_is_yielded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compressed = gzip.compress(b"a" * (1024 * 1024))
    cap = 2048
    assert len(compressed) < cap
    make_decoder = zlib.decompressobj
    limits = []

    class Decoder:
        def __init__(self, *args: Any, **kwargs: Any):
            self.decoder = make_decoder(*args, **kwargs)

        def decompress(self, data: bytes, max_length: int = 0) -> bytes:
            limits.append(max_length)
            assert 0 < max_length <= cap + 1
            return self.decoder.decompress(data, max_length)

    monkeypatch.setattr(zlib, "decompressobj", Decoder)
    with pytest.raises(ResponseTooLarge) as exc:
        _read("gzip", compressed, cap=cap)
    assert limits == [cap + 1]
    assert exc.value.read_bytes == cap + 1


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_split_stream_can_fill_the_limit_exactly(encoding: str) -> None:
    data = b"hello" * 30000
    raw = gzip.compress(data) if encoding == "gzip" else zlib.compress(data)
    assert _read(encoding, raw[:1], raw[1:-4], raw[-4:], cap=len(data)) == data
    with pytest.raises(ResponseTooLarge):
        _read(encoding, raw, cap=len(data) - 1)


def test_raw_limit_applies_even_if_decoded_body_is_small() -> None:
    raw = gzip.compress(b"abc")
    with pytest.raises(ResponseTooLarge):
        _read("gzip", raw[:-1], raw[-1:], cap=len(raw) - 1)
    with pytest.raises(ResponseTooLarge):
        _read("identity", b"abc", b"d", cap=3)


@pytest.mark.parametrize("encoding", ["br", "gzip, gzip", "identity, deflate", ""])
def test_only_one_supported_encoding_is_accepted(encoding: str) -> None:
    with pytest.raises(Declined, match="content encoding"):
        _read(encoding, b"data", cap=128)


@pytest.mark.parametrize(
    "raw", [b"invalid", gzip.compress(b"data")[:-1], gzip.compress(b"data") + b"x"]
)
def test_corrupt_or_incomplete_body_is_never_captured(raw: bytes) -> None:
    with pytest.raises(Declined, match="compressed HTTP"):
        _read("gzip", raw, cap=128)
