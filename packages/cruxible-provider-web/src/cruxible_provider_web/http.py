"""The instrumented HTTP client the web plane's fetches and search use.

Egress recording is not something an adapter remembers to do; it is wired into
the client itself, on httpx's request event hook, so that every request the
client makes — including each hop of a redirect chain, which is where an
un-instrumented adapter quietly contacts a host nobody declared — reaches the
run's :class:`EgressRecorder`.

The response body is read with a cap. A provider that pulls an arbitrarily large
body into memory has made the executor's output-size budget the only thing
standing between a hostile origin and the machine, and that budget is measured
on the *result*, not on what was read to produce it.

**Redirects are followed by hand.** httpx follows them for free, and forwarding
is exactly the problem: it carries every header it was given to the destination
and strips only ``Authorization``. ``web.fetch`` lets a caller name the header
its credential travels on, so a token on ``x-api-key`` would be handed to
whatever second host the first one names — and the recorder would learn that host
existed only after the credential had already gone to it. Hop by hop, this client
gets to decide before anything is sent.

**Private targets are refused, and connections are pinned.** A client built with
an :class:`~cruxible_provider_web.addresses.AddressGuard` — which is how
``web.fetch`` and ``web.fetch.pages`` always build one
(:func:`guarded_client_factory`) — vets every hop before it is sent and connects
only to the addresses the vetting checked (:class:`PinnedTransport`). Checking a
name and then letting the connection resolve it again would leave a DNS-rebinding
gap between the two; pinning closes it. ``search.web`` builds its client without
a guard (:func:`default_client_factory`), because its SearXNG instance is an
endpoint the operator configured.
"""

from __future__ import annotations

import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from typing import Protocol
from urllib.parse import urlsplit

import httpcore
import httpx
from cruxible_provider_runtime.egress import EgressRecorder, normalize_endpoint
from cruxible_provider_runtime.errors import decline

from .addresses import AddressGuard, Resolver, require_http_url
from .operations import (
    CROSS_ORIGIN_CREDENTIALED_REDIRECT,
    PROVIDER_DECLINED,
    REDIRECT_LIMIT,
    UNSUPPORTED_REDIRECT_SCHEME,
)
from .recordings import is_fixture_url, recording_for

__all__ = [
    "MAX_REDIRECTS",
    "USER_AGENT",
    "ClientFactory",
    "HttpResponse",
    "PinnedTransport",
    "RecordingClient",
    "ResponseTooLarge",
    "default_client_factory",
    "guarded_client_factory",
    "packaged_recording_transport",
    "valid_credential_value",
]


def _package_version() -> str:
    """The installed distribution's version: what the user-agent claims to be."""

    try:
        return distribution_version("cruxible-provider-web")
    except PackageNotFoundError:  # pragma: no cover - a bare source tree, never installed
        return "unknown"


USER_AGENT = f"cruxible-provider-web/{_package_version()} (+https://cruxible.ai)"

MAX_REDIRECTS = 20
"""How many hops a chain may take before this client stops following it.

httpx's own default, kept deliberately: the number is not the interesting part,
and a chain that loops is caught by it just as a chain that is merely long is —
one refusal, one meaning, rather than a cycle detector that has to decide whether
two URLs differing by a session parameter are the same place.
"""

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def valid_credential_value(value: str) -> bool:
    """Reject values the HTTP stack could echo in a header validation error."""

    return bool(value) and value.isascii() and value.isprintable() and value == value.strip()


class ResponseTooLarge(Exception):
    """The origin sent more than the run's declared cap."""

    def __init__(self, cap_bytes: int, read_bytes: int) -> None:
        self.cap_bytes = cap_bytes
        self.read_bytes = read_bytes
        super().__init__(f"response exceeded the declared cap of {cap_bytes} bytes")


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes
    final_url: str
    from_recording: str | None = None
    """The id of the packaged recording that served this, when one did."""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")


class RecordingClient:
    """An httpx client whose every request lands in the egress recorder."""

    def __init__(
        self,
        recorder: EgressRecorder,
        *,
        timeout_seconds: float,
        transport: httpx.BaseTransport | None = None,
        recording_id: str | None = None,
        guard: AddressGuard | None = None,
    ) -> None:
        self._recording_id = recording_id
        self._guard = guard
        if guard is not None and transport is None:
            transport = PinnedTransport(guard)
        self._client = httpx.Client(
            timeout=timeout_seconds,
            # Off, and :meth:`get` follows the chain itself. See the module
            # docstring: automatic following discloses a caller-named credential
            # header to the destination before this client can look at it.
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            headers={"user-agent": USER_AGENT, "accept-encoding": "gzip, deflate"},
            event_hooks={"request": [lambda request: recorder.record(str(request.url))]},
        )

    def __enter__(self) -> RecordingClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        cap_bytes: int,
        same_origin_only: bool = False,
    ) -> HttpResponse:
        """GET ``url``, following its redirect chain, reading at most ``cap_bytes``.

        The cap is enforced while streaming rather than after: a
        ``Content-Length`` an origin declares is a claim, and a body that keeps
        arriving after the cap is exactly the case the cap exists for.

        **Every header in ``headers`` is treated as credential-bearing.** A
        client cannot tell one caller-chosen header name from another —
        ``x-api-key`` carries exactly what ``authorization`` carries, and this
        operation lets the run name either — so the safe reading of a per-request
        header is that the adapter attached it because it had to, and both
        adapters in this plane attach nothing else. An authenticated fetch
        redirected to a **different origin** therefore refuses rather than
        following: see :func:`_next_hop` for why this plane declines instead of
        stripping.

        With a guard, every hop is vetted before it is sent — the first request
        and each redirect alike — so an origin cannot bounce the run onto a
        private address, and a refused hop is never sent or recorded.
        """

        carried = dict(headers or {})
        target = require_http_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            self.vet(target)
            # Each hop carries only credentials explicitly supplied by the adapter.
            self._client.cookies.clear()
            try:
                with self._client.stream("GET", target, headers=carried) as response:
                    location = response.headers.get("location")
                    if response.status_code not in REDIRECT_STATUSES or not location:
                        return self._read(response, cap_bytes)
            except httpx.InvalidURL as exc:
                raise decline(PROVIDER_DECLINED, "invalid HTTP URL") from exc
            except httpx.RemoteProtocolError as exc:
                # httpx parses Location even with follow_redirects=False.
                if not isinstance(exc.__context__, httpx.InvalidURL):
                    raise
                raise decline(PROVIDER_DECLINED, "invalid redirect URL") from exc
            # Outside the `with`: the hop is decided on what the origin said, and
            # the connection it said it on is of no further use.
            current = str(response.url)
            target = _next_hop(current, location, credentialed=bool(carried))
            if same_origin_only and normalize_endpoint(current) != normalize_endpoint(target):
                raise decline(PROVIDER_DECLINED, "redirect left the configured instance origin")
        raise decline(
            REDIRECT_LIMIT,
            f"the redirect chain did not settle within {MAX_REDIRECTS} hops",
            url=url,
            next_url=target,
            max_redirects=MAX_REDIRECTS,
        )

    def vet(self, url: str) -> None:
        """Refuse ``url`` if this client's guard does; a no-op without a guard."""

        if self._guard is not None:
            self._guard.vet(url)

    def _read(self, response: httpx.Response, cap_bytes: int) -> HttpResponse:
        return HttpResponse(
            status_code=response.status_code,
            headers={key.lower(): value for key, value in response.headers.items()},
            body=_bounded_body(response, cap_bytes),
            final_url=str(response.url),
            from_recording=self._recording_id,
        )


def _bounded_body(response: httpx.Response, cap_bytes: int) -> bytes:
    """Bound both wire and decoded bytes, including the first inflate call.

    httpx's iter_bytes() expands an entire chunk before yielding it. Read raw
    chunks and give zlib at most one byte beyond the remaining allowance.
    """

    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in {"identity", "gzip", "deflate"}:
        raise decline(PROVIDER_DECLINED, "unsupported or stacked HTTP content encoding")
    if response.is_stream_consumed:
        # In-memory transports can hand us an already decoded response.
        if len(response.content) > cap_bytes:
            raise ResponseTooLarge(cap_bytes, len(response.content))
        return response.content

    decoder = None
    if encoding != "identity":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
    try_raw_deflate = encoding == "deflate"
    prefix = b""
    body = bytearray()
    raw_bytes = 0
    for chunk in response.iter_raw():
        raw_bytes += len(chunk)
        if raw_bytes > cap_bytes:
            raise ResponseTooLarge(cap_bytes, raw_bytes)
        if decoder is None:
            body.extend(chunk)
            continue
        if try_raw_deflate:
            # Some servers omit the two-byte zlib header. Keep a split
            # first byte so a raw RFC 1951 retry sees the entire prefix.
            chunk = prefix + chunk
            if len(chunk) < 2:
                prefix = chunk
                continue
        while chunk:
            try:
                decoded = decoder.decompress(chunk, min(65536, cap_bytes - len(body) + 1))
            except zlib.error as exc:
                if try_raw_deflate:
                    try_raw_deflate = False
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    continue
                raise decline(PROVIDER_DECLINED, "invalid compressed HTTP response") from exc
            try_raw_deflate = False
            if len(body) + len(decoded) > cap_bytes:
                raise ResponseTooLarge(cap_bytes, len(body) + len(decoded))
            body.extend(decoded)
            if decoder.unused_data:
                raise decline(PROVIDER_DECLINED, "trailing data in compressed HTTP response")
            chunk = decoder.unconsumed_tail
    # A complete stream needs no unbounded flush. Never accept a partial body.
    if decoder is not None and raw_bytes > 0 and not decoder.eof:
        raise decline(PROVIDER_DECLINED, "incomplete compressed HTTP response")
    return bytes(body)


def _next_hop(current: str, location: str, *, credentialed: bool) -> str:
    """The URL a redirect names, judged before anything is sent to it.

    A credentialed fetch that changes origin is **refused, not stripped**. Both
    were available, and this plane already holds the position the refusal
    follows from: a run that names a credential does not silently go out
    anonymous — the undelivered-credential refusal says so
    in as many words. Stripping would do precisely that, and would hand the
    caller a document retrieved under terms the receipt no longer describes,
    with nothing in it to distinguish that document from one the credential
    actually opened. Refusing leaves the caller a choice they can act on: reissue
    against the final URL, with the credential they meant to send there.

    The one origin change that is not a disclosure is an ``http`` to ``https``
    upgrade of the same host, and it is not refused. The credential has already
    crossed the wire in clear by then, so declining costs the run and protects
    nothing. httpx makes the same exception, for the same reason.
    """

    try:
        destination = str(httpx.URL(current).join(location))
        parts = urlsplit(destination)
        if parts.username is not None or parts.password is not None:
            raise decline(PROVIDER_DECLINED, "redirect URLs cannot contain userinfo")
    except (httpx.InvalidURL, ValueError) as exc:
        raise decline(PROVIDER_DECLINED, "invalid redirect URL") from exc
    if parts.scheme not in {"http", "https"}:
        raise decline(
            UNSUPPORTED_REDIRECT_SCHEME,
            "the origin redirected to a scheme this adapter does not retrieve",
            url=current,
            redirect_to=destination,
        )
    require_http_url(destination)
    if credentialed and _crosses_origin(current, destination):
        raise decline(
            CROSS_ORIGIN_CREDENTIALED_REDIRECT,
            "the origin redirected an authenticated fetch to a different origin",
            url=normalize_endpoint(current),
            redirect_to=normalize_endpoint(destination),
        )
    return destination


def _crosses_origin(current: str, destination: str) -> bool:
    """Whether following ``destination`` would disclose to somebody new."""

    here = normalize_endpoint(current)
    there = normalize_endpoint(destination)
    if here == there:
        return False
    upgraded = here.replace("http://", "https://", 1) if here.startswith("http://") else here
    return there != upgraded


class _PinnedBackend(httpcore.NetworkBackend):
    """Opens a socket only to an address the guard vetted for that host.

    httpcore hands this backend the request's host name and connects the TLS
    layer with that same name as SNI and as the certificate's expected subject,
    so substituting the address here changes where the socket goes and nothing
    else: ``Host``, SNI and verification all still say the name.
    """

    def __init__(self, guard: AddressGuard, inner: httpcore.NetworkBackend) -> None:
        self._guard = guard
        self._inner = inner

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        failure: Exception | None = None
        for address in self._guard.pinned(host):
            try:
                return self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        assert failure is not None  # pinned() never returns an empty tuple
        raise failure

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("the guarded client does not connect to unix sockets")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class PinnedTransport(httpx.HTTPTransport):
    """An httpx transport whose connections go only to vetted addresses.

    It is also deliberately proxy-free: a proxy resolves the name itself, which
    would hand the decision this transport exists to make to somebody else (and
    an ``httpx.Client`` given an explicit transport reads no proxy from the
    environment). ``network_backend`` is injectable so a test can observe which
    address a connection was opened to without opening one.

    The trust store is loaded once per transport: the verified context built
    here is handed to the base constructor, which then uses it as given rather
    than building its own, and the pinned pool is built on that same context.
    """

    def __init__(
        self, guard: AddressGuard, *, network_backend: httpcore.NetworkBackend | None = None
    ) -> None:
        ssl_context = httpx.create_ssl_context(trust_env=False)
        super().__init__(verify=ssl_context, trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            network_backend=_PinnedBackend(guard, network_backend or httpcore.SyncBackend()),
        )


class ClientFactory(Protocol):
    """How an implementation obtains a client for one run.

    Injected so that a test can drive the adapter against an arbitrary
    transport. The default below is what runs in production, and what runs in
    the conformance suite too: the packaged-recording transport is selected by
    the reserved ``fixture.invalid`` host, not by a switch a caller could flip.
    """

    def __call__(
        self, recorder: EgressRecorder, *, url: str, timeout_seconds: float
    ) -> RecordingClient: ...


def packaged_recording_transport(url: str) -> tuple[httpx.BaseTransport, str] | None:
    """A transport serving the packaged recording for ``url``, if there is one."""

    if not is_fixture_url(url):
        return None
    recording = recording_for(url)
    if recording is None:
        return None
    recorded = recording.response

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=recorded.status_code,
            headers=recorded.headers,
            content=recorded.body.encode("utf-8"),
            request=request,
        )

    return httpx.MockTransport(handler), recording.id


def default_client_factory(
    recorder: EgressRecorder, *, url: str, timeout_seconds: float
) -> RecordingClient:
    """The unguarded client ``search.web`` uses, with one reserved-host exception.

    A request to ``fixture.invalid`` is served from the recording shipped in this
    distribution. The host is reserved by RFC 2606 and cannot resolve, so this
    branch can never intercept a resource a caller actually asked for; what it
    buys is a conformance suite that exercises the real client end to end
    without a socket, and a package that can prove its own fixtures after
    installation.
    """

    packaged = packaged_recording_transport(url)
    if packaged is None:
        return RecordingClient(recorder, timeout_seconds=timeout_seconds)
    transport, recording_id = packaged
    return RecordingClient(
        recorder, timeout_seconds=timeout_seconds, transport=transport, recording_id=recording_id
    )


def guarded_client_factory(
    recorder: EgressRecorder,
    *,
    url: str,
    timeout_seconds: float,
    resolver: Resolver | None = None,
) -> RecordingClient:
    """The client ``web.fetch`` and ``web.fetch.pages`` use: private targets refused,
    connections pinned.

    The packaged-recording exception is the same as :func:`default_client_factory`'s
    and needs no guard: it opens no socket, whatever URL a hop names, and
    ``fixture.invalid`` resolves nowhere. Every other URL gets a client that vets
    each hop and connects only to what it vetted.
    """

    packaged = packaged_recording_transport(url)
    if packaged is not None:
        transport, recording_id = packaged
        return RecordingClient(
            recorder,
            timeout_seconds=timeout_seconds,
            transport=transport,
            recording_id=recording_id,
        )
    return RecordingClient(recorder, timeout_seconds=timeout_seconds, guard=AddressGuard(resolver))
