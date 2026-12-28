"""Regressions for the cryptography upgrade required by Web Push."""

import hashlib
import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from plaid.model.jwk_public_key import JWKPublicKey

from app.services.crypto import EncryptedSecret, TokenCipher
from app.services.plaid_client import PlaidPythonGateway


def test_pre_upgrade_token_is_readable_and_bound_to_its_connection() -> None:
    # Synthetic TokenCipher envelope created on the prior lock (cryptography 45.0.7).
    cipher = TokenCipher(bytes(range(32)), key_version=3)
    envelope = EncryptedSecret(
        ciphertext="uSet2QIe6FfGlcuVJk5JFUXvIVEez0zi9ZuC5cx9EQ==",
        nonce="VqeLs9xpl7bV9W48",
        key_version=3,
    )
    assert cipher.decrypt(envelope, context="test-connection") == "synthetic token"
    with pytest.raises(ValueError):
        cipher.decrypt(envelope, context="different-connection")


def test_plaid_sdk_key_still_verifies_es256_webhook() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    public = JWKPublicKey(
        **jwk,
        alg="ES256",
        kid="synthetic",
        use="sig",
        created_at=int(time.time()),
        expired_at=None,
    )
    gateway = PlaidPythonGateway.__new__(PlaidPythonGateway)
    gateway._client = SimpleNamespace(
        webhook_verification_key_get=lambda request: {"key": public},
    )
    body = b"synthetic webhook"
    token = jwt.encode(
        {
            "iat": int(time.time()),
            "request_body_sha256": hashlib.sha256(body).hexdigest(),
        },
        key,
        algorithm="ES256",
        headers={"kid": public.kid},
    )
    assert gateway.verify_webhook(body, token)
    assert not gateway.verify_webhook(b"different body", token)
