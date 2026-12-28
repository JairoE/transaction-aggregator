from __future__ import annotations

import asyncio
import os
import socket
from base64 import urlsafe_b64encode
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, text

from app.config import Settings
from app.models import Owner, new_id
from app.push import devices
from app.push.devices import (
    CredentialsUnavailable,
    DeviceConflict,
    DeviceKeys,
    DeviceNotFound,
    Registration,
    expire,
    invalidate_vapid,
    lookup,
    register,
    revoke,
    rotate_encryption,
    set_enabled,
)
from app.push.models import Device, Outbox
from app.push.outbox import TEST_TTL, eligible_devices, enqueue
from app.push.transport import Subscription
from tests.services.test_push_identity import write_key

NOW = datetime(2026, 9, 1, tzinfo=UTC)
LATER = NOW + timedelta(minutes=15)


def encoded(data: bytes) -> str:
    return urlsafe_b64encode(data).decode().rstrip("=")


def registration(monkeypatch, name="synthetic", version=1):
    # Run real registration validation without any provider DNS.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        Mock(
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
        ),
    )
    point = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )
    sub = Subscription(
        f"https://web.push.apple.com/{name}", encoded(point), encoded(os.urandom(16))
    )
    return Registration(sub, "Phone", version, True)


async def setup_owners(database):
    async with database.session_factory.begin() as session:
        session.add_all(
            Owner(id=key, email=f"{key}@example.org", password_hash="fake")
            for key in ("a", "b")
        )


@pytest.fixture
def keys():
    return DeviceKeys(os.urandom(32), 1, 1)


def test_config_and_registration_boundary(settings_env, tmp_path, monkeypatch):
    assert (
        DeviceKeys.from_settings(Settings(_env_file=None, push_enabled=False)) is None
    )
    path = tmp_path / "vapid.pem"
    write_key(path, ec.SECP256R1())
    settings = Settings(
        _env_file=None,
        push_enabled=True,
        push_vapid_private_key_file=path,
        push_vapid_subject="mailto:notify@example.org",
        push_encryption_key=encoded(os.urandom(32)),
        push_encryption_key_version=4,
    )
    assert DeviceKeys.from_settings(settings).version == 4
    settings.push_encryption_key = settings.token_encryption_key
    assert DeviceKeys.from_settings(settings) is None
    reg = registration(monkeypatch)
    with pytest.raises(ValueError):
        replace(reg, opt_in=False)
    with pytest.raises(ValueError):
        replace(reg, label=reg.subscription.auth)
    with pytest.raises(ValueError):
        replace(
            reg,
            subscription=replace(reg.subscription, endpoint="https://example.org/a"),
        )


async def test_encrypted_restart_binding_and_idempotency(
    database, monkeypatch, keys, caplog
):
    await setup_owners(database)
    reg = registration(monkeypatch)
    async with database.session_factory.begin() as session:
        first = await register(session, "a", reg, keys, NOW)
    async with database.session_factory.begin() as session:
        device = await register(session, "a", reg, keys, LATER)
        assert (device.id, device.registration_version, device.consent_since) == (
            first.id,
            1,
            NOW,
        )
        assert keys.for_delivery(device, 1) == reg.subscription
        row = (await session.execute(text("SELECT * FROM si_devices"))).one()
        for value in (
            reg.subscription.endpoint,
            reg.subscription.auth,
            reg.subscription.p256dh,
        ):
            assert value not in str(row) + repr(reg) + repr(device) + caplog.text
        for field, value in (
            ("id", "other"),
            ("owner_id", "b"),
            ("registration_version", 2),
            ("vapid_version", 2),
            ("key_version", 2),
            ("fingerprint", os.urandom(32)),
        ):
            original = getattr(device, field)
            setattr(device, field, value)
            with pytest.raises(CredentialsUnavailable):
                keys._open(device)
            setattr(device, field, original)
        with pytest.raises(DeviceConflict):
            await register(session, "a", registration(monkeypatch), keys, LATER)


@pytest.mark.parametrize("other", ["a", "b"])
async def test_concurrent_registration(database, monkeypatch, keys, other):
    await setup_owners(database)
    reg = registration(monkeypatch)

    async def attempt(owner):
        try:
            async with database.session_factory.begin() as session:
                return (await register(session, owner, reg, keys, NOW)).id
        except DeviceConflict:
            return None

    results = await asyncio.gather(attempt("a"), attempt(other))
    async with database.session() as session:
        device = (await session.scalars(select(Device))).one()
        if other == "a":
            assert results == [device.id, device.id]
        else:
            assert set(results) == {device.id, None}
            foreign = "a" if device.owner_id == "b" else "b"
            assert (
                await lookup(session, foreign, reg.subscription.endpoint, keys) is None
            )
            with pytest.raises(DeviceNotFound):
                await revoke(session, foreign, device.id, 1, NOW)


async def test_consent_interval_and_revocation(database, monkeypatch, keys):
    await setup_owners(database)
    reg = registration(monkeypatch)
    async with database.session_factory.begin() as session:
        d = await register(session, "a", reg, keys, NOW)
        first_nonce = d.nonce
        event = await enqueue(
            session, "a", "test/" + new_id(), d.id, 1, NOW, NOW + TEST_TTL
        )
        await set_enabled(session, "a", d.id, 1, False, keys, NOW)
        assert d.consent_since is None and d.registration_version == 2
        assert keys._open(d) == reg.subscription and d.nonce != first_nonce
        second_nonce = d.nonce
        with pytest.raises(DeviceConflict):
            await register(session, "a", reg, keys, NOW)
        await set_enabled(session, "a", d.id, 2, True, keys, LATER)
        assert d.nonce != second_nonce and keys.for_delivery(d, 3) == reg.subscription
        assert (await session.get(Outbox, ("a", event))).state == "suppressed"
    async with database.session_factory.begin() as session:
        assert await eligible_devices(session, "a", NOW) == []
        assert await eligible_devices(session, "a", LATER) == [(d.id, 3)]
        with pytest.raises(DeviceConflict):
            await revoke(session, "a", d.id, 2, LATER)
        dead = await revoke(session, "a", d.id, 3, LATER)
        assert dead.status == "revoked" and dead.registration_version == 4
        assert (
            dead.ciphertext
            is dead.fingerprint
            is dead.nonce
            is dead.consent_since
            is None
        )
        with pytest.raises(DeviceConflict):
            await devices.replace(session, "a", d.id, 4, reg, keys, LATER)
        renewed = await register(session, "a", reg, keys, LATER)
        assert renewed.id != d.id and renewed.consent_since == LATER
        assert await eligible_devices(session, "a", NOW) == []


async def test_expiry_vapid_and_recovery(database, monkeypatch):
    await setup_owners(database)
    secret = os.urandom(32)
    keys, next_keys = DeviceKeys(secret, 1, 1), DeviceKeys(secret, 1, 2)
    reg, other = registration(monkeypatch), registration(monkeypatch, "other")
    async with database.session_factory.begin() as session:
        d = await register(session, "a", reg, keys, NOW)
        await register(session, "b", other, keys, NOW)
        assert await expire(session, "a", d.id, 1, keys, NOW)
        assert d.status == "expired" and not keys._open(d).auth
        with pytest.raises(DeviceConflict):
            await set_enabled(session, "a", d.id, 2, True, keys, NOW)
        with pytest.raises(DeviceConflict):
            await devices.replace(session, "a", d.id, 2, other, keys, NOW)
        await devices.replace(session, "a", d.id, 2, reg, keys, NOW)
        assert not await expire(session, "a", d.id, 1, keys, NOW)
        event = await enqueue(
            session, "a", "test/" + new_id(), d.id, 3, NOW, NOW + TEST_TTL
        )
        assert await invalidate_vapid(session, next_keys, LATER) == 2
        assert d.status == "reregister" and d.registration_version == 4
        assert (await session.get(Outbox, ("a", event))).state == "suppressed"
        with pytest.raises(DeviceConflict):
            await devices.replace(session, "a", d.id, 4, reg, next_keys, LATER)
        current = replace(reg, vapid_version=2)
        await devices.replace(session, "a", d.id, 4, current, next_keys, LATER)
        assert keys._open(d) == reg.subscription and d.consent_since == LATER
        with pytest.raises(DeviceConflict):
            keys.for_delivery(d, 5)


async def test_rotation_global_index_and_rollback(database, monkeypatch, keys):
    await setup_owners(database)
    reg = registration(monkeypatch)
    new = DeviceKeys(os.urandom(32), 2, 1)
    async with database.session_factory.begin() as session:
        d = await register(session, "a", reg, keys, NOW)
        other = await register(
            session, "b", registration(monkeypatch, "other"), keys, NOW
        )
        await set_enabled(session, "b", other.id, 1, False, keys, NOW)
        old_fingerprint = d.fingerprint
        for wrong in (new, DeviceKeys(os.urandom(32), 1, 1)):
            with pytest.raises(CredentialsUnavailable):
                await register(session, "b", reg, wrong, NOW)
            with pytest.raises(CredentialsUnavailable):
                await devices.replace(session, "b", other.id, 2, reg, wrong, NOW)
    async with database.session() as session:
        assert await rotate_encryption(session, keys, new) == 2
        await session.rollback()
    async with database.session_factory.begin() as session:
        assert (
            await lookup(session, "a", reg.subscription.endpoint, keys)
        ).fingerprint == old_fingerprint
        assert await rotate_encryption(session, keys, new) == 2
    async with database.session_factory.begin() as session:
        row = await lookup(session, "a", reg.subscription.endpoint, new)
        assert row.fingerprint != old_fingerprint
        assert new.for_delivery(row, 1) == reg.subscription
        with pytest.raises(CredentialsUnavailable):
            await lookup(session, "a", reg.subscription.endpoint, keys)
        with pytest.raises(DeviceConflict):
            await register(session, "b", reg, new, LATER)
        await set_enabled(session, "b", other.id, 2, True, new, LATER)


async def test_version_fences_racing_replacements(database, monkeypatch, keys):
    await setup_owners(database)
    original = registration(monkeypatch)
    competitors = [registration(monkeypatch, suffix) for suffix in ("first", "second")]
    async with database.session_factory.begin() as session:
        d = await register(session, "a", original, keys, NOW)

    async def update(reg):
        try:
            async with database.session_factory.begin() as session:
                await devices.replace(session, "a", d.id, 1, reg, keys, LATER)
            return reg.subscription
        except DeviceConflict:
            return None

    winners = await asyncio.gather(*(update(reg) for reg in competitors))
    assert winners.count(None) == 1
    async with database.session() as session:
        row = await session.get(Device, ("a", d.id))
        assert row.consent_since == LATER
        assert keys.for_delivery(row, 2) in winners
        assert await lookup(session, "a", original.subscription.endpoint, keys) is None


async def test_failed_rotation_verification_restores_previous_bundle(
    database, monkeypatch, keys
):
    await setup_owners(database)
    reg = registration(monkeypatch)
    new = DeviceKeys(os.urandom(32), 2, 1)
    async with database.session_factory.begin() as session:
        await register(session, "a", reg, keys, NOW)
        monkeypatch.setattr(new, "_open", Mock(side_effect=CredentialsUnavailable))
        with pytest.raises(CredentialsUnavailable):
            await rotate_encryption(session, keys, new)
    async with database.session() as session:
        row = await lookup(session, "a", reg.subscription.endpoint, keys)
        assert row and keys.for_delivery(row, 1) == reg.subscription
