"""Toolkit-free unit tests for nulz.services abstractions and default implementations."""

from __future__ import annotations

import dataclasses
import subprocess
import sys
from typing import Any, cast

import pytest

from nulz.services import (
    DefaultPluginCatalogService,
    DefaultUpdateService,
    PluginCatalogService,
    UpdateService,
)
from nulz.updater import LaunchInstallResult, UpdateClient


def test_services_module_is_toolkit_free() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import nulz.services; "
                "assert not any(k == 'PySide6' or k.startswith('PySide6.') for k in sys.modules)"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_default_plugin_catalog_service_defaults_and_overrides() -> None:
    default_svc = DefaultPluginCatalogService()
    assert isinstance(default_svc, PluginCatalogService)
    assert default_svc.load_entries() is None
    assert default_svc.urlopen_fn is None

    sentinel_entries = cast("Any", (object(),))

    def _fake_urlopen(url: str) -> str:
        return url

    custom_svc = DefaultPluginCatalogService(
        catalog_entries=sentinel_entries,
        urlopen_fn=_fake_urlopen,
    )
    assert isinstance(custom_svc, PluginCatalogService)
    assert custom_svc.load_entries() is sentinel_entries
    assert custom_svc.urlopen_fn is _fake_urlopen

    with pytest.raises(dataclasses.FrozenInstanceError):
        cast("Any", custom_svc).urlopen_fn = None


def test_default_update_service_defaults_and_overrides() -> None:
    default_svc = DefaultUpdateService()
    assert isinstance(default_svc, UpdateService)
    assert default_svc.install_verified is None
    client = default_svc.create_client()
    assert isinstance(client, UpdateClient)

    fake_client = object()

    def _fake_install_verified(_download: object, _safety: object) -> LaunchInstallResult:
        return LaunchInstallResult(should_quit=False, message="stubbed")

    custom_svc = DefaultUpdateService(
        client_factory=lambda: cast("Any", fake_client),
        install_verified=_fake_install_verified,
    )
    assert isinstance(custom_svc, UpdateService)
    assert custom_svc.create_client() is fake_client
    assert custom_svc.install_verified is _fake_install_verified

    with pytest.raises(dataclasses.FrozenInstanceError):
        cast("Any", custom_svc).install_verified = None
