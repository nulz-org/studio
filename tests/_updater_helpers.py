"""Shared HTTP and macOS bundle fixtures for auto-updater tests."""

from __future__ import annotations

import http.client
import io
import plistlib
import stat
import urllib.error
import urllib.request
import zipfile
from typing import TYPE_CHECKING, Self

from nulz import PRODUCT_NAME, updater

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


class _FakeHttpResponse:
    def __init__(
        self,
        body: bytes,
        *,
        headers: dict[str, str] | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self._stream = io.BytesIO(body)
        self._read_error = read_error
        self.headers = headers if headers is not None else {"Content-Length": str(len(body))}

    def read(self, size: int = -1) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._stream.read(size)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc) -> None:
        self._stream.close()


class _FakeOpener:
    def __init__(self, routes: Mapping[str, bytes | Exception | _FakeHttpResponse]) -> None:
        self.routes = dict(routes)
        self.requested: list[str] = []

    def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _FakeHttpResponse:
        self.requested.append(req.full_url)
        target = self.routes.get(req.full_url)
        if target is None:
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", http.client.HTTPMessage(), None
            )
        if isinstance(target, Exception):
            raise target
        if isinstance(target, _FakeHttpResponse):
            return target
        return _FakeHttpResponse(target)


def _make_macos_zip(
    zip_path: Path,
    *,
    app_name: str = f"{PRODUCT_NAME}.app",
    bundle_id: str = updater.DEFAULT_MACOS_BUNDLE_ID,
    version: str = "15.0.0",
    executable_name: str = PRODUCT_NAME,
    extra_entries: tuple[tuple[str, bytes, int], ...] = (),
) -> Path:
    plist_bytes = plistlib.dumps(
        {
            "CFBundleDisplayName": PRODUCT_NAME,
            "CFBundleExecutable": executable_name,
            "CFBundleIdentifier": bundle_id,
            "CFBundleName": PRODUCT_NAME,
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version,
        }
    )

    def _info(name: str, mode: int) -> zipfile.ZipInfo:
        zi = zipfile.ZipInfo(name)
        zi.create_system = 3
        zi.external_attr = mode << 16
        return zi

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(_info(f"{app_name}/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(_info(f"{app_name}/Contents/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(_info(f"{app_name}/Contents/MacOS/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(_info(f"{app_name}/Contents/Resources/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(
            _info(f"{app_name}/Contents/Info.plist", stat.S_IFREG | 0o644),
            plist_bytes,
        )
        zf.writestr(
            _info(f"{app_name}/Contents/MacOS/{executable_name}", stat.S_IFREG | 0o755),
            b"#!/bin/sh\nexit 0\n",
        )
        zf.writestr(
            _info(f"{app_name}/Contents/Resources/marker.txt", stat.S_IFREG | 0o644),
            f"v{version}\n".encode(),
        )
        for name, payload, mode in extra_entries:
            zf.writestr(_info(name, mode), payload)
    return zip_path
