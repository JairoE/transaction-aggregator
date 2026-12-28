"""Exercise actual HTTP framing, encryption and VAPID with no network I/O."""

import io
import json
import logging
import socket
import ssl
from base64 import urlsafe_b64encode
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import MagicMock, Mock

import http_ece
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.push.identity import VapidIdentity
from app.push.transport import (
    RecordingTransport,
    SendResult,
    Subscription,
    WebPushTransport,
    classify_response,
    validate_subscription,
)

NOW = datetime(2026, 2, 1, tzinfo=UTC)
HOST = "web.push.apple.com"
ENDPOINT = f"https://{HOST}/secret-endpoint"
AUTH = bytes(range(16))
REPORT = {"kind": "report", "report_id": "40195018-c431-489b-a42f-893835c0fab9"}
TEST = {"kind": "test"}


def encode(value):
    return urlsafe_b64encode(value).decode().rstrip("=")


@pytest.fixture
def receiver():
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture
def subscription(receiver):
    point = receiver.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return Subscription(ENDPOINT, encode(point), encode(AUTH))


@pytest.fixture
def sender():
    key = ec.generate_private_key(ec.SECP256R1())
    return WebPushTransport(
        VapidIdentity(key, "mailto:notify@example.com", 3), lambda: NOW
    )


def answer(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return family, socket.SOCK_STREAM, 6, "", (ip, 443)


@pytest.fixture(autouse=True)
def wire(monkeypatch):
    # No actual DNS, socket or TLS handshake. Leave real http.client intact.
    dns = Mock(return_value=[answer("1.1.1.1")])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    sock = MagicMock()
    sock.__enter__.return_value = sock
    monkeypatch.setattr(socket, "socket", Mock(return_value=sock))
    tls = MagicMock()
    tls.makefile.return_value = io.BytesIO(b"HTTP/1.1 201 Created\r\n\r\n")

    def handshake(context, sock, *, server_hostname):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert context.keylog_filename is None
        assert server_hostname == HOST
        return tls

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", handshake)
    monkeypatch.setenv("HTTPS_PROXY", "http://forbidden.invalid")
    return dns, sock, tls


@pytest.mark.parametrize(
    "host",
    [
        HOST,
        "a.b-1.push.apple.com",
        "fcm.googleapis.com",
        "updates.push.services.mozilla.com",
    ],
)
def test_providers(subscription, host):
    validate_subscription(
        replace(subscription, endpoint=f"https://{host}/send/token:a-b_1")
    )


@pytest.mark.parametrize(
    "url",
    [
        ENDPOINT.replace("https:", "http:"),
        ENDPOINT.upper(),
        f"https://{HOST}/",
        f"https://{HOST}",
        f"https://{HOST}:8443/path",
        f"https://{HOST}@evil.example/path",
        f"https://user@{HOST}/path",
        f"https://{HOST}.evil.example/path",
        "https://evilpush.apple.com/x",
        "https://push.apple.com/x",
        "https://.push.apple.com/x",
        "https://-a.push.apple.com/x",
        "https://x.fcm.googleapis.com/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        ENDPOINT + "#",
        ENDPOINT + "?url=https://example.com",
        ENDPOINT + "%2f",
        ENDPOINT + "/../token",
        ENDPOINT + "//token",
        ENDPOINT + "\\test",
        ENDPOINT + "\n",
        ENDPOINT + "a" * 2048,
    ],
)
def test_rejects_ambiguous_or_unapproved_endpoints(subscription, url, wire):
    with pytest.raises(ValueError):
        validate_subscription(replace(subscription, endpoint=url))
    wire[0].assert_not_called()


@pytest.mark.parametrize(
    "key,value",
    [
        ("p256dh", encode(b"\x04" + bytes(64))),
        ("p256dh", encode(b"\x02" + bytes(32))),
        ("auth", encode(bytes(15))),
        ("auth", encode(bytes(17))),
        ("auth", "?" * 22),
        ("auth", "A" * 21 + "B"),
        ("auth", "a" * 10000),
    ],
)
def test_rejects_bad_credentials_before_resolution(subscription, key, value, wire):
    with pytest.raises(ValueError, match="Invalid push credentials"):
        validate_subscription(replace(subscription, **{key: value}))
    wire[0].assert_not_called()


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "192.0.2.1",
        "224.0.0.1",
        "::1",
        "fc00::1",
        "fe80::1",
        "fec0::1",
        "::ffff:10.0.0.1",
        "2001:db8::1",
    ],
)
def test_rechecks_all_dns_records_before_dispatch(subscription, sender, ip, wire):
    dns, sock, _ = wire
    validate_subscription(subscription)
    dns.return_value = [answer("1.1.1.1"), answer(ip)]
    assert sender.send(subscription, TEST, 300) == SendResult("permanent")
    sock.connect.assert_not_called()


@pytest.mark.parametrize(
    "payload,ttl",
    [
        ({"kind": "test", "owner_id": "synthetic"}, 300),
        ({"kind": "test", "url": "https://example.com"}, 300),
        ({"kind": "report", "report_id": "invalid"}, 60),
        (REPORT | {"amount": "10.50"}, 60),
        (TEST, 301),
        (REPORT, 86401),
        (TEST, 0),
    ],
)
def test_only_private_payloads_and_bounded_ttl(
    subscription, sender, wire, payload, ttl
):
    assert sender.send(subscription, payload, ttl) == SendResult("permanent")
    wire[0].assert_not_called()


@pytest.mark.parametrize("payload,ttl", [(REPORT, 4200), (TEST, 300)])
def test_encrypted_post_bound_to_provider_and_device(
    subscription, receiver, sender, wire, payload, ttl, caplog, capsys
):
    dns, sock, tls = wire
    caplog.set_level(logging.DEBUG)
    assert sender.send(subscription, payload, ttl) == SendResult("accepted", 201)
    dns.assert_called_once_with(HOST, 443, type=socket.SOCK_STREAM)
    sock.connect.assert_called_once_with(("1.1.1.1", 443))
    for stream in (sock, tls):
        assert stream.settimeout.called
        assert all(0 < call.args[0] <= 15 for call in stream.settimeout.call_args_list)

    request = b"".join(call.args[0] for call in tls.sendall.call_args_list)
    head, body = request.split(b"\r\n\r\n", 1)
    line, *fields = head.decode().split("\r\n")
    assert line == "POST /secret-endpoint HTTP/1.1"
    headers = dict(field.split(": ", 1) for field in fields)
    assert headers["Host"] == HOST
    assert headers["TTL"] == str(ttl)
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["Content-Type"] == "application/octet-stream"
    assert b"kind" not in body
    assert (
        json.loads(http_ece.decrypt(body, private_key=receiver, auth_secret=AUTH))
        == payload
    )
    auth = headers["Authorization"]
    assert auth.startswith("vapid t=")
    token, key = auth.removeprefix("vapid t=").split(",k=")
    assert key == sender.identity.public_key
    claims = jwt.decode(
        token,
        sender.identity.private_key.public_key(),
        algorithms=["ES256"],
        audience=f"https://{HOST}",
        options={"verify_exp": False},
    )
    assert claims["exp"] == int(NOW.timestamp()) + 3600
    assert claims["sub"] == sender.identity.subject
    output = capsys.readouterr()
    rendered = repr(subscription) + caplog.text + output.out + output.err
    for sensitive in ("secret-endpoint", subscription.auth, subscription.p256dh, token):
        assert sensitive not in rendered


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_provider_redirect_is_never_followed(sender, subscription, wire, status):
    dns, sock, tls = wire
    tls.makefile.return_value = io.BytesIO(
        f"HTTP/1.1 {status} Redirect\r\nLocation: https://evil.example/x\r\n\r\n".encode()
    )
    assert sender.send(subscription, TEST, 300) == SendResult("permanent", status)
    assert dns.call_count == sock.connect.call_count == tls.makefile.call_count == 1


@pytest.mark.parametrize(
    "final_status,expected",
    [
        (201, SendResult("accepted", 201)),
        (410, SendResult("expired", 410)),
        (429, SendResult("transient", 429, 123)),
        (307, SendResult("permanent", 307)),
    ],
)
def test_informational_responses_use_the_final_status(
    sender, subscription, wire, final_status, expected
):
    dns, sock, tls = wire
    tls.makefile.return_value = io.BytesIO(
        b"HTTP/1.1 100 Continue\r\n\r\n"
        b"HTTP/1.1 103 Early Hints\r\nRetry-After: 999\r\n\r\n"
        b"HTTP/1.1 102 Processing\r\n\r\n"
        + f"HTTP/1.1 {final_status} Final\r\n".encode()
        + b"Retry-After: 123\r\nLocation: https://evil.example/x\r\n\r\n"
    )
    assert sender.send(subscription, TEST, 60) == expected
    assert dns.call_count == sock.connect.call_count == tls.makefile.call_count == 1


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(b"HTTP/1.1 103 Early Hints\r\n\r\n", id="eof-after-interim"),
        pytest.param(
            b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 201 Created\r\n",
            id="incomplete-final-headers",
        ),
        pytest.param(
            b"HTTP/1.1 101 Switching Protocols\r\n\r\nHTTP/1.1 201 Created\r\n\r\n",
            id="protocol-switch",
        ),
        pytest.param(
            b"HTTP/1.1 100 Continue\r\n\r\n" * 9 + b"HTTP/1.1 201 Created\r\n\r\n",
            id="interim-limit",
        ),
    ],
)
def test_missing_final_response_is_unknown(sender, subscription, wire, response):
    dns, sock, tls = wire
    tls.makefile.return_value = io.BytesIO(response)
    assert sender.send(subscription, TEST, 60) == SendResult("unknown")
    assert dns.call_count == sock.connect.call_count == tls.makefile.call_count == 1


def test_interim_response_does_not_reset_the_read_deadline(
    sender, subscription, wire, monkeypatch
):
    clock = Mock(return_value=0)
    monkeypatch.setattr("app.push.transport.monotonic", clock)

    interim = b"HTTP/1.1 103 Early Hints\r\n\r\n"
    final = b"HTTP/1.1 201 Created\r\n\r\n"

    class DelayedFinal(io.BytesIO):
        def readinto(self, buffer):
            # Model an interim response that arrives just before expiry,
            # followed by a final response that requires a separate read.
            if self.tell() == 0:
                result = super().readinto(memoryview(buffer)[: len(interim)])
                clock.return_value = 16
                return result
            pytest.fail("Final response read after the shared deadline")

    wire[2].makefile.return_value = DelayedFinal(interim + final)

    assert sender.send(subscription, TEST, 60) == SendResult("unknown")


@pytest.mark.parametrize(
    "stage,outcome",
    [
        ("dns", "transient"),
        ("connect", "transient"),
        ("write", "unknown"),
        ("read", "unknown"),
    ],
)
def test_timeouts_are_sanitized_and_ambiguous_sends_are_not_replayed(
    sender, subscription, wire, stage, outcome, caplog
):
    dns, sock, tls = wire
    failure = dict(dns=dns, connect=sock.connect, write=tls.sendall, read=tls.makefile)[
        stage
    ]
    failure.side_effect = TimeoutError(f"{ENDPOINT} {subscription.auth}")
    result = sender.send(subscription, TEST, 60)
    assert result == SendResult(outcome)
    assert failure.call_count == 1
    assert ENDPOINT not in repr(result) + caplog.text
    assert subscription.auth not in repr(result) + caplog.text


@pytest.mark.parametrize(
    "status,outcome",
    [
        (200, "accepted"),
        (204, "accepted"),
        (404, "expired"),
        (410, "expired"),
        (429, "transient"),
        (500, "transient"),
        (503, "transient"),
        (400, "permanent"),
        (401, "permanent"),
        (403, "permanent"),
        (413, "permanent"),
    ],
)
def test_classification(status, outcome):
    assert classify_response(status, "45", NOW) == SendResult(
        outcome, status, 45 if outcome == "transient" else None
    )


@pytest.mark.parametrize(
    "value,delay",
    [
        ("Sun, 01 Feb 2026 00:03:00 GMT", 180),
        ("Sun Feb  1 00:03:00 2026", 180),
        ("Sun, 01 Feb 2026 00:03:00", None),
        ("-1", None),
        ("invalid", None),
        ("Sun, 01 Feb 2026 00:03:00 GMT " + "x" * 5000, None),
        ("00000000001", 1),
        ("0" * 5000 + "1", 1),
        ("0" * 5000, 0),
        ("9" * 5000, 86400),
    ],
)
def test_retry_after(value, delay):
    assert classify_response(503, value, NOW) == SendResult("transient", 503, delay)


@pytest.mark.parametrize(
    "now,imf_date,obsolete_date,delay",
    [
        (
            datetime(2070, 12, 27, tzinfo=UTC),
            "Sat, 27 Dec 2070 00:01:00 GMT",
            "Saturday, 27-Dec-70 00:01:00 GMT",
            60,
        ),
        (
            datetime(2099, 12, 31, 23, 59, tzinfo=UTC),
            "Fri, 01 Jan 2100 00:00:00 GMT",
            "Friday, 01-Jan-00 00:00:00 GMT",
            60,
        ),
        (
            NOW,
            "Sat, 01 Feb 2076 00:00:00 GMT",
            "Saturday, 01-Feb-76 00:00:00 GMT",
            86400,
        ),
        (
            NOW,
            "Sun, 01 Feb 1976 00:00:01 GMT",
            "Sunday, 01-Feb-76 00:00:01 GMT",
            0,
        ),
        (
            datetime(2100, 2, 28, tzinfo=UTC),
            "Mon, 29 Feb 2100 00:00:00 GMT",
            "Monday, 29-Feb-00 00:00:00 GMT",
            None,
        ),
    ],
)
def test_retry_after_rfc850_resolves_year_against_clock(
    now, imf_date, obsolete_date, delay
):
    expected = SendResult("transient", 503, delay)
    assert classify_response(503, imf_date, now) == expected
    assert classify_response(503, obsolete_date, now) == expected


def test_fake_records_scripted_results_without_network(subscription, wire):
    results = [
        SendResult(x)
        for x in ("accepted", "expired", "permanent", "transient", "unknown")
    ]
    fake = RecordingTransport(results)
    assert fake.simulated
    assert [fake.send(subscription, TEST, 300) for _ in results] == results
    assert fake.calls == [(subscription, TEST, 300)] * len(results)
    assert ENDPOINT not in repr(fake.calls)
    wire[0].assert_not_called()


def test_tls_key_logging_cannot_be_enabled_by_environment(
    sender, subscription, monkeypatch, tmp_path
):
    leak = tmp_path / "unexpected-session-log"
    monkeypatch.setenv("SSLKEYLOGFILE", str(leak))
    assert sender.send(subscription, TEST, 60) == SendResult("accepted", 201)
    assert not leak.exists()


def test_spent_timeout_budget_prevents_a_late_send(
    sender, subscription, wire, monkeypatch
):
    # Model a slow system resolver without sleeping.
    clock = Mock(side_effect=[0, 16])
    monkeypatch.setattr("app.push.transport.monotonic", clock)
    assert sender.send(subscription, TEST, 60) == SendResult("transient")
    wire[1].connect.assert_not_called()
