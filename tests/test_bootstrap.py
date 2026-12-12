"""
Tests for the environment bootstrap (k15m/bootstrap.py).

The bootstrap exists because aiohttp freezes its SSL context at import time:
``SSL_CERT_FILE`` has to be exported *before* aiohttp is imported, otherwise
every HTTPS call fails with a certificate error.
"""

from __future__ import annotations

import os
import ssl
from pathlib import Path

import pytest

from k15m import bootstrap
from k15m.kalshi import describe_transport_error


def test_env_wins_over_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv(bootstrap.SSL_CERT_ENV, "/already/exported.pem")
    env_file = tmp_path / ".env"
    env_file.write_text("SSL_CERT_FILE=/from/file.pem\n", encoding="utf-8")
    assert bootstrap.resolve_ca_file(env_file) == "/already/exported.pem"


def test_ca_file_is_read_from_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv(bootstrap.SSL_CERT_ENV, raising=False)
    bundle = tmp_path / "cert.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(f"SSL_CERT_FILE={bundle}\n", encoding="utf-8")
    assert bootstrap.resolve_ca_file(env_file) == str(bundle)


def test_missing_ca_file_in_env_file_is_ignored(tmp_path, monkeypatch):
    """A path that does not exist must not be exported - it would break TLS."""
    monkeypatch.delenv(bootstrap.SSL_CERT_ENV, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("SSL_CERT_FILE=/definitely/not/here.pem\n", encoding="utf-8")
    assert bootstrap.resolve_ca_file(env_file) is None


def test_missing_env_file_is_ignored(tmp_path, monkeypatch):
    monkeypatch.delenv(bootstrap.SSL_CERT_ENV, raising=False)
    assert bootstrap.resolve_ca_file(tmp_path / "nope.env") is None


def test_ensure_ssl_env_exports_the_ca_file(tmp_path, monkeypatch):
    monkeypatch.delenv(bootstrap.SSL_CERT_ENV, raising=False)
    bundle = tmp_path / "cert.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(f"SSL_CERT_FILE={bundle}\n", encoding="utf-8")
    try:
        assert bootstrap.ensure_ssl_env(env_file) == str(bundle)
        assert os.environ[bootstrap.SSL_CERT_ENV] == str(bundle)
    finally:
        os.environ.pop(bootstrap.SSL_CERT_ENV, None)


def test_refresh_rebuilds_the_cached_aiohttp_contexts():
    """The contexts aiohttp froze at import time must be replaceable."""
    assert bootstrap.refresh_aiohttp_ssl_contexts(None) is True
    import aiohttp.connector as connector

    context = connector._SSL_CONTEXT_VERIFIED
    assert isinstance(context, ssl.SSLContext)


def test_certificate_errors_are_not_reported_as_a_refused_connection():
    """A TLS problem must not be blamed on the network."""
    exc = Exception(
        "Cannot connect to host external-api.kalshi.com:443 ssl:default["
        "SSLCertVerificationError: certificate verify failed]"
    )
    message = describe_transport_error(exc)
    assert "certificate" in message.lower()
    assert "refused" not in message.lower()
