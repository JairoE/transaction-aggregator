"""Read a persistent, owner-only VAPID identity. Never generate one implicitly."""

from __future__ import annotations

import os
import re
import stat
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from email_validator import validate_email
from pydantic import AnyHttpUrl

from app.config import Settings

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HTTPS_AUTHORITY = re.compile(r"(?:[A-Za-z0-9.-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]+)?")
_HTTPS_PATH = re.compile(r"(?:[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[0-9A-Fa-f]{2})*")
_MAILTO_ADDRESS = re.compile(r"(?:[A-Za-z0-9._~!$'()*+,;:@-]|%[0-9A-Fa-f]{2})+")


@dataclass(frozen=True)
class VapidIdentity:
    private_key: ec.EllipticCurvePrivateKey = field(repr=False)
    subject: str = field(repr=False)
    version: int

    @property
    def public_key(self) -> str:
        point = self.private_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return urlsafe_b64encode(point).decode("ascii").rstrip("=")


def _read_key(path: Path) -> ec.EllipticCurvePrivateKey:
    # Check the opened descriptor, not a path that could change before reading.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 4096
        ):
            raise ValueError("Invalid push key file")
        key = serialization.load_pem_private_key(os.read(fd, 4096), password=None)
    finally:
        os.close(fd)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
        key.curve, ec.SECP256R1
    ):
        raise ValueError("Expected a P-256 signing key")
    return key


def _https_url(url: AnyHttpUrl) -> bool:
    return (
        url.scheme == "https"
        and url.host not in (None, "localhost", "127.0.0.1", "[::1]")
        and url.username is None
        and url.password is None
        and url.query is None
        and url.fragment is None
    )


def _valid_subject(value: str) -> bool:
    if not value.isascii() or not value.isprintable() or " " in value:
        return False
    scheme, _, address = value.partition(":")
    scheme = scheme.lower()
    if scheme == "mailto":
        if address.count("@") != 1 or not _MAILTO_ADDRESS.fullmatch(address):
            return False
        decoded = unquote(address, errors="strict")
        local, _, domain = decoded.rpartition("@")
        normalized = validate_email(decoded, check_deliverability=False).normalized
        return normalized == f"{local}@{domain.lower()}"
    if scheme != "https" or not address.startswith("//") or "\\" in value:
        return False

    # Validate the authority and escaped path as written before URL normalization.
    parts = urlsplit(value)
    host = parts.hostname
    if (
        not host
        or not _HTTPS_AUTHORITY.fullmatch(parts.netloc)
        or not _HTTPS_PATH.fullmatch(parts.path)
    ):
        return False
    if not parts.netloc.startswith("["):
        name = host.removesuffix(".")
        if len(name) > 253 or not all(
            _DNS_LABEL.fullmatch(label) for label in name.split(".")
        ):
            return False
    return _https_url(AnyHttpUrl(value))


def load_identity(settings: Settings) -> VapidIdentity | None:
    """Unavailable push must leave banking usable. Never log invalid inputs."""

    path = settings.push_vapid_private_key_file
    subject = settings.push_vapid_subject
    secret = settings.push_encryption_key
    if not settings.push_enabled or not path or not subject or not secret:
        return None
    if settings.environment not in {"test", "demo"} and (
        not _https_url(settings.public_base_url) or settings.public_base_url.path != "/"
    ):
        return None
    try:
        if not _valid_subject(subject):
            return None
        encoded = secret.get_secret_value()
        raw = urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        if len(raw) != 32 or encoded not in {
            urlsafe_b64encode(raw).decode("ascii"),
            urlsafe_b64encode(raw).decode("ascii").rstrip("="),
        }:
            return None
        token_key = settings.token_encryption_key.get_secret_value()
        token_key_bytes = urlsafe_b64decode(token_key + "=" * (-len(token_key) % 4))
        app_secret = settings.application_secret.get_secret_value()
        if (
            raw == token_key_bytes
            or raw == app_secret.encode()
            or encoded.rstrip("=") == app_secret.rstrip("=")
        ):
            return None
        private_key = _read_key(path)
        scalar = private_key.private_numbers().private_value.to_bytes(32, "big")
        if scalar in (raw, token_key_bytes):
            return None
        return VapidIdentity(private_key, subject, settings.push_vapid_version)
    except (ValueError, OSError, TypeError, UnsupportedAlgorithm):
        return None
