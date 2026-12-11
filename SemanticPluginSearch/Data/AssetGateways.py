"""HTTP access to the project published assets and readmes.

Every gateway receives its transport, a function fetching one http(s) URL
with a byte cap: inside QGIS it is QgisBridge.NetworkTransport.qgisFetchUrl
(QGIS network stack, proxy and authentication aware), and in tests an
in-memory fixture. This layer itself opens no connection.

This module is part of the Data layer: it must import neither qgis nor Qt.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from ..Domain.Entities import PluginInfo, RemoteFile, RemoteIndex, UniverseRelease
from ..Domain.Ports import AssetGateway, ReadmeGateway

INDEX_FORMAT = "qgis-semantic-search-index-v1"
USER_AGENT = "QGIS-SemanticPluginSearch"
MAX_README_BYTES = 400_000
MAX_ASSET_BYTES = 50_000_000


class TransportError(RuntimeError):
    """A network transfer failed."""


class ChecksumMismatch(TransportError):
    """A downloaded file does not match its published checksum or size."""


class IndexFormatError(ValueError):
    """The published index file does not match the expected format."""


class ReadmeUnavailable(LookupError):
    """No readme could be retrieved for a plugin."""


def parseIndexDocument(document: bytes | dict) -> RemoteIndex:
    """Parse and validate an index.json document."""
    data = document if isinstance(document, dict) else json.loads(document)
    if data.get("format") != INDEX_FORMAT:
        raise IndexFormatError(f"unsupported index format: {data.get('format')!r}")
    modelData = data.get("model") or {}
    model = RemoteFile(
        url=str(modelData.get("url", "")),
        sha256=str(modelData.get("sha256", "")),
        bytes=int(modelData.get("bytes", 0)),
    )
    universes: dict[str, UniverseRelease] = {}
    # universes_q8: the same databases with int8 vectors, about half the
    # download; older indexes have only the float32 universes.
    releases = data.get("universes_q8") or data.get("universes") or {}
    for key, release in releases.items():
        database = RemoteFile(
            url=str(release.get("url", "")),
            sha256=str(release.get("sha256", "")),
            bytes=int(release.get("bytes", 0)),
        )
        universes[str(key)] = UniverseRelease(
            database=database,
            buildStamp=str(release.get("build_stamp", "")),
            pluginCount=int(release.get("plugin_count", 0)),
        )
    return RemoteIndex(
        generatedAt=str(data.get("generated_at", "")),
        model=model,
        modelId=str(modelData.get("model_id", "")),
        modelDim=int(modelData.get("dim", 0)),
        universes=universes,
    )


def httpsOnly(transport):  # noqa: ANN001, ANN201
    """Wrap a transport so it refuses anything but https:// URLs.

    The index, the model and the databases are always served over HTTPS;
    a plain http:// URL there, from a changed setting or a tampered index,
    is refused rather than fetched without TLS.
    """

    def fetch(url: str, *args, **kwargs) -> bytes:  # noqa: ANN002, ANN003
        if not url.lower().startswith("https://"):
            raise TransportError(f"refusing a non HTTPS data URL: {url}")
        return transport(url, *args, **kwargs)

    return fetch


class HttpAssetGateway(AssetGateway):
    """Concrete index fetching gateway; the index URL comes from settings."""

    def __init__(self, indexUrl: str, transport) -> None:  # noqa: ANN001
        self.indexUrl = indexUrl
        self.transport = transport
        self.downloader = _VerifiedDownloader(transport)

    def fetchIndex(self) -> RemoteIndex:
        return parseIndexDocument(self.transport(self.indexUrl))

    def downloadVerified(self, remoteFile: RemoteFile, destination: Path) -> None:
        self.downloader.downloadVerified(remoteFile, destination)


class _VerifiedDownloader:
    """Checksum verified, atomic file downloads with a hard size cap."""

    MAX_ASSET_BYTES = 50_000_000

    def __init__(self, transport, maxBytes: int = MAX_ASSET_BYTES) -> None:  # noqa: ANN001
        self.transport = transport
        self.maxBytes = maxBytes

    def downloadVerified(self, remoteFile: RemoteFile, destination: Path) -> None:
        payload = self.transport(remoteFile.url, maxBytes=self.maxBytes)
        if len(payload) > self.maxBytes:
            raise TransportError(
                f"download too large for {remoteFile.url}:"
                f" {len(payload)} > {self.maxBytes}"
            )
        # The checksum is required: a file the index does not vouch for is
        # never written to the cache.
        if not remoteFile.sha256:
            raise ChecksumMismatch(f"no published checksum for {remoteFile.url}")
        digest = hashlib.sha256(payload).hexdigest()
        if digest != remoteFile.sha256.lower():
            raise ChecksumMismatch(
                f"checksum mismatch for {remoteFile.url}:"
                f" {digest} != {remoteFile.sha256}"
            )
        if remoteFile.bytes and len(payload) != remoteFile.bytes:
            raise ChecksumMismatch(
                f"size mismatch for {remoteFile.url}:"
                f" {len(payload)} != {remoteFile.bytes}"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        handle, temporaryName = tempfile.mkstemp(
            dir=str(destination.parent), prefix=destination.name + "."
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(payload)
            os.replace(temporaryName, destination)
        except BaseException:
            Path(temporaryName).unlink(missing_ok=True)
            raise


class HttpIconGateway:
    """Fetches plugin icons with a local disk cache and in memory hits."""

    MAX_ICON_BYTES = 300_000

    def __init__(self, cacheDir: Path, transport) -> None:  # noqa: ANN001
        self.cacheDir = Path(cacheDir)
        self.cacheDir.mkdir(parents=True, exist_ok=True)
        self.transport = transport
        self.cache: dict[str, bytes] = {}

    def fetchIcon(self, url: str) -> bytes:
        """Return the icon bytes for url, or raise for missing/invalid icons."""
        if url in self.cache:
            return self.cache[url]
        path = self._pathFor(url)
        if path.is_file():
            payload = path.read_bytes()
        else:
            payload = self.transport(url, maxBytes=self.MAX_ICON_BYTES)
            _assertImage(payload, url)
            path.write_bytes(payload)
        self.cache[url] = payload
        return payload

    def _pathFor(self, url: str) -> Path:
        import hashlib

        suffix = Path(url.split("?")[0]).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg", ".gif", ".svg"):
            suffix = ".png"
        return self.cacheDir / (hashlib.sha256(url.encode()).hexdigest() + suffix)


def _assertImage(payload: bytes, url: str) -> None:
    signatures = (b"\x89PNG", b"\xff\xd8", b"GIF87a", b"GIF89a", b"<?xml", b"<svg")
    if not payload or not payload.startswith(signatures):
        raise ValueError(f"not an image: {url}")


class HttpReadmeGateway(ReadmeGateway):
    """Fetches readme text, preferring the URL resolved by the pipeline."""

    def __init__(self, transport, maxBytes: int = MAX_README_BYTES) -> None:  # noqa: ANN001
        self.transport = transport
        self.maxBytes = maxBytes
        self.cache: dict[int, str] = {}

    def fetchReadme(self, info: PluginInfo) -> str:
        if info.pluginId in self.cache:
            return self.cache[info.pluginId]
        for url in self._candidateUrls(info):
            try:
                payload = self.transport(url, maxBytes=self.maxBytes)
            except TransportError:
                continue
            if payload:
                text = payload[: self.maxBytes].decode("utf-8", errors="replace")
                self.cache[info.pluginId] = text
                return text
        raise ReadmeUnavailable(info.name)

    def _candidateUrls(self, info: PluginInfo) -> list[str]:
        candidates = []
        if info.readmeUrl:
            candidates.append(info.readmeUrl)
        if info.repository.startswith("http"):
            base = info.repository.rstrip("/").removesuffix(".git")
            candidates.append(f"{base}/raw/HEAD/README.md")
        return candidates

# @impl 0f87-6ae3-6985-9c48
