from __future__ import annotations

import os
from base64 import urlsafe_b64encode
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.main import create_app
from app.push.identity import load_identity
from app.push.transport import RecordingTransport, WebPushTransport, build_transport


def write_key(path: Path, curve: ec.EllipticCurve) -> ec.EllipticCurvePrivateKey:
    key = ec.generate_private_key(curve)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    return key


@pytest.fixture
def configured(tmp_path: Path, settings_env) -> dict:
    path = tmp_path / "private.pem"
    write_key(path, ec.SECP256R1())
    return dict(
        _env_file=None,
        environment="sandbox",
        public_base_url="https://app.example.com",
        push_enabled=True,
        push_vapid_private_key_file=path,
        push_vapid_subject="mailto:notify@example.com",
        push_vapid_version=7,
        push_encryption_key=urlsafe_b64encode(os.urandom(32)).decode(),
        push_encryption_key_version=3,
    )


def test_default_is_disabled_even_with_credentials(configured, monkeypatch) -> None:
    monkeypatch.delenv("PUSH_ENABLED", raising=False)
    del configured["push_enabled"]
    settings = Settings(**configured)
    assert not settings.push_enabled
    assert build_transport(settings) is None


def test_identity_survives_restart_and_derives_the_correct_public_key(
    configured, caplog
):
    path = configured["push_vapid_private_key_file"]
    key = write_key(path, ec.SECP256R1())
    original = path.read_bytes()
    settings = Settings(**configured)
    identity = load_identity(settings)
    assert identity is not None and identity.version == 7
    expected = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    assert identity.public_key == urlsafe_b64encode(expected).decode().rstrip("=")
    assert load_identity(Settings(**configured)).public_key == identity.public_key
    assert isinstance(build_transport(settings), WebPushTransport)
    assert path.read_bytes() == original
    rendered = repr(settings) + repr(identity) + caplog.text
    for secret in (
        str(path),
        configured["push_encryption_key"],
        identity.subject,
        original.decode(),
    ):
        assert secret not in rendered


@pytest.mark.parametrize("mode", ["demo", "test"])
def test_simulation_never_selects_provider(mode, configured):
    configured.update(environment=mode, public_base_url="http://localhost:8000")
    assert isinstance(build_transport(Settings(**configured)), RecordingTransport)


@pytest.mark.parametrize(
    "key,value",
    [
        ("push_vapid_subject", None),
        ("push_vapid_subject", "http://example.com"),
        ("push_vapid_subject", "mailto:not-an-address"),
        ("push_vapid_subject", "mailto:owner@example.com\nInjected: x"),
        ("push_vapid_subject", "https://user:password@example.com"),
        ("push_vapid_subject", "https://@example.com"),
        ("push_vapid_subject", "https:////example.com"),
        ("push_vapid_subject", "https://.."),
        ("push_vapid_subject", "https://support..example.com"),
        ("push_vapid_subject", "https://%65xample.com"),
        ("push_vapid_subject", "https://example.com:"),
        ("push_vapid_subject", "https://example.com/contact%GG"),
        ("push_vapid_subject", "HTTPS://EXAMPLE.COM/contact%GG"),
        ("push_vapid_subject", "https://example.com/contact%"),
        ("push_vapid_subject", "https://example.com/contact%2"),
        ("push_vapid_subject", "https://example.com/contact{us}"),
        ("push_vapid_subject", "https://example.com/contact[us]"),
        ("push_vapid_subject", "https://example.com/contact?"),
        ("push_vapid_subject", "https://example.com/contact#"),
        ("push_vapid_subject", "mailto:owner%GG@example.com"),
        ("push_vapid_subject", "mailto:owner{tag}@example.com"),
        ("push_vapid_subject", "MAILTO:A%CC%81@EXAMPLE.COM"),
        ("public_base_url", "http://app.example.com"),
        ("public_base_url", "https://localhost"),
        ("public_base_url", "https://app.example.com/subdir"),
        ("push_encryption_key", None),
        ("push_encryption_key", "short"),
        ("push_vapid_private_key_file", None),
    ],
)
def test_unavailable_push_does_not_disable_banking(configured, key, value):
    configured[key] = value
    settings = Settings(**configured)
    assert settings.plaid_host_environment == "sandbox"
    assert build_transport(settings) is None


@pytest.mark.parametrize(
    "subject",
    [
        "https://Support.Example.com:8443/contact%20us/a:b@c;d",
        "HTTPS://example.com/contact",
        "https://support.example.com",
        "https://[2001:db8::1]:8443/contact",
        "mailto:owner+alerts@example.com",
        "mailto:owner%25tag@example.com",
        "MAILTO:owner@example.com",
        "mailto:owner@EXAMPLE.COM",
        "MailTo:Owner+Alerts@Example.COM",
    ],
)
def test_valid_contact_preserves_the_configured_subject(configured, subject):
    configured["push_vapid_subject"] = subject
    identity = load_identity(Settings(**configured))
    assert identity is not None
    assert identity.subject == subject


@pytest.mark.parametrize("blank", ["", " \t"])
async def test_blank_push_settings_allow_app_startup(
    settings_env, migrated_sqlite_path, monkeypatch, blank
):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{migrated_sqlite_path}")
    for name in (
        "PUSH_ENABLED",
        "PUSH_VAPID_PRIVATE_KEY_FILE",
        "PUSH_VAPID_SUBJECT",
        "PUSH_VAPID_VERSION",
        "PUSH_ENCRYPTION_KEY",
        "PUSH_ENCRYPTION_KEY_VERSION",
    ):
        monkeypatch.setenv(name, blank)

    get_settings.cache_clear()
    try:
        app = create_app()
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000"
            ) as client,
        ):
            assert (await client.get("/api/health")).status_code == 200
        settings = app.state.settings
        assert settings.push_enabled is False
        assert settings.push_vapid_private_key_file is None
        assert settings.push_vapid_subject is None
        assert settings.push_vapid_version == 1
        assert settings.push_encryption_key is None
        assert settings.push_encryption_key_version == 1
        assert build_transport(settings) is None
    finally:
        get_settings.cache_clear()


def test_blank_non_push_setting_still_fails_validation(configured, monkeypatch):
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY_VERSION", "")
    with pytest.raises(ValidationError, match="token_encryption_key_version"):
        Settings(**configured)


@pytest.mark.parametrize(
    "version", ["push_vapid_version", "push_encryption_key_version"]
)
def test_bad_version_does_not_disclose_settings(configured, version):
    configured[version] = 0
    with pytest.raises(ValidationError) as caught:
        Settings(**configured)
    assert configured["push_encryption_key"] not in str(caught.value)


def test_plaid_key_cannot_be_reused_even_without_padding(
    configured, token_encryption_key
):
    configured["push_encryption_key"] = token_encryption_key.rstrip("=")
    assert load_identity(Settings(**configured)) is None


@pytest.mark.parametrize("setting", ["push_encryption_key", "token_encryption_key"])
def test_vapid_key_cannot_be_used_for_encryption(configured, setting):
    key = write_key(configured["push_vapid_private_key_file"], ec.SECP256R1())
    raw = key.private_numbers().private_value.to_bytes(32, "big")
    configured[setting] = urlsafe_b64encode(raw).decode().rstrip("=")
    assert load_identity(Settings(**configured)) is None


def test_missing_or_insecure_key_never_regenerated(configured, monkeypatch, caplog):
    path = configured["push_vapid_private_key_file"]
    settings = Settings(**configured)
    path.chmod(0o640)
    assert load_identity(settings) is None
    path.chmod(0o600)
    with monkeypatch.context() as patch:
        patch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1)
        assert load_identity(settings) is None
    write_key(path, ec.SECP384R1())
    assert load_identity(settings) is None
    path.write_bytes(b"private-key-marker")
    assert load_identity(settings) is None
    path.unlink()
    assert load_identity(settings) is None
    assert not path.exists()
    other = path.with_suffix(".other")
    write_key(other, ec.SECP256R1())
    path.symlink_to(other)
    assert load_identity(settings) is None
    assert str(path) not in caplog.text and "private-key-marker" not in caplog.text


def test_application_secret_cannot_be_reused(configured):
    configured["application_secret"] = configured["push_encryption_key"]
    assert load_identity(Settings(**configured)) is None
