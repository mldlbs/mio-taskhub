import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mio_taskhub.update.signing import SignatureError, sign_bytes, verify_bytes
from mio_taskhub.update.source import GitHubReleaseSource, SourceError


@pytest.fixture
def keypair():
    priv = Ed25519PrivateKey.generate()
    from cryptography.hazmat.primitives import serialization
    seed = priv.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
        serialization.NoEncryption())
    pub = priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(seed).decode(), base64.b64encode(pub).decode()


MANIFEST = {
    "schema": 1, "version": "0.4.0", "channel": "stable",
    "released_at": "2026-09-22T10:00:00Z", "min_supported": "0.3.0",
    "mandatory": False, "notes": "n",
    "assets": [{
        "os": "windows", "arch": "x64",
        "url": "https://github.com/mldlbs/mio-taskhub/releases/download/v0.4.0/mio-taskhub-win64.zip",
        "sha256": "b" * 64, "size": 20, "format": "zip",
    }],
}


def test_sign_and_verify_roundtrip(keypair):
    seed, pub = keypair
    raw = json.dumps(MANIFEST).encode()
    sig = sign_bytes(raw, seed)
    verify_bytes(raw, sig, pub)
    with pytest.raises(SignatureError):
        verify_bytes(raw + b" ", sig, pub)


def test_signed_manifest_is_accepted(keypair):
    seed, pub = keypair
    raw = json.dumps(MANIFEST).encode()
    sig = sign_bytes(raw, seed)

    def opener(url):
        if url.endswith("latest.json"):
            return raw
        if url.endswith("latest.json.sig"):
            return (sig + "\n").encode()
        raise AssertionError(url)

    src = GitHubReleaseSource(
        base_url="https://github.com/mldlbs/mio-taskhub",
        opener=opener, public_key=pub)
    m = src.fetch_manifest()
    assert m.version == "0.4.0"


def test_tampered_manifest_is_rejected(keypair):
    seed, pub = keypair
    raw = json.dumps(MANIFEST).encode()
    sig = sign_bytes(raw, seed)

    def opener(url):
        if url.endswith("latest.json"):
            return raw.replace(b"0.4.0", b"9.9.9")
        if url.endswith("latest.json.sig"):
            return sig.encode()
        raise SourceError("api down")

    src = GitHubReleaseSource(
        base_url="https://github.com/mldlbs/mio-taskhub",
        opener=opener, public_key=pub)
    with pytest.raises(SourceError) as ei:
        src.fetch_manifest()
    assert "签名" in str(ei.value)


def test_missing_signature_is_rejected(keypair):
    _, pub = keypair
    raw = json.dumps(MANIFEST).encode()

    def opener(url):
        if url.endswith("latest.json"):
            return raw
        raise SourceError("404")

    src = GitHubReleaseSource(
        base_url="https://github.com/mldlbs/mio-taskhub",
        opener=opener, public_key=pub)
    with pytest.raises(SourceError) as ei:
        src.fetch_manifest()
    assert "签名" in str(ei.value)


def test_api_fallback_verifies_latest_json_asset(keypair):
    seed, pub = keypair
    raw = json.dumps(MANIFEST).encode()
    sig = sign_bytes(raw, seed)
    rel = {
        "tag_name": "v0.4.0",
        "assets": [
            {"name": "mio-taskhub-win64.zip", "size": 20,
             "browser_download_url": "https://github.com/mldlbs/mio-taskhub/releases/download/v0.4.0/mio-taskhub-win64.zip"},
            {"name": "latest.json", "browser_download_url":
             "https://github.com/mldlbs/mio-taskhub/releases/download/v0.4.0/latest.json"},
            {"name": "latest.json.sig", "browser_download_url":
             "https://github.com/mldlbs/mio-taskhub/releases/download/v0.4.0/latest.json.sig"},
        ],
    }

    def opener(url):
        if url.endswith("latest.json"):
            raise SourceError("cdn down")
        if url.endswith("latest.json.sig"):
            return (sig + "\n").encode()
        if url.endswith("/latest.json"):
            return raw
        if url.endswith("/releases/latest"):
            return json.dumps(rel).encode()
        raise AssertionError(url)

    # direct CDN 404 -> API fallback; asset URLs are fetched via the same opener
    src = GitHubReleaseSource(
        base_url="https://internal.local/updates",
        opener=opener, public_key=pub)
    # non-github base has no API fallback; use github base for this test
    def opener2(url):
        if url.endswith("latest.json") and "/releases/download/" not in url:
            raise SourceError("cdn down")
        if url.endswith("latest.json.sig") and "/releases/download/" in url:
            return (sig + "\n").encode()
        if url.endswith("/latest.json"):
            return raw
        if url.endswith("/releases/latest"):
            return json.dumps(rel).encode()
        raise AssertionError(url)

    src = GitHubReleaseSource(
        base_url="https://github.com/mldlbs/mio-taskhub",
        opener=opener2, public_key=pub)
    m = src.fetch_manifest()
    assert m.version == "0.4.0"
