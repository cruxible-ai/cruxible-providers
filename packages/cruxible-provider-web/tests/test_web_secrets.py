"""Credential handling for the web plane.

The runtime's suite proves the delivery channel and the redactor. What is
plane-specific, and therefore tested here, is what the *adapter* does with the
material once it has it: put it on a request header, and nowhere else — not in
the output, not in the trace, not in the parameters it records, and not in the
query string, where it would end up in the instance's access log.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from cruxible_provider_runtime.egress import EgressRecorder
from cruxible_provider_runtime.protocol import Budgets
from cruxible_provider_runtime.provider_api import ProviderRunContext
from cruxible_provider_web.fetch import WebFetch
from cruxible_provider_web.http import HttpResponse, RecordingClient
from cruxible_provider_web.operations import (
    CREDENTIAL_UNAVAILABLE,
    PROVIDER_DECLINED,
    UNDECLARED_INSTANCE,
)
from cruxible_provider_web.search import CREDENTIAL_REF, SearxngSearch

BUDGETS = Budgets(wall_clock_seconds=30.0, output_bytes=1_000_000)
CREDENTIAL = "dummy-instance-token-c0ffee-do-not-use"
INSTANCE_ANSWER = '{"query": "x", "number_of_results": 0, "results": []}'


class _CapturingClient:
    """Records the headers and URL it was given, and answers from a canned body."""

    def __init__(self, body: str, content_type: str) -> None:
        self.body = body
        self.content_type = content_type
        self.urls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def __enter__(self) -> _CapturingClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def get(
        self, url: str, *, headers: Any = None, cap_bytes: int, same_origin_only: bool = False
    ) -> HttpResponse:
        del cap_bytes, same_origin_only
        self.urls.append(url)
        self.headers.append(dict(headers or {}))
        return HttpResponse(
            status_code=200,
            headers={"content-type": self.content_type},
            body=self.body if isinstance(self.body, bytes) else self.body.encode("utf-8"),
            final_url=url,
        )


def _context(operation: str, **overrides: Any) -> ProviderRunContext:
    fields: dict[str, Any] = {
        "run_id": "run-secrets",
        "operation": operation,
        "operation_signature_digest": "sha256:" + "aa" * 32,
        "build_digest": "sha256:" + "cc" * 32,
        "implementation_digest": "sha256:" + "bb" * 32,
        "input": {},
        "coordinates": {},
        "budgets": BUDGETS,
        "declared_endpoints": ("https://instance.example",),
        "capture_contract": None,
        "secrets": {},
        "egress": EgressRecorder(),
    }
    fields.update(overrides)
    return ProviderRunContext(**fields)


def test_the_instance_credential_travels_as_a_header_and_not_in_the_query() -> None:
    client = _CapturingClient(INSTANCE_ANSWER, "application/json")
    provider = SearxngSearch(client_factory=lambda recorder, *, url, timeout_seconds: client)  # type: ignore[arg-type,return-value]
    result = provider(
        _context(
            "search.web",
            input={"query": "tide gauge"},
            coordinates={"instance_url": "https://instance.example"},
            secrets={CREDENTIAL_REF: CREDENTIAL},
        )
    )
    assert result.status == "ok"
    assert client.headers[0]["authorization"] == CREDENTIAL
    # A credential in a query string is a credential in somebody's access log.
    assert CREDENTIAL not in client.urls[0]


def test_a_run_served_by_a_real_transport_is_not_labelled_as_a_replay() -> None:
    """The negative half of the replay label, on a path that actually succeeds.

    The full-loop suite asserts the label is present in the coordinate *and* on
    the trace whenever a packaged recording served a run. This is the other
    direction, and it needs a non-replayed run that still reaches ``ok``: the
    capturing client is one, because it answers from a canned body without being
    a packaged recording. A label emitted unconditionally rather than tracking
    the actual source would show up right here.
    """

    client = _CapturingClient(INSTANCE_ANSWER, "application/json")
    provider = SearxngSearch(client_factory=lambda recorder, *, url, timeout_seconds: client)  # type: ignore[arg-type,return-value]
    result = provider(
        _context(
            "search.web",
            input={"query": "tide gauge"},
            coordinates={"instance_url": "https://instance.example"},
        )
    )
    assert result.status == "ok"
    assert result.output is not None
    assert result.output["response"]["coordinate"]["source"] == "network"
    assert not [event for event in result.events if event.get("kind") == "packaged_recording"]


def test_the_credential_reaches_neither_the_output_nor_the_trace() -> None:
    client = _CapturingClient(INSTANCE_ANSWER, "application/json")
    provider = SearxngSearch(client_factory=lambda recorder, *, url, timeout_seconds: client)  # type: ignore[arg-type,return-value]
    result = provider(
        _context(
            "search.web",
            input={"query": "tide gauge"},
            coordinates={"instance_url": "https://instance.example"},
            secrets={CREDENTIAL_REF: CREDENTIAL},
        )
    )
    rendered = repr(result.output) + repr(result.events) + repr(result.metrics)
    assert CREDENTIAL not in rendered
    assert result.output is not None
    assert CREDENTIAL.encode() not in base64.b64decode(result.output["response"]["content_base64"])


def test_explicit_static_declaration_still_refuses_a_different_service() -> None:
    client = _CapturingClient(INSTANCE_ANSWER, "application/json")
    provider = SearxngSearch(client_factory=lambda recorder, *, url, timeout_seconds: client)  # type: ignore[arg-type,return-value]
    context = _context(
        "search.web",
        input={"query": "tide gauge"},
        coordinates={"instance_url": "https://other.example"},
    )
    result = provider(context)
    assert result.status == "refused"
    assert result.refusal is not None
    assert result.refusal.code == UNDECLARED_INSTANCE
    assert not client.urls


@pytest.mark.parametrize(
    "coordinates",
    [{}, {"instance_url": "https://other.example"}],
    ids=["no-instance", "undeclared-instance"],
)
def test_an_unserved_input_is_declined_before_the_instance_is_looked_at(
    coordinates: dict[str, Any],
) -> None:
    """What the adapter declines for the input alone it declines whatever the deployment
    configures: the input's own decline is the answer, with or without an instance."""

    result = SearxngSearch()(
        _context("search.web", input={"query": "x", "time_range": "week"}, coordinates=coordinates)
    )
    assert result.status == "refused"
    assert result.refusal is not None
    assert result.refusal.code == PROVIDER_DECLINED
    assert result.refusal.message == "time_range must be day, month or year"


def test_the_recorded_parameters_are_the_ones_actually_submitted() -> None:
    """The coordinate's request URL must not be a hopeful reconstruction."""

    client = _CapturingClient(INSTANCE_ANSWER, "application/json")
    provider = SearxngSearch(client_factory=lambda recorder, *, url, timeout_seconds: client)  # type: ignore[arg-type,return-value]
    result = provider(
        _context(
            "search.web",
            input={"query": "tide gauge", "time_range": "day"},
            coordinates={"instance_url": "https://instance.example"},
        )
    )
    assert result.output is not None
    assert result.output["response"]["coordinate"]["url"] == client.urls[0]
    assert "time_range=day" in client.urls[0]


def test_a_fetch_naming_an_undelivered_credential_refuses() -> None:
    """A run that says it is authenticated does not silently go out anonymous.

    It refuses under the operation's declared ``credential_unavailable``: a
    runtime code is the runtime machinery's to produce, never provider code's.
    """

    result = WebFetch()(
        _context(
            "web.fetch",
            input={"url": "https://fixture.invalid/page", "credential_ref": "web.token"},
        )
    )
    assert result.status == "refused"
    assert result.refusal is not None
    assert result.refusal.code == CREDENTIAL_UNAVAILABLE


def test_the_client_never_puts_credentials_in_its_own_repr() -> None:
    """A client that prints its headers prints them into every traceback."""

    client = RecordingClient(EgressRecorder(), timeout_seconds=1.0)
    try:
        assert CREDENTIAL not in repr(client)
    finally:
        client.close()


@pytest.mark.parametrize(
    "entrypoint",
    ["cruxible_provider_web.fetch:WebFetch", "cruxible_provider_web.search:SearxngSearch"],
)
def test_no_credential_material_is_named_in_the_manifest(entrypoint: str, manifest: Any) -> None:
    """Secret-refs name credentials; manifests carry neither refs' values nor keys."""

    implementation = manifest.implementation(entrypoint)
    rendered = implementation.model_dump_json()
    assert "token" not in rendered.lower()
    assert "password" not in rendered.lower()


def test_a_missing_browser_is_the_operations_declared_refusal() -> None:
    """Only this adapter can see its engine is absent, so the refusal is its own."""

    import importlib.util

    from cruxible_provider_runtime.egress import EgressRecorder
    from cruxible_provider_runtime.errors import Declined
    from cruxible_provider_web.browser import PlaywrightRenderer
    from cruxible_provider_web.operations import ENGINE_UNAVAILABLE

    if importlib.util.find_spec("playwright") is not None:
        pytest.skip("the browser extra is installed here")
    with pytest.raises(Declined) as exc:
        PlaywrightRenderer().render(
            "https://fixture.invalid/", timeout_seconds=1.0, recorder=EgressRecorder()
        )
    assert exc.value.code == ENGINE_UNAVAILABLE
    assert exc.value.refusal.detail["required_extra"] == "browser"


def test_the_user_agent_names_the_installed_version() -> None:
    """Derived from the distribution, so a release never ships a stale claim."""

    from importlib.metadata import version

    from cruxible_provider_web.http import USER_AGENT

    expected = f"cruxible-provider-web/{version('cruxible-provider-web')} (+https://cruxible.ai)"
    assert expected == USER_AGENT


def test_the_browser_sends_the_same_user_agent() -> None:
    """``web.render.dom``'s browser names the same installed version, not a literal."""

    from cruxible_provider_web import browser, http

    assert browser.USER_AGENT is http.USER_AGENT
    assert "cruxible-provider-web/0.5 " not in Path(browser.__file__).read_text(encoding="utf-8")


@pytest.mark.parametrize("operation", ["web.fetch", "web.fetch.pages"])
@pytest.mark.parametrize("ref", [None, "credential", "legacy.token", "absent"])
def test_fetch_slot_and_explicit_ref_selection(operation: str, ref: str | None) -> None:
    from cruxible_provider_web.pages import WebFetchPages

    client = _CapturingClient("{}", "application/json")
    adapter = WebFetch if operation == "web.fetch" else WebFetchPages
    payload: dict[str, Any] = {"url": "https://example.test/data"}
    if operation == "web.fetch.pages":
        payload.update(page_param="id", query=[{"name": "id", "values": ["one"]}])
    if ref is not None:
        payload["credential_ref"] = ref
    result = adapter(client_factory=lambda recorder, **kwargs: client)(
        _context(
            operation, input=payload, secrets={"credential": CREDENTIAL, "legacy.token": "old"}
        )
    )
    if ref == "absent":
        assert result.refusal is not None and result.refusal.code == CREDENTIAL_UNAVAILABLE
        assert not client.urls
    else:
        assert result.status == "ok"
        expected = "old" if ref == "legacy.token" else CREDENTIAL
        assert client.headers == [{"authorization": expected}]


@pytest.mark.parametrize("new_slot", [True, False])
def test_search_prefers_the_canonical_slot_and_accepts_legacy_delivery(new_slot: bool) -> None:
    client = _CapturingClient(INSTANCE_ANSWER, "application/json")
    secrets = {"search.web.instance_credential": "legacy"}
    if new_slot:
        secrets["instance_credential"] = CREDENTIAL
    result = SearxngSearch(client_factory=lambda recorder, **kwargs: client)(
        _context(
            "search.web",
            input={"query": "tide gauge"},
            coordinates={"instance_url": "https://instance.example"},
            secrets=secrets,
        )
    )
    assert result.status == "ok"
    assert client.headers == [{"authorization": CREDENTIAL if new_slot else "legacy"}]


@pytest.mark.parametrize("character", ["\x00", "\n", "\r", "\t", "\x1f", "\x7f", "é"])
@pytest.mark.parametrize("operation", ["web.fetch", "search.web"])
def test_invalid_header_values_are_declined_before_the_client(
    character: str, operation: str
) -> None:
    def unused(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("an invalid value reached the HTTP client")

    material = f"test-marker{character}suffix"
    if operation == "web.fetch":
        result = WebFetch(client_factory=unused)(
            _context(
                operation, input={"url": "https://example.test/"}, secrets={"credential": material}
            )
        )
    else:
        result = SearxngSearch(client_factory=unused)(
            _context(
                operation,
                input={"query": "test"},
                coordinates={"instance_url": "https://instance.example"},
                secrets={CREDENTIAL_REF: material},
            )
        )
    assert result.refusal is not None and result.refusal.code == PROVIDER_DECLINED
    assert "test-marker" not in repr(result)


@pytest.mark.parametrize(
    "name",
    [
        "HOST",
        "Content-Length",
        "Transfer-Encoding",
        "Connection",
        "Keep-Alive",
        "Upgrade",
        "TE",
        "Trailer",
        "Proxy-Connection",
        "Proxy-Authenticate",
        "Proxy-Authorization",
        "Accept-Encoding",
    ],
)
def test_transport_headers_cannot_carry_a_credential(name: str) -> None:
    client = _CapturingClient("{}", "application/json")
    result = WebFetch(client_factory=lambda *args, **kwargs: client)(
        _context(
            "web.fetch",
            input={"url": "https://example.test/resource", "credential_header": name},
            secrets={"credential": CREDENTIAL},
        )
    )
    assert result.refusal is not None and result.refusal.code == PROVIDER_DECLINED
    assert not client.urls


@pytest.mark.parametrize(
    "operation", ["web.fetch", "web.fetch.pages", "web.render.dom", "search.web"]
)
@pytest.mark.parametrize(
    "url",
    [
        "https://marker@example.test",
        "http://:marker@example.test",
        "http://[marker",
        "https://example.test:marker",
    ],
)
def test_invalid_and_userinfo_urls_are_never_echoed_or_contacted(operation: str, url: str) -> None:
    from cruxible_provider_web.dom import WebRenderDom
    from cruxible_provider_web.pages import WebFetchPages

    recorder = EgressRecorder()
    adapter = {
        "web.fetch": WebFetch,
        "web.fetch.pages": WebFetchPages,
        "web.render.dom": WebRenderDom,
        "search.web": SearxngSearch,
    }[operation]()
    result = adapter(
        _context(
            operation,
            input={"query": "test"}
            if operation == "search.web"
            else {"url": url, "page_param": "id"},
            coordinates={"instance_url": url},
            egress=recorder,
        )
    )
    assert result.refusal is not None and result.refusal.code == PROVIDER_DECLINED
    assert "marker" not in repr(result)
    assert recorder.observed() == []


@pytest.mark.parametrize(
    ("destination", "status"),
    [
        ("https://other.example/search", "refused"),
        ("http://instance.example/search", "refused"),
        ("https://instance.example:8443/search", "refused"),
        ("/alternate", "ok"),
    ],
)
def test_search_stays_at_the_configured_origin_without_credentials(
    destination: str, status: str
) -> None:
    import httpx

    seen: list[httpx.URL] = []

    def send(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if len(seen) == 1:
            return httpx.Response(302, headers={"location": destination})
        return httpx.Response(200, json={"results": []})

    def factory(recorder: EgressRecorder, *, url: str, timeout_seconds: float) -> RecordingClient:
        return RecordingClient(
            recorder, timeout_seconds=timeout_seconds, transport=httpx.MockTransport(send)
        )

    result = SearxngSearch(client_factory=factory)(
        _context(
            "search.web",
            input={"query": "test"},
            coordinates={"instance_url": "https://instance.example"},
        )
    )
    assert result.status == status
    if status == "refused":
        assert result.refusal is not None and result.refusal.code == PROVIDER_DECLINED
        assert len(seen) == 1
    else:
        assert len(seen) == 2


def test_search_refuses_a_response_over_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from cruxible_provider_web import search

    monkeypatch.setattr(search, "RESPONSE_CAP_BYTES", 4)
    result = SearxngSearch()(
        _context(
            "search.web",
            input={"query": "tide gauge"},
            coordinates={"instance_url": "https://fixture.invalid"},
            declared_endpoints=("https://fixture.invalid",),
        )
    )
    assert result.refusal is not None and result.refusal.code == PROVIDER_DECLINED
    assert "too large" in result.refusal.message
    assert result.refusal.detail == {}
