"""Uploads with and without blake3: dedup when it's there, plain upload when not."""

from __future__ import annotations

import importlib
import logging
import sys
from typing import Any

import pytest

from comfy_sdk import Comfy, _hashing


@pytest.fixture
def no_blake3(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Reload the hashing module as if blake3 failed to import."""
    monkeypatch.setitem(sys.modules, "blake3", None)  # makes the import raise
    reloaded = importlib.reload(_hashing)
    yield reloaded
    monkeypatch.delitem(sys.modules, "blake3")
    importlib.reload(_hashing)


def test_hashing_with_blake3() -> None:
    assert _hashing.available()
    assert _hashing.hash_bytes(b"abc").startswith("blake3:")


def test_import_failure_disables_hashing(no_blake3: Any) -> None:
    assert not no_blake3.available()
    with pytest.raises(no_blake3.HashUnavailable):
        no_blake3.hash_bytes(b"abc")


def test_upload_dedups_with_blake3(server: Any) -> None:
    server.state.known_hashes.add(_hashing.hash_bytes(b"same bytes"))
    with Comfy() as client:
        asset = client.assets.from_bytes(b"same bytes", filename="a.png")
        asset.commit()
    assert asset.created_new is False  # minted from the existing hash, no upload


def test_upload_without_blake3_skips_dedup_and_warns_once(
    no_blake3: Any, server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="comfy_sdk")
    with Comfy() as client:
        first = client.assets.from_bytes(b"one", filename="a.png")
        second = client.assets.from_bytes(b"two", filename="b.png")
        assert first.commit() and second.commit()
    assert first.created_new is True
    assert first.hash == server.state.server_hash  # the server's hash, after upload
    warnings = [r for r in caplog.records if "blake3 is not installed" in r.message]
    assert len(warnings) == 1
