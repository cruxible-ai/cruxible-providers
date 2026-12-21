"""The browser ``web.render.dom`` drives, and the wiring that records what it contacts.

``web.render.dom`` is a fetch (D-R37): a browser navigates to the URL the run
names, runs the page's scripts and pulls the subresources the markup names, and
the serialized DOM it assembles is the Capture. The real engine is Playwright,
which is a browser and is therefore behind the ``browser`` extra, declared by
the ``web.render.dom`` implementation's manifest row. Nothing in the default
lane imports Playwright: recorded renders replay a post-assembly DOM, and an
environment that genuinely lacks the extra refuses rather than crashing on the
import.

**Why the browser wiring is not inside the browser.** A browser is an engine;
getting every host it touched into the run's recorder, and refusing a page that
is not on the public web, is not. Those decisions live in :func:`drive_page`,
over the :class:`BrowserPage` protocol, so that the default lane can execute
them against a double.

The context intercepts HTTP requests and blocks popups, WebSockets and
service workers. Chromium exposes redirect hops separately through the DevTools
protocol. We check the serving address of each network response before
returning the DOM. The browser still resolves names itself, so network
containment remains the deployment's responsibility.
"""

from __future__ import annotations

import os
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from cruxible_provider_runtime.egress import EgressRecorder
from cruxible_provider_runtime.errors import Declined, decline

from .addresses import AddressGuard, literal_address
from .fetch import MAX_RESPONSE_BYTES
from .http import USER_AGENT
from .operations import ENGINE_UNAVAILABLE, PROVIDER_DECLINED

__all__ = [
    "CONTACT_SCHEMES",
    "PAGE_CONTACT_EVENTS",
    "BrowserPage",
    "MainFrameResponse",
    "PageRenderer",
    "PlaywrightRenderer",
    "RenderedPage",
    "drive_page",
]


@dataclass(frozen=True)
class RenderedPage:
    """A page after client-side assembly, and the main-frame response under it.

    ``html`` is what a browser *built* -- script output, injected markup, a DOM
    no origin ever sent -- and is the Capture's bytes. ``final_url``,
    ``status_code`` and ``headers`` describe the main-frame response the page was
    assembled from, which go to the coordinate.
    """

    engine: str
    html: str
    final_url: str
    status_code: int
    headers: Mapping[str, str] = field(default_factory=dict)


class MainFrameResponse(Protocol):
    """The slice of a browser's navigation response this plane reads.

    ``request`` is the Playwright ``Request`` the response answers; its
    ``is_navigation_request()`` and ``frame.parent_frame`` say whether the
    response is a main-frame document.
    """

    url: str
    status: int

    @property
    def request(self) -> Any: ...

    def all_headers(self) -> dict[str, str]: ...

    def server_addr(self) -> Mapping[str, Any] | None:
        """The address the browser connected to for this response (Playwright's
        ``{"ipAddress", "port"}``), or ``None`` when it does not say."""
        ...


class BrowserPage(Protocol):
    """The slice of a browser page :func:`drive_page` drives.

    Written down as a protocol rather than left implicit so that the wiring can
    be exercised without a browser. The engine-marked lane is what asserts a real
    Playwright page satisfies it. ``url`` is the main frame's current URL.
    """

    url: str

    def on(self, event: str, handler: Callable[[Any], None]) -> None: ...

    def goto(self, url: str, *, wait_until: str, timeout: float) -> MainFrameResponse | None: ...

    @property
    def context(self) -> Any: ...

    def evaluate(self, expression: str, arg: int) -> str | None: ...


class PageRenderer(Protocol):
    name: str

    def render(
        self, url: str, *, timeout_seconds: float, recorder: EgressRecorder, max_bytes: int
    ) -> RenderedPage: ...


#: Every scheme a browser reaches a host over: page loads and fetches, and the
#: WebSocket handshakes a page opens.
CONTACT_SCHEMES = frozenset({"http", "https", "ws", "wss"})
_WEBSOCKET_DEFAULT_PORTS = {"ws": 80, "wss": 443}

PAGE_CONTACT_EVENTS = ("request", "response", "websocket")
"""The Playwright events :func:`drive_page` records a contact from.

``request`` and ``response`` are recorded across the context, including
requests made before a popup has a page object. Playwright reports WebSocket
contacts separately on the driven page's ``websocket`` event.
"""


def _record_contact(recorder: EgressRecorder, url: str) -> None:
    """Record ``url`` when it names an origin the egress contract is about.

    A browser also loads ``data:``, ``blob:`` and ``file:`` URLs, and the
    recorder's subject is who a provider talked to over a network. Normalising a
    hostless URL refuses rather than records, so the filter has to be on the way
    in rather than left to the recorder.

    A WebSocket endpoint is recorded under its own scheme, normalised the way an
    HTTP origin is: ``scheme://host[:port]``, path and query dropped, and the
    scheme's default port (80 for ``ws``, 443 for ``wss``) left implicit.
    """

    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in CONTACT_SCHEMES or not parts.hostname:
        return
    if scheme in _WEBSOCKET_DEFAULT_PORTS:
        host = parts.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = parts.port
        if port is not None and port != _WEBSOCKET_DEFAULT_PORTS[scheme]:
            host = f"{host}:{port}"
        url = f"{scheme}://{host}"
    recorder.record(url)


@contextmanager
def _allow_cancelled_interception() -> Iterator[None]:
    """A request may be gone by the time Chromium receives the routing decision."""

    try:
        yield
    except Exception as exc:
        # Playwright exposes stale CDP IDs as a generic Error. Its target-closed
        # subclass is private, and the base installation has no Playwright.
        if (
            type(exc).__name__ != "TargetClosedError"
            and "Invalid InterceptionId" not in str(exc)
            and "Target page, context or browser has been closed" not in str(exc)
        ):
            raise


def _install_routes(page: BrowserPage, guard: AddressGuard) -> Callable[[], None]:
    """Abort refused requests and preserve the reason across Playwright callbacks."""

    refusal: Declined | None = None

    def allowed(url: str) -> bool:
        nonlocal refusal
        if refusal is not None:
            return False
        try:
            guard.vet(url)
            return True
        except Declined as exc:
            refusal = exc
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            refusal = decline(PROVIDER_DECLINED, "could not verify a browser request URL")
        return False

    def refuse_popup() -> None:
        nonlocal refusal
        if refusal is None:
            refusal = decline(PROVIDER_DECLINED, "the page opened an unexpected popup window")

    def close_popup(popup: Any) -> None:
        if popup is not page:
            refuse_popup()
            with _allow_cancelled_interception():
                popup.close()

    def route_request(route: Any) -> None:
        # A popup's first request (or a subresource fetch from an about:blank
        # popup, or a worker request outside any frame) can precede the
        # context's page event. Only the driven page has the CDP redirect
        # interceptor.
        try:
            owner = route.request.frame.page
        except Exception:
            # Playwright raises when the new frame does not yet exist or when a
            # request is not associated with a frame.
            owner = None
        if owner is not page:
            refuse_popup()
        permitted = allowed(route.request.url)
        with _allow_cancelled_interception():
            if permitted:
                route.continue_()
            else:
                route.abort("blockedbyclient")

    context = page.context
    context.on("page", close_popup)
    context.route("**/*", route_request)
    if not hasattr(context, "route_web_socket"):
        raise decline(
            ENGINE_UNAVAILABLE,
            "the browser must support WebSocket routing",
            required_extra="browser",
            engine="playwright",
        )

    def block_socket(socket: Any) -> None:
        # Routed WebSockets stay local unless connected explicitly. Playwright's
        # sync close() can deadlock inside this callback. Closing the browser
        # after the refusal also closes the local endpoint.
        nonlocal refusal
        if refusal is None:
            refusal = decline(PROVIDER_DECLINED, "the page requested a WebSocket connection")

    context.route_web_socket("**/*", block_socket)

    # Playwright invokes route() only for the first URL of a redirect chain.
    # Chromium pauses each subsequent request before it is sent.
    session = context.new_cdp_session(page)

    def paused(event: dict[str, Any]) -> None:
        params = {"requestId": event["requestId"]}
        blocked = event.get("redirectedRequestId") and not allowed(event["request"]["url"])
        with _allow_cancelled_interception():
            if blocked:
                session.send("Fetch.failRequest", {**params, "errorReason": "BlockedByClient"})
            else:
                session.send("Fetch.continueRequest", params)

    session.on("Fetch.requestPaused", paused)
    session.send("Fetch.enable")

    def check() -> None:
        if refusal is not None:
            raise refusal

    return check


# Serialize and measure the same snapshot in the browser. A separate check
# followed by page.content() would let a changing document evade the cap.
_BOUNDED_DOM = """limit => {
    const doctype = document.doctype
        ? new XMLSerializer().serializeToString(document.doctype) : "";
    const html = doctype + (document.documentElement?.outerHTML ?? "");
    if (html.length > limit || new TextEncoder().encode(html).length > limit) return null;
    return html;
}"""


def drive_page(
    page: BrowserPage,
    url: str,
    *,
    timeout_seconds: float,
    recorder: EgressRecorder,
    engine: str,
    guard: AddressGuard,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> RenderedPage:
    """Assemble the page at ``url`` in ``page``, recording every origin it contacts.

    Check requests before sending and serving addresses before capture.
    Browser calls can dispatch further events, including during serialization.

    **The response and the DOM describe one document.** ``goto`` returns the
    response of the navigation it started, but the page can move on to another
    document before its wait ends -- a script navigating, a refresh -- and the
    DOM read afterwards would then be that other document's, under the first
    one's URL, status, validators and checked address. So every main-frame
    document response is tracked as it arrives, and the page is read only when
    the response ``goto`` returned is still the latest of them and the main frame
    is still on that response's origin (a same-origin ``pushState`` keeps the
    document; a navigation to ``about:blank`` or a ``blob:`` URL does not). That
    state is recorded before any further call into the browser and checked
    again after the served address is looked up and after the read, so a
    document arriving during either call -- the binding delivers events while a
    call is in flight -- is a change, and the page is declined rather than
    captured.
    """

    guard.vet(url)
    check_routes = _install_routes(page, guard)
    pending: deque[MainFrameResponse] = deque()
    documents: list[Any] = []

    def contacted(event: Any) -> None:
        _record_contact(recorder, event.url)

    def document_response(response: Any) -> None:
        if _is_main_frame_document(response):
            documents.append(response)

    def check_responses() -> None:
        # Drain synchronously, outside event callbacks. server_addr() itself
        # can dispatch more responses while it waits for Chromium.
        check_routes()
        while pending:
            item = pending.popleft()
            if urlsplit(item.url).scheme in {"http", "https"}:
                _judge_served(guard, item, url=url, engine=engine)
        check_routes()

    for name in PAGE_CONTACT_EVENTS:
        emitter = page if name == "websocket" else page.context
        emitter.on(name, contacted)
    page.context.on("response", lambda item: pending.append(item))
    page.on("response", document_response)
    try:
        response = page.goto(url, wait_until="networkidle", timeout=timeout_seconds * 1000)
    except Exception:
        check_responses()
        raise
    check_routes()
    if response is None:
        # A navigation the browser answered without a response (a same-document
        # move, an about: page) assembled no fetched page; nothing to capture.
        raise decline(
            PROVIDER_DECLINED,
            "the browser got no main-frame response for the page",
            url=url,
            engine=engine,
        )
    # The pairing baseline is taken before any further call into the browser:
    # the sync binding dispatches events while a call is in flight, so a
    # document arriving during the address lookup or the read must be seen as a
    # change against this, never become the baseline itself.
    baseline = (len(documents), page.url)

    def paired() -> bool:
        return (
            bool(documents)
            and documents[-1] is response
            and _same_origin(page.url, response.url)
            and (len(documents), page.url) == baseline
        )

    check_responses()
    if not paired():
        raise decline(
            PROVIDER_DECLINED,
            "the page moved on to another document after the navigation it was opened "
            "for, so the page and the response it was served under cannot be paired",
            url=url,
            engine=engine,
        )
    headers = response.all_headers()
    check_responses()
    html = page.evaluate(_BOUNDED_DOM, max_bytes)
    check_responses()
    if not paired():
        raise decline(
            PROVIDER_DECLINED,
            "the page's main frame changed while the page was being read",
            url=url,
            engine=engine,
        )
    if html is None:
        raise decline(
            PROVIDER_DECLINED,
            "the assembled document exceeds max_bytes",
            url=url,
            cap_bytes=max_bytes,
        )
    return RenderedPage(
        engine=engine,
        html=html,
        final_url=response.url,
        status_code=response.status,
        headers={key.lower(): value for key, value in headers.items()},
    )


def _is_main_frame_document(response: Any) -> bool:
    """Whether ``response`` answers a navigation of the page's main frame.

    Redirect responses of that navigation count too, so the last one is the
    document the frame settled on. Anything that cannot say -- a contact
    double, a request without a frame -- is not a main-frame document.
    """

    try:
        request = response.request
        return bool(request.is_navigation_request()) and request.frame.parent_frame is None
    except Exception:
        return False


def _same_origin(current: str, served: str) -> bool:
    """Whether the main frame's ``current`` URL is still on ``served``'s http(s) origin."""

    def origin(value: str) -> tuple[str, str, int] | None:
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        if scheme not in {"http", "https"} or not parts.hostname:
            return None
        try:
            port = parts.port
        except ValueError:
            return None
        return scheme, parts.hostname.lower(), port or (443 if scheme == "https" else 80)

    here = origin(current)
    return here is not None and here == origin(served)


def _is_hsts_upgrade(response: MainFrameResponse) -> bool:
    """Chromium synthesizes a 307 for HSTS without opening an HTTP socket."""

    if response.status != 307:
        return False
    headers = {key.lower(): value for key, value in response.all_headers().items()}
    if headers.get("non-authoritative-reason", "").lower() != "hsts":
        return False
    try:
        source = httpx.URL(response.url)
        target = httpx.URL(headers.get("location", ""))
        return (
            source.scheme == "http"
            and bool(source.host)
            and not source.userinfo
            and target == source.copy_with(scheme="https")
        )
    except httpx.InvalidURL:
        return False


def _judge_served(
    guard: AddressGuard, response: MainFrameResponse, *, url: str, engine: str
) -> None:
    """Refuse a response the browser got from a non-public address.

    The address is the one the browser reports it connected to, so a redirect
    onto a private host, or a name that resolved publicly when :meth:`vet` asked
    and privately when the browser did, is judged on where the bytes actually
    came from. Only a synthetic HSTS upgrade needs no peer. The resulting
    HTTPS response is checked separately.
    """

    served = response.server_addr()
    if served is None and _is_hsts_upgrade(response):
        return
    reported = served.get("ipAddress") if served else None
    address = literal_address(reported) if isinstance(reported, str) else None
    host = urlsplit(response.url).hostname
    if address is None or not host:
        raise decline(
            PROVIDER_DECLINED,
            "the browser did not report which address served the page, so it could not "
            "be checked against the private-address guard",
            url=url,
            engine=engine,
        )
    guard.judge(response.url, host.lower(), address)


class PlaywrightRenderer:
    """Client-side assembly with a real browser. Requires the ``browser`` extra.

    The import is inside the method, and its failure is a **typed refusal**
    rather than an ImportError crossing the process boundary as an error. The
    distinction is the one the taxonomy draws: an environment missing the engine
    its implementation declared is not a failed answer, it is an environment that
    diverges from the resolution it was supposed to be -- which is exactly what
    the declared ``engine_unavailable`` refusal says.
    """

    name = "playwright"

    def __init__(self, *, guard: AddressGuard | None = None) -> None:
        # The production guard resolves through the system resolver. The seam
        # lets the engine lane serve its page from a loopback server.
        self._guard = guard or AddressGuard()

    def render(
        self,
        url: str,
        *,
        timeout_seconds: float,
        recorder: EgressRecorder,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> RenderedPage:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise decline(
                ENGINE_UNAVAILABLE,
                "this implementation declares the 'browser' extra and the materialized "
                "environment does not carry it",
                required_extra="browser",
                engine=self.name,
            ) from exc

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--proxy-server=direct://"],
                env={k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")},
            )
            try:
                # Everything that decides what the run records happens in
                # drive_page, which the default lane executes over a double. This
                # method's whole job is to hand it a real page.
                context = browser.new_context(
                    user_agent=USER_AGENT, service_workers="block", accept_downloads=False
                )
                return drive_page(
                    context.new_page(),
                    url,
                    timeout_seconds=timeout_seconds,
                    recorder=recorder,
                    engine=self.name,
                    guard=self._guard,
                    max_bytes=max_bytes,
                )
            finally:
                browser.close()
