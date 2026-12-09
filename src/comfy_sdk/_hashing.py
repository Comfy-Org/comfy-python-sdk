"""Local blake3 content hashing.

The hash is computed client-side purely as a *dedup hint* — the server always
recomputes it from the received bytes and that value is authoritative. We stream
the file in chunks so hashing a multi-GB input never buffers it whole.

``blake3`` is a compiled extension. A host app that bundles its own wheels
(Blender, a game engine) can end up without it for its platform. Then hashing
is unavailable and uploads skip the dedup probe and always send the bytes;
no other hash is substituted, because the server's dedup index is blake3.
"""

from __future__ import annotations

import logging
from typing import Any, BinaryIO

_blake3: Any
try:
    from blake3 import blake3 as _blake3
except ImportError:  # pragma: no cover - exercised by reloading in tests
    _blake3 = None

_CHUNK = 1024 * 1024
_log = logging.getLogger("comfy_sdk")
_warned = False


class HashUnavailable(RuntimeError):
    """``blake3`` is not importable, so no content hash can be computed."""

    def __init__(self) -> None:
        super().__init__(
            "blake3 is not installed for this Python; uploads skip deduplication "
            "and always send the file"
        )


def available() -> bool:
    """Whether blake3 hashing (and so upload dedup) is available."""
    return _blake3 is not None


def warn_unavailable_once() -> None:
    """Log, once per process, that uploads run without dedup."""
    global _warned
    if not _warned:
        _warned = True
        _log.warning("%s", HashUnavailable())


def _hasher() -> Any:
    if _blake3 is None:
        raise HashUnavailable()
    return _blake3()


def hash_bytes(data: bytes) -> str:
    """``blake3:<hex>`` of an in-memory buffer. Raises :class:`HashUnavailable`."""
    hasher = _hasher()
    hasher.update(data)
    return "blake3:" + str(hasher.hexdigest())


def hash_stream(stream: BinaryIO) -> str:
    """``blake3:<hex>`` of a seekable stream, read in chunks.

    Rewinds to position 0 first and leaves the stream at 0 afterwards so the same
    handle can then be uploaded from the start. Raises :class:`HashUnavailable`.
    """
    hasher = _hasher()
    stream.seek(0)
    while True:
        chunk = stream.read(_CHUNK)
        if not chunk:
            break
        hasher.update(chunk)
    stream.seek(0)
    return "blake3:" + str(hasher.hexdigest())


def hash_file(path: str) -> str:
    """``blake3:<hex>`` of a file on disk, streamed. Raises :class:`HashUnavailable`."""
    with open(path, "rb") as fh:
        return hash_stream(fh)
