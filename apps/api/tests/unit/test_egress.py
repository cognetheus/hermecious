"""P2.2 LIVE-04/05/09 transport guard: the pinned HTTPS client, without any real network."""

import http.client
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from app.core.settings import SettingsError, load_settings
from app.discovery import osm
from app.discovery.area import BBoxError, parse_bbox
from app.egress.https_client import (
    EgressDenied,
    EgressPolicy,
    PinnedHttpsClient,
    ResponseTooLarge,
    UpstreamError,
    UpstreamTransient,
    UpstreamUncertain,
    _DeadlineSocket,
    _DeadlineSSLSocket,
    _remaining,
)

ENDPOINT = "https://overpass-api.de/api/interpreter"
POLICY = EgressPolicy(
    allowed=frozenset({("overpass-api.de", "/api/interpreter")}),
    timeout_seconds=5,
    max_response_bytes=64,
    user_agent="test",
)


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    attempts: list[Any] = []

    def refuse(self: socket.socket, address: Any) -> None:
        attempts.append(address)
        raise OSError("egress blocked by test guard")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    yield attempts
    assert attempts == []


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"{}", headers: dict[str, str] | None = None) -> None:
        self.status, self.body, self.headers = status, body, headers or {}

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name)

    def read(self, amt: int | None = None) -> bytes:
        return self.body[:amt] if amt is not None else self.body


class FakeConnection:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.sent: list[tuple[str, str, Any, Any]] = []
        self.closed = False

    def request(self, method: str, url: str, body: Any = None, headers: Any = None) -> None:
        self.sent.append((method, url, body, headers))

    def getresponse(self) -> FakeResponse:
        return self.response

    def close(self) -> None:
        self.closed = True


def client(
    response: FakeResponse | None = None, addresses: list[str] | None = None
) -> tuple[PinnedHttpsClient, list[tuple[str, str, float]], list[FakeConnection]]:
    connects: list[tuple[str, str, float]] = []
    connections: list[FakeConnection] = []

    def connect(ip: str, host: str, timeout: float) -> FakeConnection:
        connects.append((ip, host, timeout))
        connection = FakeConnection(response or FakeResponse(200))
        connections.append(connection)
        return connection

    resolver: Callable[[str], list[str]] = lambda host: addresses or ["93.184.215.14"]  # noqa: E731
    return PinnedHttpsClient(POLICY, resolver=resolver, connect=connect), connects, connections


def test_success_pins_the_vetted_address_and_sends_a_fixed_form() -> None:
    http, connects, connections = client(FakeResponse(200, b'{"elements":[]}'))
    assert http.post_form(ENDPOINT, {"data": "q"}) == b'{"elements":[]}'
    assert connects == [("93.184.215.14", "overpass-api.de", 5)]
    method, path, body, headers = connections[0].sent[0]
    assert (method, path, body) == ("POST", "/api/interpreter", "data=q")
    assert headers["Host"] == "overpass-api.de" and "Cookie" not in headers and "Authorization" not in headers
    assert connections[0].closed and http.requests == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://overpass-api.de/api/interpreter",
        "https://overpass-api.de/api/other",
        "https://evil.example/api/interpreter",
        "https://overpass-api.de:8443/api/interpreter",
        "https://user:pw@overpass-api.de/api/interpreter",
        "https://overpass-api.de/api/interpreter?data=x",
        "https://overpass-api.de/api/interpreter#frag",
        "https://169.254.169.254/api/interpreter",
    ],
)
def test_only_the_exact_allowlisted_target_is_reachable(url: str) -> None:
    http, connects, _ = client()
    with pytest.raises(EgressDenied) as error:
        http.post_form(url, {"data": "q"})
    assert error.value.reason == "target_not_allowed" and connects == [] and http.requests == 0


@pytest.mark.parametrize(
    "addresses",
    [["127.0.0.1"], ["169.254.169.254"], ["10.0.0.7"], ["192.168.1.2"], ["::1"], ["fd00::1"], ["0.0.0.0"],  # noqa: S104
     ["93.184.215.14", "10.0.0.7"], ["100.64.0.1"], ["::ffff:127.0.0.1"]],
)  # fmt: skip
def test_dns_answers_with_any_non_public_address_are_refused_before_connecting(addresses: list[str]) -> None:
    http, connects, _ = client(addresses=addresses)
    with pytest.raises(EgressDenied) as error:
        http.post_form(ENDPOINT, {"data": "q"})
    assert error.value.reason == "non_public_address" and connects == [] and http.requests == 0


def test_dns_failure_is_transient_and_makes_no_connection() -> None:
    def broken(host: str) -> list[str]:
        raise socket.gaierror("no such host")

    http = PinnedHttpsClient(POLICY, resolver=broken, connect=lambda *a: pytest.fail("connected"))
    with pytest.raises(UpstreamTransient) as error:
        http.post_form(ENDPOINT, {"data": "q"})
    assert error.value.reason == "dns_failure"


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_refused_not_followed(status: int) -> None:
    http, connects, _ = client(FakeResponse(status, headers={"Location": "http://169.254.169.254/"}))
    with pytest.raises(EgressDenied) as error:
        http.post_form(ENDPOINT, {"data": "q"})
    assert error.value.reason == "redirect_refused" and len(connects) == 1


@pytest.mark.parametrize(
    ("status", "header", "reason", "retry_after"),
    [
        (429, "7", "rate_limited", 7.0),
        (429, None, "rate_limited", None),
        (503, "12", "unavailable", 12.0),
        (429, "Wed, 21 Oct 2026 07:28:00 GMT", "rate_limited", None),
        (429, "100000", "rate_limited", None),
        (429, "-3", "rate_limited", None),
    ],
)
def test_rate_limits_become_typed_transients_with_bounded_retry_after(
    status: int, header: str | None, reason: str, retry_after: float | None
) -> None:
    http, _, _ = client(FakeResponse(status, headers={"Retry-After": header} if header else {}))
    with pytest.raises(UpstreamTransient) as error:
        http.post_form(ENDPOINT, {"data": "q"})
    assert (error.value.reason, error.value.retry_after) == (reason, retry_after)


def test_other_errors_and_oversized_bodies_are_permanent() -> None:
    http, _, _ = client(FakeResponse(400))
    with pytest.raises(UpstreamError) as error:
        http.post_form(ENDPOINT, {"data": "q"})
    assert error.value.reason == "http_400"
    http, _, connections = client(FakeResponse(200, b"x" * 65))
    with pytest.raises(ResponseTooLarge):
        http.post_form(ENDPOINT, {"data": "q"})
    assert connections[0].closed


def test_timeouts_are_transient() -> None:
    def slow(ip: str, host: str, timeout: float) -> FakeConnection:
        raise TimeoutError

    http = PinnedHttpsClient(POLICY, resolver=lambda host: ["93.184.215.14"], connect=slow)
    with pytest.raises(UpstreamTransient) as error:
        http.post_form(ENDPOINT, {"data": "q"})
    assert error.value.reason == "timeout"


def test_proxy_environment_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.9:3128")
    monkeypatch.setenv("ALL_PROXY", "http://10.0.0.9:3128")
    http, connects, _ = client()
    http.post_form(ENDPOINT, {"data": "q"})
    assert connects[0][0] == "93.184.215.14"


# --- area and query builder (LIVE-03/04) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["", "31,74,32", "a,b,c,d", "nan,74,31.6,74.5", "31.6,74,31.4,74.5", "30.0,73.0,32.0,75.0",
     "-31.6,74.1,-31.4,74.5", "51.4,-0.2,51.6,0.1", "31.4,74.1,31.6,inf"],
)  # fmt: skip
def test_bbox_must_be_explicit_finite_small_and_plausible(raw: str) -> None:
    with pytest.raises(BBoxError):
        parse_bbox(raw)


def test_query_is_a_fixed_template_with_only_validated_numbers() -> None:
    bbox = parse_bbox("31.30,74.10,31.70,74.55")
    assert osm.build_query(bbox, 31) == (
        '[out:json][timeout:20];nwr["amenity"="school"](31.300000,74.100000,31.700000,74.550000);out center 31;'
    )
    for limit in (0, 32, 1000):
        with pytest.raises(ValueError, match="limit"):
            osm.build_query(bbox, limit)


@pytest.mark.parametrize("key", ["node/0", "way/-1", "area/5", "node/1/../../x", "node/abc", "https://x/node/1"])
def test_provenance_urls_come_only_from_validated_element_keys(key: str) -> None:
    with pytest.raises(ValueError, match="invalid"):
        osm.provenance_url(key)
    assert osm.provenance_url("relation/42") == "https://www.openstreetmap.org/relation/42"


# --- activation settings (LIVE-01) --------------------------------------------------------------------------

BASE = {
    "DATABASE_URL": "postgresql://u:p@postgres:5432/db",
    "REDIS_URL": "redis://redis:6379/0",
    "HERMECIOUS_ENV": "development",
    "HERMECIOUS_ALLOWED_ORIGINS": "http://localhost:3000",
}
ACTIVE = {
    "HERMECIOUS_OSM_ENABLED": "true",
    "HERMECIOUS_OSM_REVIEWED_BY": "owner@example.invalid",
    "HERMECIOUS_OSM_REVIEWED_AT": "2026-10-23T00:00:00+00:00",
    "HERMECIOUS_OSM_BBOX": "31.30,74.10,31.70,74.55",
    "HERMECIOUS_OSM_BBOX_CITATION": "operator-chosen test box",
}


@pytest.fixture
def set_env(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    for name in [*BASE, *ACTIVE, "HERMECIOUS_OSM_ENDPOINT"]:
        monkeypatch.delenv(name, raising=False)

    def apply(**values: str) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return apply


def test_osm_is_disabled_by_default_and_the_descriptor_fails_closed(set_env: Callable[..., None]) -> None:
    set_env(**BASE)
    settings = load_settings()
    assert settings.osm_enabled is False
    descriptor = osm.descriptor_from_settings(settings)
    assert descriptor.enabled is False and descriptor.reviewed_by is None


@pytest.mark.parametrize(
    ("override", "named"),
    [
        ({"HERMECIOUS_OSM_REVIEWED_BY": ""}, "HERMECIOUS_OSM_REVIEWED_BY"),
        ({"HERMECIOUS_OSM_REVIEWED_AT": "2026-10-23T00:00:00"}, "HERMECIOUS_OSM_REVIEWED_AT"),
        ({"HERMECIOUS_OSM_BBOX": "30.0,73.0,32.0,75.0"}, "HERMECIOUS_OSM_BBOX"),
        ({"HERMECIOUS_OSM_BBOX_CITATION": ""}, "HERMECIOUS_OSM_BBOX_CITATION"),
        ({"HERMECIOUS_OSM_ENDPOINT": "https://evil.example/api/interpreter"}, "HERMECIOUS_OSM_ENDPOINT"),
        ({"HERMECIOUS_OSM_ENDPOINT": "http://overpass-api.de/api/interpreter"}, "HERMECIOUS_OSM_ENDPOINT"),
    ],
)
def test_enabling_osm_requires_every_reviewed_activation_setting(
    set_env: Callable[..., None], override: dict[str, str], named: str
) -> None:
    set_env(**BASE, **{**ACTIVE, **override})
    with pytest.raises(SettingsError) as error:
        load_settings()
    assert named in str(error.value)
    assert "evil.example" not in str(error.value)


def test_fully_reviewed_activation_enables_the_descriptor(set_env: Callable[..., None]) -> None:
    set_env(**BASE, **ACTIVE)
    descriptor = osm.descriptor_from_settings(load_settings())
    assert descriptor.enabled and descriptor.reviewed_by == "owner@example.invalid"
    assert descriptor.max_storage_class == "metadata_only" and descriptor.request_quota == 3
    assert "OpenStreetMap contributors" in str(descriptor.attribution)


# --- request_json classification (P5.1 WAAD-06/07 transport layer; audit F140) ---------------------------------


class ScriptedConnection(FakeConnection):
    """A connection whose write or response step fails the way a real socket would."""

    def __init__(
        self, response: FakeResponse, *, on_request: Exception | None = None, on_response: Exception | None = None
    ) -> None:
        super().__init__(response)
        self.on_request, self.on_response = on_request, on_response

    def request(self, method: str, url: str, body: Any = None, headers: Any = None) -> None:
        super().request(method, url, body, headers)
        if self.on_request is not None:
            raise self.on_request

    def getresponse(self) -> FakeResponse:
        if self.on_response is not None:
            raise self.on_response
        return self.response


def scripted(
    connection: ScriptedConnection, monotonic: Callable[[], float] | None = None
) -> tuple[PinnedHttpsClient, list[str]]:
    connects: list[str] = []

    def connect(ip: str, host: str, timeout: float) -> ScriptedConnection:
        connects.append(ip)
        return connection

    extra: dict[str, Any] = {"monotonic": monotonic} if monotonic else {}
    return PinnedHttpsClient(POLICY, resolver=lambda host: ["93.184.215.14"], connect=connect, **extra), connects


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("read timed out"), ConnectionResetError("reset"), http.client.RemoteDisconnected("closed"),
     ssl.SSLError("bad record mac")],
)  # fmt: skip
def test_request_json_failure_after_the_write_is_uncertain_never_transient(failure: Exception) -> None:
    connection = ScriptedConnection(FakeResponse(200), on_response=failure)
    http_client, connects = scripted(connection)
    with pytest.raises(UpstreamUncertain):
        http_client.request_json("POST", ENDPOINT, body={"to": "x"})
    assert len(connection.sent) == 1 and connects == ["93.184.215.14"] and connection.closed
    assert http_client.requests == 1


def test_request_json_failure_while_writing_is_uncertain() -> None:
    connection = ScriptedConnection(FakeResponse(200), on_request=BrokenPipeError("half written"))
    http_client, _ = scripted(connection)
    with pytest.raises(UpstreamUncertain):
        http_client.request_json("POST", ENDPOINT, body={"to": "x"})
    assert connection.closed


@pytest.mark.parametrize(
    ("failure", "reason"),
    [(TimeoutError(), "connect_timeout"), (ConnectionRefusedError(), "connect_failed"),
     (ssl.SSLCertVerificationError("bad cert"), "connect_failed")],
)  # fmt: skip
def test_request_json_failure_before_any_write_is_transient(failure: Exception, reason: str) -> None:
    def refuse(ip: str, host: str, timeout: float) -> FakeConnection:
        raise failure

    http_client = PinnedHttpsClient(POLICY, resolver=lambda host: ["93.184.215.14"], connect=refuse)
    with pytest.raises(UpstreamTransient) as error:
        http_client.request_json("POST", ENDPOINT, body={"to": "x"})
    assert not isinstance(error.value, UpstreamUncertain) and error.value.reason == reason


def test_request_json_caps_the_body_refuses_redirects_and_returns_other_statuses() -> None:
    http_client, _, _ = client(FakeResponse(200, b"x" * 65))
    with pytest.raises(ResponseTooLarge):
        http_client.request_json("GET", ENDPOINT)
    for status in (301, 302, 307, 308):
        http_client, _, _ = client(FakeResponse(status, headers={"Location": "http://169.254.169.254/"}))
        with pytest.raises(EgressDenied) as error:
            http_client.request_json("GET", ENDPOINT)
        assert error.value.reason == "redirect_refused"
    http_client, _, _ = client(FakeResponse(400, b'{"error":{}}'))
    assert http_client.request_json("POST", ENDPOINT, body={}) == (400, b'{"error":{}}')


@pytest.mark.parametrize("addresses", [["127.0.0.1"], ["10.0.0.7"], ["169.254.169.254"], ["93.184.215.14", "::1"]])
def test_request_json_refuses_non_public_dns_before_connecting(addresses: list[str]) -> None:
    http_client, connects, _ = client(addresses=addresses)
    with pytest.raises(EgressDenied) as error:
        http_client.request_json("POST", ENDPOINT, body={}, bearer="secret-token")
    assert error.value.reason == "non_public_address" and connects == [] and http_client.requests == 0


def test_request_json_sends_the_bearer_only_as_a_header_and_refuses_other_methods() -> None:
    http_client, _, connections = client(FakeResponse(200, b"{}"))
    http_client.request_json("GET", ENDPOINT, query={"fields": "id"}, bearer="secret-token")
    method, target, body, headers = connections[0].sent[0]
    assert (method, target, body) == ("GET", "/api/interpreter?fields=id", None)
    assert headers["Authorization"] == "Bearer secret-token" and "secret-token" not in target
    for method_name in ("PUT", "DELETE", "PATCH", "get"):
        refusing = PinnedHttpsClient(POLICY, resolver=lambda host: pytest.fail("resolved"))
        with pytest.raises(EgressDenied) as error:
            refusing.request_json(method_name, ENDPOINT)
        assert error.value.reason == "method_not_allowed" and refusing.requests == 0


# --- one total deadline per request (audit F053 / F145) --------------------------------------------------------


class Monotonic:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class SlowResponse(FakeResponse):
    """A body that does arrive, but only after the clock has moved on (a trickling peer)."""

    def __init__(self, clock: Monotonic, seconds: float, body: bytes = b"{}") -> None:
        super().__init__(200, body)
        self.clock, self.seconds = clock, seconds

    def read(self, amt: int | None = None) -> bytes:
        self.clock.now += self.seconds
        return super().read(amt)


def test_a_body_trickling_past_the_total_deadline_fails_as_a_timeout() -> None:
    clock = Monotonic()
    connection = ScriptedConnection(SlowResponse(clock, POLICY.timeout_seconds + 0.5))
    http_client, _ = scripted(connection, clock)
    with pytest.raises(UpstreamTransient) as error:
        http_client.post_form(ENDPOINT, {"data": "q"})
    assert error.value.reason == "timeout" and connection.closed

    clock = Monotonic()
    connection = ScriptedConnection(SlowResponse(clock, POLICY.timeout_seconds + 0.5))
    http_client, _ = scripted(connection, clock)
    with pytest.raises(UpstreamUncertain):  # a send may have been accepted: never "transient", never resent
        http_client.request_json("POST", ENDPOINT, body={})
    assert connection.closed


def test_slow_headers_count_against_the_same_deadline() -> None:
    clock = Monotonic()

    class SlowHeaders(ScriptedConnection):
        def getresponse(self) -> FakeResponse:
            clock.now += POLICY.timeout_seconds
            return self.response

    http_client, _ = scripted(SlowHeaders(FakeResponse(200, b"{}")), clock)
    with pytest.raises(UpstreamTransient) as error:
        http_client.post_form(ENDPOINT, {"data": "q"})
    assert error.value.reason == "timeout"


def test_a_response_inside_the_deadline_is_returned() -> None:
    clock = Monotonic()
    http_client, _ = scripted(ScriptedConnection(SlowResponse(clock, POLICY.timeout_seconds - 0.5, b"ok")), clock)
    assert http_client.post_form(ENDPOINT, {"data": "q"}) == b"ok"


def test_the_pinned_socket_bounds_a_trickling_peer_by_one_absolute_deadline() -> None:
    """Real sockets, no network: a per-recv timeout alone would let this peer hold the read for about 3 s."""
    left, right = socket.socketpair()
    reader = _DeadlineSocket(fileno=left.detach())
    reader.settimeout(0.4)  # per-operation timeout, never reached by a one-byte-per-0.1 s peer
    stop = threading.Event()

    def trickle() -> None:
        try:
            for _ in range(30):
                if stop.wait(0.1):
                    return
                right.sendall(b"x")
        except OSError:
            return

    sender = threading.Thread(target=trickle)
    sender.start()
    reader.deadline = time.monotonic() + 0.5
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            reader.makefile("rb").read(100)
        assert time.monotonic() - started < 1.5
    finally:
        stop.set()
        sender.join(timeout=5)
        reader.close()
        right.close()


def test_the_pinned_tls_connector_uses_the_deadline_socket() -> None:
    assert issubclass(_DeadlineSSLSocket, _DeadlineSocket) and issubclass(_DeadlineSSLSocket, ssl.SSLSocket)
    with pytest.raises(TimeoutError):
        _remaining(time.monotonic() - 0.01)
