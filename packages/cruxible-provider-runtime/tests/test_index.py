"""Pinned-index retrieval: pinned indexes, redirects, hashes, air-gapped mode.

No test here touches the network. The index is a fake whose whole job is to
misbehave in the four ways the contract names.
"""

from __future__ import annotations

import pytest
from cruxible_provider_runtime.canonical import sha256_hex
from cruxible_provider_runtime.errors import RefusalCode, RefusalError
from cruxible_provider_runtime.index import ArtifactFetcher, IndexConfig
from cruxible_provider_runtime.resolution import ResolvedDistribution
from cruxible_provider_runtime.testing import FakeIndexTransport

INDEX = "https://index.example/simple"
URL = f"{INDEX}/leaf/leaf-1.0.0-py3-none-any.whl"
BODY = b"wheel bytes"


def _distribution(url: str = URL, sha256: str | None = None) -> ResolvedDistribution:
    return ResolvedDistribution(
        name="leaf",
        version="1.0.0",
        artifact_id=sha256 or sha256_hex(BODY),
        kind="wheel",
        filename="leaf-1.0.0-py3-none-any.whl",
        url=url,
    )


def test_matching_artifact_is_returned() -> None:
    fetcher = ArtifactFetcher(
        IndexConfig(index_urls=(INDEX,)), FakeIndexTransport(files={URL: BODY})
    )
    assert fetcher.fetch(_distribution()) == BODY


def test_url_outside_the_pinned_index_refuses() -> None:
    fetcher = ArtifactFetcher(
        IndexConfig(index_urls=(INDEX,)),
        FakeIndexTransport(files={"https://elsewhere.example/leaf.whl": BODY}),
    )
    with pytest.raises(RefusalError) as exc:
        fetcher.fetch(_distribution(url="https://elsewhere.example/leaf.whl"))
    assert exc.value.code is RefusalCode.INDEX_NOT_PINNED


def test_prefix_confusion_does_not_count_as_pinned() -> None:
    """``https://index.example.evil/`` must not match ``https://index.example``."""

    fetcher = ArtifactFetcher(IndexConfig(index_urls=("https://index.example",)))
    assert not fetcher.config.covers("https://index.example.evil/leaf.whl")


def test_redirect_refuses_rather_than_being_followed() -> None:
    transport = FakeIndexTransport(
        files={URL: BODY}, redirects={URL: "https://elsewhere.example/leaf.whl"}
    )
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(INDEX,)), transport)
    with pytest.raises(RefusalError) as exc:
        fetcher.fetch(_distribution())
    assert exc.value.code is RefusalCode.INDEX_REDIRECT


def test_hash_mismatch_refuses() -> None:
    transport = FakeIndexTransport(files={URL: b"different bytes"})
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(INDEX,)), transport)
    with pytest.raises(RefusalError) as exc:
        fetcher.fetch(_distribution())
    assert exc.value.code is RefusalCode.ARTIFACT_HASH_MISMATCH


def test_air_gapped_never_fetches() -> None:
    transport = FakeIndexTransport(files={URL: BODY})
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(INDEX,), air_gapped=True), transport)
    with pytest.raises(RefusalError) as exc:
        fetcher.fetch(_distribution())
    assert exc.value.code is RefusalCode.AIR_GAPPED_CACHE_MISS
    assert transport.requested == [], "air-gapped mode must not touch the transport at all"


def test_missing_transport_refuses_rather_than_improvising() -> None:
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(INDEX,)))
    with pytest.raises(RefusalError) as exc:
        fetcher.fetch(_distribution())
    assert exc.value.code is RefusalCode.NETWORK_DISABLED


def test_non_200_refuses() -> None:
    transport = FakeIndexTransport(files={URL: BODY}, statuses={URL: 404})
    fetcher = ArtifactFetcher(IndexConfig(index_urls=(INDEX,)), transport)
    with pytest.raises(RefusalError) as exc:
        fetcher.fetch(_distribution())
    assert exc.value.code is RefusalCode.INDEX_NOT_PINNED


def test_index_config_requires_at_least_one_index() -> None:
    with pytest.raises(ValueError, match="at least one index"):
        IndexConfig(index_urls=())


def test_index_config_rejects_plain_http() -> None:
    with pytest.raises(ValueError, match="https or file"):
        IndexConfig(index_urls=("http://index.example/simple",))


@pytest.mark.parametrize(
    ("url", "covered"),
    [
        ("https://index.example/simple/leaf.whl", True),
        ("https://index.example:443/simple/leaf.whl", True),
        ("HTTPS://Index.Example/simple/leaf.whl", True),
        ("https://index.example/simple/nested/leaf.whl", True),
        ("https://index.example.evil/simple/leaf.whl", False),
        ("https://index.example/simple-evil/leaf.whl", False),
        ("https://index.example:8443/simple/leaf.whl", False),
        ("http://index.example/simple/leaf.whl", False),
        ("https://evil.example/https://index.example/simple/leaf.whl", False),
        ("not-a-url", False),
    ],
)
def test_coverage_is_an_origin_comparison_not_a_string_prefix(url: str, covered: bool) -> None:
    """String prefixes get case, default ports, and path segments wrong."""

    assert IndexConfig(index_urls=(INDEX,)).covers(url) is covered


@pytest.mark.parametrize(
    ("url", "covered"),
    [
        ("file:///srv/index/simple/provider/provider-1.0-py3-none-any.whl", True),
        ("file://localhost/srv/index/simple/provider-1.0-py3-none-any.whl", True),
        ("file:///srv/index/other/provider-1.0-py3-none-any.whl", False),
        ("https://index.example/simple/provider-1.0-py3-none-any.whl", False),
    ],
)
def test_a_pinned_local_index_covers_the_artifacts_under_it(url: str, covered: bool) -> None:
    """A ``file:`` index is a supported posture, so it has to be able to cover.

    A ``file:`` URL has no host in its ordinary spelling and ``localhost`` in its
    other one. Comparing raw hostnames made a pinned local index cover nothing,
    which turned every artifact under it into ``index_not_pinned`` -- a config
    the validator accepts and the fetcher could never use.
    """

    assert IndexConfig(index_urls=("file:///srv/index/simple",)).covers(url) is covered


@pytest.mark.parametrize("base", [INDEX, "file:///srv/index"])
@pytest.mark.parametrize(
    "segment", [".", "..", "%2e", ".%2E", "%2e%2e", "a%2fb", "%5C", "a\\b", "%252e%252e"]
)
def test_ambiguous_path_segments_are_never_covered(base: str, segment: str) -> None:
    config = IndexConfig(index_urls=(base,))
    assert not config.covers(f"{base}/{segment}/leaf.whl")
    with pytest.raises(ValueError, match="ambiguous index path"):
        IndexConfig(index_urls=(f"{base}/{segment}/",))


def test_ordinary_escaped_names_are_covered_but_invalid_ports_are_not() -> None:
    config = IndexConfig(index_urls=(INDEX,))
    assert config.covers(f"{INDEX}/a%20b/leaf-1%2E0.whl")
    assert not config.covers("https://index.example:bad/simple/leaf.whl")
