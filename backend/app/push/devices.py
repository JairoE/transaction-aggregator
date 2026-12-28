"""Owner-scoped Web Push registration. Services flush, callers commit or roll back.

Construct Registration off the event loop *before* opening the write transaction:
validation includes DNS. Only project safe summary fields into API responses.
"""

from __future__ import annotations

import hmac
import json
from base64 import urlsafe_b64decode
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import new_id
from app.push.identity import load_identity
from app.push.models import Device
from app.push.outbox import lock_writes, suppress_pending
from app.push.transport import Subscription, validate_subscription
from app.services.crypto import EncryptedSecret, TokenCipher


class DeviceNotFound(Exception):
    """Missing and foreign devices are indistinguishable."""


class DeviceConflict(Exception):
    """Stale version, unavailable endpoint or explicit replacement required."""


class CredentialsUnavailable(Exception):
    """Fail closed on key drift or an unauthenticated credential bundle."""


@dataclass(frozen=True, repr=False)
class Registration:
    subscription: Subscription
    label: str
    vapid_version: int
    opt_in: bool

    def __post_init__(self) -> None:
        if self.opt_in is not True:
            raise ValueError("Explicit consent required")
        validate_subscription(self.subscription)
        sub = self.subscription
        if (
            not self.label.strip()
            or len(self.label) > 80
            or not self.label.isprintable()
            or any(
                secret in self.label for secret in (sub.endpoint, sub.auth, sub.p256dh)
            )
        ):
            raise ValueError("Invalid device label")


class DeviceKeys:
    """Independent AES and endpoint HMAC keys derived from the push secret."""

    def __init__(self, secret: bytes, version: int, vapid_version: int):
        if len(secret) != 32:
            raise CredentialsUnavailable
        self._cipher = TokenCipher(hmac.digest(secret, b"push/aes", "sha256"), version)
        self._mac = hmac.digest(secret, b"push/endpoint", "sha256")
        self.key_id = hmac.digest(secret, b"push/key-id", "sha256")
        self.version = version
        self.vapid_version = vapid_version

    @classmethod
    def from_settings(cls, settings: Settings) -> DeviceKeys | None:
        """Load before DB work. Reuse SI-01C's configuration and key isolation checks."""
        identity = load_identity(settings)
        if identity is None or settings.push_encryption_key is None:
            return None
        key = settings.push_encryption_key.get_secret_value()
        return cls(
            urlsafe_b64decode(key + "=" * (-len(key) % 4)),
            settings.push_encryption_key_version,
            identity.version,
        )

    def fingerprint(self, endpoint: str) -> bytes:
        return hmac.digest(self._mac, endpoint.encode(), "sha256")

    @staticmethod
    def _context(device: Device) -> str:
        # TokenCipher additionally authenticates the encryption key version.
        return json.dumps(
            [
                "push",
                device.owner_id,
                device.id,
                device.registration_version,
                device.vapid_version,
            ]
        )

    def seal(self, device: Device, sub: Subscription) -> None:
        data = json.dumps([sub.endpoint, sub.p256dh, sub.auth])
        secret = self._cipher.encrypt(data, context=self._context(device))
        device.ciphertext, device.nonce = secret.ciphertext, secret.nonce
        device.fingerprint = self.fingerprint(sub.endpoint)
        device.key_version, device.key_id = self.version, self.key_id

    def _open(self, device: Device) -> Subscription:
        if (
            not device.ciphertext
            or not device.nonce
            or not device.fingerprint
            or device.key_version != self.version
            or device.key_id != self.key_id
        ):
            raise CredentialsUnavailable
        secret = EncryptedSecret(device.ciphertext, device.nonce, device.key_version)
        try:
            data = self._cipher.decrypt(secret, context=self._context(device))
            sub = Subscription(*json.loads(data))
        except (ValueError, TypeError):
            raise CredentialsUnavailable from None
        if not hmac.compare_digest(device.fingerprint, self.fingerprint(sub.endpoint)):
            raise CredentialsUnavailable
        return sub

    def for_delivery(self, device: Device, expected_version: int) -> Subscription:
        """Call on the freshly fenced device. The transport validates again at send."""
        if (
            not device.enabled
            or device.registration_version != expected_version
            or device.vapid_version != self.vapid_version
        ):
            raise DeviceConflict
        return self._open(device)


async def _check_key(session: AsyncSession, keys: DeviceKeys) -> None:
    # A global endpoint index is meaningful only under a single fingerprint key.
    # A misconfigured process must not insert another owner's endpoint under a
    # new fingerprint, even if the operator accidentally reused a version number.
    mismatch = await session.scalar(
        select(Device.key_version)
        .where((Device.key_id != keys.key_id) | (Device.key_version != keys.version))
        .limit(1)
    )
    if mismatch is not None:
        raise CredentialsUnavailable


async def lookup(
    session: AsyncSession, owner_id: str, endpoint: str, keys: DeviceKeys
) -> Device | None:
    await _check_key(session, keys)
    return await session.scalar(
        select(Device)
        .where(
            Device.owner_id == owner_id,
            Device.fingerprint == keys.fingerprint(endpoint),
        )
        .execution_options(populate_existing=True)
    )


async def _current(
    session: AsyncSession, owner_id: str, device_id: str, version: int
) -> Device:
    await lock_writes(session)
    device = await session.get(Device, (owner_id, device_id), populate_existing=True)
    if device is None:
        raise DeviceNotFound
    if device.registration_version != version or device.status == "revoked":
        raise DeviceConflict
    return device


async def _matching(
    session: AsyncSession, owner_id: str, registration: Registration, keys: DeviceKeys
) -> Device | None:
    if registration.vapid_version != keys.vapid_version:
        raise DeviceConflict
    await _check_key(session, keys)
    # Check global availability without loading another owner's credential bundle.
    fingerprint = keys.fingerprint(registration.subscription.endpoint)
    if (
        await session.scalar(
            select(Device.id).where(
                Device.fingerprint == fingerprint, Device.owner_id != owner_id
            )
        )
        is not None
    ):
        raise DeviceConflict
    return await session.scalar(
        select(Device)
        .where(Device.owner_id == owner_id, Device.fingerprint == fingerprint)
        .execution_options(populate_existing=True)
    )


def _activate(
    device: Device, registration: Registration, keys: DeviceKeys, now: datetime
) -> None:
    device.label = registration.label
    device.enabled, device.status = True, "active"
    device.registered_at = device.consent_since = now
    device.vapid_version = keys.vapid_version
    device.last_failed_at = device.last_accepted_at = None
    keys.seal(device, registration.subscription)


async def register(
    session: AsyncSession,
    owner_id: str,
    registration: Registration,
    keys: DeviceKeys,
    now: datetime,
) -> Device:
    await lock_writes(session)
    existing = await _matching(session, owner_id, registration, keys)
    if existing is not None:
        if (
            existing.enabled
            and existing.vapid_version == keys.vapid_version
            and keys._open(existing) == registration.subscription
        ):
            return existing
        raise DeviceConflict
    device = Device(owner_id=owner_id, id=new_id(), registration_version=1)
    _activate(device, registration, keys, now)
    session.add(device)
    await session.flush()
    return device


async def _advance(session: AsyncSession, device: Device, now: datetime) -> None:
    await suppress_pending(session, device, now)
    device.registration_version += 1
    device.enabled, device.consent_since = False, None


async def replace(
    session: AsyncSession,
    owner_id: str,
    device_id: str,
    version: int,
    registration: Registration,
    keys: DeviceKeys,
    now: datetime,
) -> Device:
    device = await _current(session, owner_id, device_id, version)
    existing = await _matching(session, owner_id, registration, keys)
    if existing is not None and existing is not device:
        raise DeviceConflict
    await _advance(session, device, now)
    _activate(device, registration, keys, now)
    await session.flush()
    return device


async def set_enabled(
    session: AsyncSession,
    owner_id: str,
    device_id: str,
    version: int,
    enabled: bool,
    keys: DeviceKeys,
    now: datetime,
) -> Device:
    device = await _current(session, owner_id, device_id, version)
    if (
        device.status not in ("active", "disabled")
        or device.vapid_version != keys.vapid_version
    ):
        raise DeviceConflict
    sub = keys._open(device)
    if device.enabled != enabled:
        await _advance(session, device, now)
        device.status = "active" if enabled else "disabled"
        device.enabled, device.consent_since = enabled, now if enabled else None
        keys.seal(device, sub)
        await session.flush()
    return device


async def revoke(
    session: AsyncSession, owner_id: str, device_id: str, version: int, now: datetime
) -> Device:
    """Erasure does not depend on key availability. A fresh opt-in gets a new ID."""
    device = await _current(session, owner_id, device_id, version)
    await _advance(session, device, now)
    device.status = "revoked"
    device.key_id = device.key_version = device.fingerprint = None
    device.ciphertext = device.nonce = None
    await session.flush()
    return device


async def _retire(
    session: AsyncSession, device: Device, status: str, keys: DeviceKeys, now: datetime
) -> None:
    # Erase the provider keys. Keep only the encrypted endpoint for explicit
    # recovery, collision checks and recomputing the index at key rotation.
    endpoint = keys._open(device).endpoint
    await _advance(session, device, now)
    device.status = status
    keys.seal(device, Subscription(endpoint, "", ""))
    await session.flush()


async def expire(
    session: AsyncSession,
    owner_id: str,
    device_id: str,
    version: int,
    keys: DeviceKeys,
    now: datetime,
) -> bool:
    """Only after a fenced 404/410 acknowledgement. Ignore superseded sends."""
    try:
        device = await _current(session, owner_id, device_id, version)
    except (DeviceNotFound, DeviceConflict):
        return False
    if not device.enabled or device.vapid_version != keys.vapid_version:
        return False
    await _retire(session, device, "expired", keys, now)
    device.last_failed_at = now
    await session.flush()
    return True


async def invalidate_vapid(
    session: AsyncSession, keys: DeviceKeys, now: datetime
) -> int:
    """Run during VAPID rotation before resuming writers."""
    await lock_writes(session)
    devices = (
        await session.scalars(
            select(Device)
            .where(
                Device.status.in_(("active", "disabled")),
                Device.vapid_version != keys.vapid_version,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    for device in devices:
        await _retire(session, device, "reregister", keys, now)
    return len(devices)


async def rotate_encryption(
    session: AsyncSession, old: DeviceKeys, new: DeviceKeys
) -> int:
    """Offline maintenance. Keep both keys until the caller commits successfully."""
    if new.version <= old.version or old.key_id == new.key_id:
        raise CredentialsUnavailable
    await lock_writes(session)
    await _check_key(session, old)
    async with session.begin_nested():
        rows = (
            await session.scalars(
                select(Device)
                .where(Device.status != "revoked")
                .execution_options(populate_existing=True)
            )
        ).all()
        for device in rows:
            sub = old._open(device)
            new.seal(device, sub)
            await session.flush()
            await session.refresh(device)
            if new._open(device) != sub:
                raise CredentialsUnavailable
    return len(rows)
