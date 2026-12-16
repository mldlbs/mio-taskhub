# -*- coding: utf-8 -*-
"""Update manifest signature verification (Ed25519)."""
from __future__ import annotations

import base64
import os
from typing import Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PublicKey,
)

# Public key for latest.json signatures. Private key lives outside the repo
# (default: ~/.mio_taskhub/update-signing.key).
DEFAULT_PUBLIC_KEY_B64 = "aL5OBOrCIpOR7PzsLyzznHe0EbGZxserI5l0pfJOVCA="


class SignatureError(ValueError):
    """Manifest or manifest signature cannot be verified."""


def configured_public_key() -> str:
    value = os.environ.get("MIO_UPDATE_PUBLIC_KEY")
    if value is not None:
        return value.strip()
    return DEFAULT_PUBLIC_KEY_B64


def verify_bytes(raw: bytes, signature_b64: str,
                 public_key_b64: Optional[str] = None) -> None:
    key_b64 = (public_key_b64 if public_key_b64 is not None
               else configured_public_key()).strip()
    if not key_b64:
        return
    if not signature_b64 or not signature_b64.strip():
        raise SignatureError("missing manifest signature")
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_b64, validate=True))
        sig = base64.b64decode(signature_b64.strip(), validate=True)
    except Exception as exc:
        raise SignatureError(f"invalid signature encoding: {exc}") from exc
    try:
        key.verify(sig, raw)
    except InvalidSignature as exc:
        raise SignatureError("manifest signature mismatch") from exc


def sign_bytes(raw: bytes, private_key_b64: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    try:
        seed = base64.b64decode(private_key_b64.strip(), validate=True)
        key = Ed25519PrivateKey.from_private_bytes(seed)
    except Exception as exc:
        raise SignatureError(f"invalid private key: {exc}") from exc
    return base64.b64encode(key.sign(raw)).decode("ascii")
