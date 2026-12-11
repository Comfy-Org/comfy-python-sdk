"""Content-addressed asset handles and their constructors.

``client.assets.from_*`` returns a **lazy** :class:`Asset` handle: no network at
construction. On first use (``commit``/``as_reference``/submit) the handle hashes
its bytes locally with blake3, probes the server's dedup fast-path
(``HEAD by-hash`` then ``from-hash`` mint over existing bytes; ``from-hash``
alone when a project is in effect), and only streams a
full ``multipart`` upload when the server does not already have the bytes. Because
the handle carries an idempotency key, re-running a script re-uploads nothing
whose bytes already made it to the server.
"""

from __future__ import annotations

import asyncio
import mimetypes
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from os import PathLike
from os.path import basename, getsize
from typing import BinaryIO

import httpx

from comfy_low.errors import ApiError
from comfy_low.models import Asset as LowAsset
from comfy_low.transport import AsyncComfyLow, ComfyLow, optional_project_id

from . import _core, _hashing
from .exceptions import translating
from .outputs import DownloadUrl

Opener = Callable[[], "tuple[BinaryIO, int | None]"]
Hasher = Callable[[], str]

_DEFAULT_CT = "application/octet-stream"
_UNBOUND = object()


@dataclass
class _Source:
    """A resolved byte source: how to hash it and how to open it for upload."""

    content_type: str
    file_path: str
    hasher: Hasher
    opener: Opener


def _guess_content_type(name: str | None) -> str:
    if name:
        guessed, _ = mimetypes.guess_type(name)
        if guessed:
            return guessed
    return _DEFAULT_CT


class _AssetBase:
    _is_comfy_asset = True

    def __init__(self, source: _Source, project_id: str | None = None) -> None:
        self._project_id = optional_project_id(project_id)
        self._content_type = source.content_type
        self._file_path = source.file_path
        self._hasher = source.hasher
        self._opener = source.opener
        self._hash: str | None = None
        self._id: str | None = None
        self._created_new: bool | None = None
        self._url: str | None = None
        self._job_id: str | None = None
        self._expires_at: datetime | None = None
        self._idempotency_key = _core.new_idempotency_key()
        # Set on the first upload attempt or a successful commit; `None` is the
        # workspace default. Rehydrated handles stay unbound.
        self._bound_project: object = _UNBOUND

    def _check_project(self, project_id: str | None) -> None:
        """Refuse a project other than the one this handle is pinned to.

        The asset and the upload's idempotency key belong to one project, so
        neither may be reused in another.
        """
        if self._bound_project is not _UNBOUND and self._bound_project != project_id:
            raise ValueError(
                "asset_project_mismatch: this asset handle belongs to another project; "
                "create a new handle to use these bytes in this project"
            )

    def _precheck_job(self, job_project_id: str | None) -> None:
        """Every check a placing commit makes, with no request and no state change."""
        self._check_job_project(job_project_id)
        self._check_project(job_project_id)

    def _check_job_project(self, job_project_id: str | None) -> None:
        """Refuse a handle whose own project is not the job's: a job reads only
        assets in its own project."""
        if self._project_id is not None and self._project_id != job_project_id:
            raise ValueError(
                "asset_project_mismatch: this asset handle's project_id is not the "
                "job's project; a job can only read assets in its own project"
            )

    @property
    def id(self) -> str | None:
        return self._id

    @property
    def file_path(self) -> str:
        return self._file_path

    @property
    def hash(self) -> str:
        """The local blake3 (computed once, lazily).

        Raises ``RuntimeError`` when blake3 isn't installed and the asset has
        not been uploaded yet (an uploaded asset carries the server's hash).
        """
        if self._hash is None:
            self._hash = self._hasher()
        return self._hash

    def _digest(self) -> str | None:
        """The hash for the dedup probe, or ``None`` when blake3 is unavailable."""
        try:
            return self.hash
        except _hashing.HashUnavailable:
            _hashing.warn_unavailable_once()
            return None

    @property
    def created_new(self) -> bool | None:
        return self._created_new

    @property
    def job_id(self) -> str | None:
        """The id of the job that produced this asset, or ``None`` for an
        asset with no producing job (e.g. a plain upload)."""
        return self._job_id

    @property
    def expires_at(self) -> datetime | None:
        """Retention deadline for this asset, or ``None`` if it doesn't
        expire."""
        return self._expires_at

    def _apply(self, asset: LowAsset) -> None:
        self._id = asset.id
        if asset.hash:
            self._hash = asset.hash
        self._created_new = asset.created_new
        self._url = str(asset.url)
        self._job_id = asset.job_id
        self._expires_at = asset.expires_at

    def __repr__(self) -> str:
        state = self._id or "uncommitted"
        return f"{type(self).__name__}(file_path={self._file_path!r}, {state})"


class Asset(_AssetBase):
    """A lazy asset handle bound to the synchronous client."""

    def __init__(self, low: ComfyLow, source: _Source, project_id: str | None = None) -> None:
        super().__init__(source, project_id)
        self._low = low
        # One commit per handle: concurrent submits must not both upload.
        self._lock = threading.Lock()

    def commit(self) -> str:
        """Force the hash/dedup/upload now; return the asset UUID."""
        return self._commit(None)

    def _commit(self, fallback_project_id: str | None, *, placing: bool = False) -> str:
        """Commit and return the asset id.

        ``placing`` means a job is being created in ``fallback_project_id``
        (already resolved; ``None`` is the workspace default), so a committed
        handle pinned elsewhere is refused. A plain read just returns the id.
        """
        with self._lock:
            if placing:
                self._check_job_project(fallback_project_id)
            project_id = self._project_id or (
                fallback_project_id if placing else self._low.project_id
            )
            if self._id is not None and not placing:
                return self._id
            self._check_project(project_id)
            if self._id is not None:
                return self._id
            digest = self._digest()
            with translating():
                asset = None if digest is None else self._existing(digest, project_id)
                if asset is None:
                    self._bound_project = project_id  # before the key is first sent
                    fh, size = self._opener()
                    try:
                        asset = self._low.post_assets(
                            fh,
                            self._content_type,
                            self._file_path,
                            expected_hash=digest,
                            idempotency_key=self._idempotency_key,
                            file_size=size,
                            project_id=project_id,
                            use_default_project=False,
                        )
                    finally:
                        fh.close()
            self._bound_project = project_id
            self._apply(asset)
            assert self._id is not None
            return self._id

    def _existing(self, digest: str, project_id: str | None) -> LowAsset | None:
        """The asset minted over bytes the server already has, or ``None``.

        ``project_id`` is resolved (``None`` is the workspace default), so the
        transport must not substitute its own default.
        """
        if project_id is None:
            if not self._low.head_asset_by_hash(digest, use_default_project=False):
                return None
            return self._low.asset_from_hash(
                digest, file_path=self._file_path, use_default_project=False
            )
        # HEAD answers a project refusal with no body (a 404 reads as "absent",
        # a 403 loses its code); from-hash refusals carry their code.
        try:
            return self._low.asset_from_hash(
                digest, file_path=self._file_path, project_id=project_id, use_default_project=False
            )
        except ApiError as exc:
            if exc.code == "blob_not_found":
                return None
            raise

    def delete(self) -> None:
        """Delete this asset from storage."""
        if self._id is None:
            raise RuntimeError("cannot delete an uncommitted asset")
        with translating():
            self._low.delete_asset(self._id)
        self._id = None

    def as_reference(self) -> dict[str, object]:
        """The ``core/ASSET`` object (commits first if needed)."""
        self.commit()
        assert self._id is not None
        return _core.asset_reference(self._id, hash=self._hash, file_path=self._file_path)

    def get_download_url(self) -> DownloadUrl:
        """A directly-fetchable URL for this asset's bytes (commits first if
        needed).

        The counterpart of ``Output.get_download_url`` for an *uploaded* asset:
        hand the URL to anything that fetches by URL instead of streaming the
        bytes through your process — e.g. a Comfy Router model whose input
        takes an image URL. On a Cloud/serverless backend it is a short-lived,
        self-authorizing signed URL readable with no further auth; on a
        self-hosted backend it is the content endpoint itself, where normal
        auth still applies, so an external service cannot fetch it.

        The returned ``expires_at`` is the signed URL's own expiry, read from
        the URL when the SDK recognizes the signature format (today: GCS-style
        ``X-Goog-Date``/``X-Goog-Expires`` query parameters). It is ``None``
        whenever there is no expiry to read — always on a self-hosted backend,
        and also for a signed URL in a format this SDK does not parse — so
        treat ``None`` as "unknown", not "never expires". It is unrelated to
        this handle's ``expires_at`` property, which is the asset's *retention*
        deadline.
        """
        self.commit()
        assert self._id is not None
        with translating():
            url, expires_at = self._low.get_asset_content_url(self._id)
        return DownloadUrl(url=url, expires_at=expires_at)


class AsyncAsset(_AssetBase):
    """A lazy asset handle bound to the asynchronous client."""

    def __init__(self, low: AsyncComfyLow, source: _Source, project_id: str | None = None) -> None:
        super().__init__(source, project_id)
        self._low = low
        # Made on first commit, so the handle is not tied to the loop it was built in.
        self._lock: asyncio.Lock | None = None

    async def commit(self) -> str:
        return await self._commit(None)

    async def _commit(self, fallback_project_id: str | None, *, placing: bool = False) -> str:
        """See :meth:`Asset._commit`."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if placing:
                self._check_job_project(fallback_project_id)
            project_id = self._project_id or (
                fallback_project_id if placing else self._low.project_id
            )
            if self._id is not None and not placing:
                return self._id
            self._check_project(project_id)
            if self._id is not None:
                return self._id
            digest = self._digest()
            with translating():
                asset = None if digest is None else await self._existing(digest, project_id)
                if asset is None:
                    self._bound_project = project_id  # before the key is first sent
                    fh, size = self._opener()
                    try:
                        asset = await self._low.post_assets(
                            fh,
                            self._content_type,
                            self._file_path,
                            expected_hash=digest,
                            idempotency_key=self._idempotency_key,
                            file_size=size,
                            project_id=project_id,
                            use_default_project=False,
                        )
                    finally:
                        fh.close()
            self._bound_project = project_id
            self._apply(asset)
            assert self._id is not None
            return self._id

    async def _existing(self, digest: str, project_id: str | None) -> LowAsset | None:
        """See :meth:`Asset._existing`."""
        if project_id is None:
            if not await self._low.head_asset_by_hash(digest, use_default_project=False):
                return None
            return await self._low.asset_from_hash(
                digest, file_path=self._file_path, use_default_project=False
            )
        try:
            return await self._low.asset_from_hash(
                digest, file_path=self._file_path, project_id=project_id, use_default_project=False
            )
        except ApiError as exc:
            if exc.code == "blob_not_found":
                return None
            raise

    async def delete(self) -> None:
        """Delete this asset from storage."""
        if self._id is None:
            raise RuntimeError("cannot delete an uncommitted asset")
        with translating():
            await self._low.delete_asset(self._id)
        self._id = None

    async def as_reference(self) -> dict[str, object]:
        await self.commit()
        assert self._id is not None
        return _core.asset_reference(self._id, hash=self._hash, file_path=self._file_path)

    async def get_download_url(self) -> DownloadUrl:
        """See the sync ``Asset.get_download_url`` for the redirect/inline
        split."""
        await self.commit()
        assert self._id is not None
        with translating():
            url, expires_at = await self._low.get_asset_content_url(self._id)
        return DownloadUrl(url=url, expires_at=expires_at)


# ---- source builders (shared, sans-IO except explicit reads) ------------


def _file_source(path: str | PathLike[str]) -> _Source:
    p = str(path)
    name = basename(p)
    return _Source(
        content_type=_guess_content_type(name),
        file_path=name,
        hasher=lambda: _hashing.hash_file(p),
        opener=lambda: (open(p, "rb"), getsize(p)),
    )


def _bytes_source(data: bytes, filename: str | None, content_type: str | None) -> _Source:
    name = filename or "upload.bin"
    return _Source(
        content_type=content_type or _guess_content_type(filename),
        file_path=name,
        hasher=lambda: _hashing.hash_bytes(data),
        opener=lambda: (BytesIO(data), len(data)),
    )


class AssetFactory:
    """``client.assets`` — sync alternative constructors for :class:`Asset`."""

    def __init__(self, low: ComfyLow) -> None:
        self._low = low

    def from_file(self, path: str | PathLike[str], *, project_id: str | None = None) -> Asset:
        return Asset(self._low, _file_source(path), project_id)

    def from_bytes(
        self,
        data: bytes,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        project_id: str | None = None,
    ) -> Asset:
        return Asset(self._low, _bytes_source(data, filename, content_type), project_id)

    def from_stream(
        self,
        stream: BinaryIO,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        project_id: str | None = None,
    ) -> Asset:
        project_id = optional_project_id(project_id)
        # A stream needs a full pass to hash; buffer it so the dedup probe can run
        # before upload and the bytes can be re-read for the upload itself.
        data = stream.read()
        return Asset(self._low, _bytes_source(data, filename, content_type), project_id)

    def from_url(self, url: str, *, project_id: str | None = None) -> Asset:
        # Client-side download (not a server-side fetch): the bytes must transit
        # the same blake3 -> dedup -> upload pipeline as every other source.
        project_id = optional_project_id(project_id)
        resp = httpx.get(url, follow_redirects=True)
        resp.raise_for_status()
        filename = basename(httpx.URL(url).path) or "download.bin"
        ct = resp.headers.get("Content-Type", "").split(";")[0] or None
        return Asset(self._low, _bytes_source(resp.content, filename, ct), project_id)

    def get(self, asset_id: str) -> Asset:
        """Rehydrate an already-committed asset by UUID."""
        with translating():
            model = self._low.get_asset(asset_id)
        asset = Asset(self._low, _rehydrated_source(model, asset_id))
        asset._apply(model)
        return asset

    def delete(self, asset_id: str) -> None:
        """Delete an asset by UUID."""
        with translating():
            self._low.delete_asset(asset_id)


class AsyncAssetFactory:
    """``client.assets`` — async alternative constructors for :class:`AsyncAsset`."""

    def __init__(self, low: AsyncComfyLow) -> None:
        self._low = low

    def from_file(self, path: str | PathLike[str], *, project_id: str | None = None) -> AsyncAsset:
        return AsyncAsset(self._low, _file_source(path), project_id)

    def from_bytes(
        self,
        data: bytes,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        project_id: str | None = None,
    ) -> AsyncAsset:
        return AsyncAsset(self._low, _bytes_source(data, filename, content_type), project_id)

    def from_stream(
        self,
        stream: BinaryIO,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        project_id: str | None = None,
    ) -> AsyncAsset:
        project_id = optional_project_id(project_id)
        data = stream.read()
        return AsyncAsset(self._low, _bytes_source(data, filename, content_type), project_id)

    async def from_url(self, url: str, *, project_id: str | None = None) -> AsyncAsset:
        project_id = optional_project_id(project_id)
        async with httpx.AsyncClient(follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            content = resp.content
        filename = basename(httpx.URL(url).path) or "download.bin"
        ct = resp.headers.get("Content-Type", "").split(";")[0] or None
        return AsyncAsset(self._low, _bytes_source(content, filename, ct), project_id)

    async def get(self, asset_id: str) -> AsyncAsset:
        with translating():
            model = await self._low.get_asset(asset_id)
        asset = AsyncAsset(self._low, _rehydrated_source(model, asset_id))
        asset._apply(model)
        return asset

    async def delete(self, asset_id: str) -> None:
        """Delete an asset by UUID."""
        with translating():
            await self._low.delete_asset(asset_id)


def _no_opener() -> tuple[BinaryIO, int | None]:
    raise RuntimeError("this asset is already committed; nothing to upload")


def _rehydrated_source(model: LowAsset, asset_id: str) -> _Source:
    """A source for an already-committed asset (rehydrated by UUID): it never
    uploads, so the opener is a guard.
    """
    return _Source(
        content_type=model.content_type,
        file_path=model.file_path or asset_id,
        hasher=lambda: model.hash or "",
        opener=_no_opener,
    )
