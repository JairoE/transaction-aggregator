"""Synchronous Web Push boundary. Run validation and delivery outside transactions."""

from __future__ import annotations

import json
import re
import socket
import ssl
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import (
    HTTPException,
    HTTPSConnection,
    RemoteDisconnected,
    parse_headers,
)
from io import BufferedReader, RawIOBase
from ipaddress import IPv6Address, ip_address
from math import ceil
from threading import Event
from time import monotonic
from typing import BinaryIO, Literal, Protocol
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPusher

from app.config import Settings
from app.push.identity import VapidIdentity, load_identity

PROVIDER_TIMEOUT_SECONDS = 15
_MAX_INTERIM_RESPONSES = 8
_MAX_STATUS_LINE_BYTES = 8192
Outcome = Literal["accepted", "expired", "transient", "permanent", "unknown"]
Payload = dict[str, str]


@dataclass(frozen=True)
class SendBudget:
    """The worker's outer deadline includes executor queueing and DNS."""

    deadline: float
    remaining_ttl: Callable[[], int]
    cancelled: Event = field(default_factory=Event)


send_budget: ContextVar[SendBudget | None] = ContextVar("send_budget", default=None)


@dataclass(frozen=True, repr=False)
class Subscription:
    endpoint: str
    p256dh: str
    auth: str


@dataclass(frozen=True)
class SendResult:
    outcome: Outcome
    status: int | None = None
    retry_after_seconds: int | None = None


class Transport(Protocol):
    simulated: bool

    def send(
        self, subscription: Subscription, payload: Payload, ttl_seconds: int
    ) -> SendResult: ...


class RecordingTransport:
    """Explicit simulation with scripted outcomes. Never resolve or contact a host."""

    simulated = True

    def __init__(self, results: Iterable[SendResult] = ()) -> None:
        self.calls: list[tuple[Subscription, Payload, int]] = []
        self.results = deque(results)

    def send(
        self, subscription: Subscription, payload: Payload, ttl_seconds: int
    ) -> SendResult:
        self.calls.append((subscription, payload.copy(), ttl_seconds))
        return self.results.popleft() if self.results else SendResult("accepted", 201)


@dataclass(frozen=True, repr=False)
class _Destination:
    host: str
    path: str
    family: int
    address: str


# Only provider-issued opaque path segments. No normalization, escapes, query
# parameters, credentials, IPs, explicit ports, or alternate URL spellings.
_ENDPOINT = re.compile(
    r"https://(?P<host>"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+push\.apple\.com"
    r"|fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com"
    r")(?P<path>(?:/[a-zA-Z0-9._~:-]+)+)"
)

_STATUS_LINE = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?\r?\n")

_ASCTIME_HTTP_DATE = re.compile(
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
    r"(?: [1-9]|[0-9]{2}) [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}"
)
_RFC850_HTTP_DATE = re.compile(
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    r"[0-9]{2}-(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-"
    r"(?P<year>[0-9]{2}) [0-9]{2}:[0-9]{2}:[0-9]{2} GMT"
)


def _decode(value: str, size: int) -> bytes:
    if not isinstance(value, str) or len(value) != (size * 8 + 5) // 6:
        raise ValueError
    raw = urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if urlsafe_b64encode(raw).decode("ascii").rstrip("=") != value:
        raise ValueError
    return raw


def validate_subscription(subscription: Subscription) -> _Destination:
    """Validate at registration and again at dispatch. DNS failures are retryable."""

    endpoint = subscription.endpoint
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        raise ValueError("Invalid push endpoint")
    match = _ENDPOINT.fullmatch(endpoint)
    if not match or any(s in {".", ".."} for s in match["path"].split("/")):
        raise ValueError("Invalid push endpoint")
    try:
        point = _decode(subscription.p256dh, 65)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        _decode(subscription.auth, 16)
    except ValueError:
        raise ValueError("Invalid push credentials") from None

    host = match["host"]
    if len(host) > 253:
        raise ValueError("Invalid push host")
    try:
        answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise OSError("Push provider unavailable") from None
    if not answers:
        raise OSError("Push provider unavailable")
    for _, _, _, _, sockaddr in answers:
        address = ip_address(sockaddr[0])
        if (
            not address.is_global
            or address.is_multicast
            or address.is_reserved
            or (isinstance(address, IPv6Address) and address.is_site_local)
        ):
            raise ValueError("Invalid push destination")
    family, _, _, _, sockaddr = answers[0]
    return _Destination(host, match["path"], family, sockaddr[0])


def _message(payload: Payload, ttl_seconds: int) -> bytes:
    if payload == {"kind": "test"}:
        limit = 300
    elif (
        payload.keys() == {"kind", "report_id"}
        and payload["kind"] == "report"
        and isinstance(payload["report_id"], str)
        and str(UUID(payload["report_id"])) == payload["report_id"]
    ):
        limit = 86400
    else:
        raise ValueError("Invalid push payload")
    if type(ttl_seconds) is not int or not 0 < ttl_seconds <= limit:
        raise ValueError("Invalid push lifetime")
    return json.dumps(payload, separators=(",", ":")).encode()


def _parse_retry_date(value: str, now: datetime) -> datetime:
    rfc850 = _RFC850_HTTP_DATE.fullmatch(value)
    if not rfc850:
        return parsedate_to_datetime(value)

    # Parse with a leap year, then validate the date in the resolved year.
    start, end = rfc850.span("year")
    when = parsedate_to_datetime(value[:start] + "2000" + value[end:])
    utc_now = now.astimezone(UTC)
    # Choose the latest matching year no more than 50 years in the future.
    limit_year = utc_now.year + 50
    year = limit_year - (limit_year - int(rfc850["year"])) % 100
    if year == limit_year and when > utc_now.replace(year=2000):
        year -= 100
    return when.replace(year=year)


def _retry_delay(value: str | None, now: datetime) -> int | None:
    if not value:
        return None
    value = value.strip()
    # Never schedule another attempt beyond the longest possible lifetime.
    if re.fullmatch(r"[0-9]+", value):
        seconds = value.lstrip("0") or "0"
        return min(int(seconds), 86400) if len(seconds) <= 10 else 86400
    # HTTP-date forms are at most 33 characters. Bound the permissive parser.
    if len(value) > 64:
        return None
    try:
        when = _parse_retry_date(value, now)
        if when.tzinfo is None:
            if not _ASCTIME_HTTP_DATE.fullmatch(value):
                return None
            # HTTP's legacy asctime format implies UTC.
            when = when.replace(tzinfo=UTC)
        return max(0, min(ceil((when - now).total_seconds()), 86400))
    except (ValueError, OverflowError, TypeError):
        return None


def classify_response(
    status: int, retry_after: str | None, now: datetime
) -> SendResult:
    if 200 <= status < 300:
        return SendResult("accepted", status)
    if status in {404, 410}:
        return SendResult("expired", status)
    if status == 429 or 500 <= status < 600:
        return SendResult("transient", status, _retry_delay(retry_after, now))
    return SendResult("permanent", status)


class _ResponseStream(RawIOBase):
    """Apply the original deadline to each read from the pinned TLS socket."""

    def __init__(
        self,
        raw: BinaryIO,
        sock: ssl.SSLSocket,
        remaining: Callable[[], float],
    ) -> None:
        super().__init__()
        self.raw = raw
        self.sock = sock
        self.remaining = remaining

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:
        self.sock.settimeout(self.remaining())
        size = self.raw.readinto(buffer)
        if not size:
            # The response body is never read. EOF here means incomplete headers.
            raise RemoteDisconnected
        return size


def _read_final_response(
    stream: BufferedReader, now: Callable[[], datetime]
) -> SendResult:
    # http.client's response parser skips only 100. Keep one buffered stream
    # across all header blocks so a read-ahead cannot discard the final response.
    for _ in range(_MAX_INTERIM_RESPONSES + 1):
        line = stream.readline(_MAX_STATUS_LINE_BYTES + 1)
        status_line = _STATUS_LINE.fullmatch(line)
        if not status_line or len(line) > _MAX_STATUS_LINE_BYTES:
            raise HTTPException("Invalid push provider status")
        status = int(status_line[1])
        if status == 101:
            # A protocol switch ends HTTP framing without a final acknowledgement.
            return SendResult("unknown")
        headers = parse_headers(stream)
        if status >= 200:
            return classify_response(status, headers.get("Retry-After"), now())
    return SendResult("unknown")


class WebPushTransport:
    simulated = False

    def __init__(
        self,
        identity: VapidIdentity,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.identity = identity
        self.now = now

    def send(
        self, subscription: Subscription, payload: Payload, ttl_seconds: int
    ) -> SendResult:
        deadline = monotonic() + PROVIDER_TIMEOUT_SECONDS
        try:
            message = _message(payload, ttl_seconds)
            target = validate_subscription(subscription)
            body = WebPusher(
                {
                    "endpoint": subscription.endpoint,
                    "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
                }
            ).encode(message)["body"]
            token = jwt.encode(
                {
                    "aud": f"https://{target.host}",
                    "sub": self.identity.subject,
                    "exp": int(self.now().timestamp()) + 3600,
                },
                self.identity.private_key,
                algorithm="ES256",
            )
            headers = {
                "Authorization": f"vapid t={token},k={self.identity.public_key}",
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": str(ttl_seconds),
            }
        except OSError:
            return SendResult("transient")
        except Exception:
            # Provider libraries can include subscription data in their errors.
            return SendResult("permanent")
        return self._post(target, body, headers, deadline)

    def _post(
        self,
        target: _Destination,
        body: bytes,
        headers: dict[str, str],
        deadline: float,
    ) -> SendResult:
        # A cancelled asyncio waiter cannot interrupt a running resolver.
        # Check its signal before connecting, submitting or reading again.
        budget = send_budget.get()
        if budget is not None:
            deadline = min(deadline, budget.deadline)

        def remaining() -> float:
            seconds = deadline - monotonic()
            if seconds <= 0 or (budget is not None and budget.cancelled.is_set()):
                raise TimeoutError
            return seconds

        # One direct request. http.client neither uses proxy settings nor follows
        # redirects. Pin the checked IP while retaining the hostname for TLS/Host.
        submitted = False
        try:
            # SSLContext avoids create_default_context's ambient SSLKEYLOGFILE.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            connection = HTTPSConnection(
                target.host, context=context, timeout=remaining()
            )
            connection.set_debuglevel(0)
            connection.auto_open = False
            with (
                closing(connection),
                socket.socket(target.family, socket.SOCK_STREAM) as sock,
            ):
                sock.settimeout(remaining())
                sock.connect((target.address, 443))
                sock.settimeout(remaining())
                connection.sock = context.wrap_socket(sock, server_hostname=target.host)
                if budget is not None:
                    # DNS and the TLS handshake consume part of the event TTL.
                    ttl = budget.remaining_ttl()
                    if ttl <= 0:
                        raise TimeoutError
                    headers["TTL"] = str(min(ttl, int(headers["TTL"])))
                connection.sock.settimeout(remaining())
                submitted = True
                connection.request("POST", target.path, body, headers)
                with (
                    connection.sock.makefile("rb", buffering=0) as raw,
                    BufferedReader(
                        _ResponseStream(raw, connection.sock, remaining)
                    ) as response,
                ):
                    result = _read_final_response(response, self.now)
                    remaining()
                    return result
        except Exception:
            # Once POST starts, a lost acknowledgement must never cause replay.
            return SendResult("unknown" if submitted else "transient")


def build_transport(settings: Settings) -> Transport | None:
    """None means unavailable. Test and demo cannot select a live sender."""

    identity = load_identity(settings)
    if identity is None:
        return None
    if settings.environment in {"test", "demo"}:
        return RecordingTransport()
    return WebPushTransport(identity)
