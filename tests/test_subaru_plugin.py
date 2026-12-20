"""Unit tests for the built-in opt-in Subaru plugin (SSM2 & Denso)."""

from __future__ import annotations

from nulz.plugins import (
    SUBARU_DTC_DESCRIPTIONS,
    SUBARU_PLUGIN_ID,
    SUBARU_PLUGIN_VERSION,
    SUBARU_WRX_5MT_DYNO_PRESET,
    SubaruDiagnosticsProvider,
    SubaruPlugin,
    create_plugin_host,
    verify_plugin_contract,
)
from nulz.protocols.ssm import SsmProtocol
from nulz.rom.checksums import (
    Subaru16BitChecksumProvider,
    Subaru32BitDensoChecksumProvider,
)


def test_subaru_plugin_manifest_and_disabled_by_default() -> None:
    manifest = SubaruPlugin.manifest
    assert manifest.plugin_id == SUBARU_PLUGIN_ID == "subaru"
    assert manifest.version == SUBARU_PLUGIN_VERSION
    assert manifest.builtin is True
    assert manifest.default_enabled is False
    assert set(manifest.capabilities) >= {"protocol", "checksum", "diagnostics", "preset"}

    # Fresh default PluginHost registers SubaruPlugin as disabled by default.
    host = create_plugin_host(include_entry_points=False)
    rec = host.status(SUBARU_PLUGIN_ID)
    assert rec is not None
    assert rec.state == "disabled"
    assert host.get_plugin(SUBARU_PLUGIN_ID) is None
    assert SUBARU_PLUGIN_ID not in host.loaded_plugin_ids()

    # None of Subaru's providers are registered while disabled.
    assert "ssm" not in [p.protocol_id for p in host.protocols.providers()]
    assert not any(
        isinstance(p, (Subaru32BitDensoChecksumProvider, Subaru16BitChecksumProvider))
        for p in host.checksums.providers()
    )
    assert not any(
        isinstance(p, SubaruDiagnosticsProvider) for p in host.diagnostics.providers()
    )
    assert "subaru_wrx_5mt" not in host.dyno_presets


def test_subaru_plugin_activation_capabilities_contract_and_clean_unload() -> None:
    # Passes Plugin API v1.0 contract verification with zero errors/warnings.
    report = verify_plugin_contract(SubaruPlugin())
    assert report.passed, f"contract issues: {report.issues}"
    assert report.plugin_id == SUBARU_PLUGIN_ID
    assert report.warnings == ()

    # Activates cleanly when explicitly opted in via enabled_ids=("subaru",).
    host = create_plugin_host(
        include_entry_points=False,
        enabled_ids=(SUBARU_PLUGIN_ID,),
    )
    rec = host.status(SUBARU_PLUGIN_ID)
    assert rec is not None
    assert rec.state == "loaded"
    assert isinstance(host.get_plugin(SUBARU_PLUGIN_ID), SubaruPlugin)
    assert SUBARU_PLUGIN_ID in host.loaded_plugin_ids()

    # Protocol: SsmProtocol registered.
    ssm_proto = host.protocols.get("ssm")
    assert isinstance(ssm_proto, SsmProtocol)

    # Checksums: both 32-bit Denso and 16-bit Subaru providers registered.
    cs_providers = host.checksums.providers()
    assert any(isinstance(p, Subaru32BitDensoChecksumProvider) for p in cs_providers)
    assert any(isinstance(p, Subaru16BitChecksumProvider) for p in cs_providers)

    # Diagnostics: Subaru DTC descriptions registered.
    diag_providers = host.diagnostics.providers()
    assert any(isinstance(p, SubaruDiagnosticsProvider) for p in diag_providers)
    merged_dtcs = host.diagnostics.merged_dtc_descriptions()
    assert "P0244" in merged_dtcs
    assert "P2004" in merged_dtcs
    assert merged_dtcs["P0244"] == SUBARU_DTC_DESCRIPTIONS["P0244"]

    # Dyno preset: "subaru_wrx_5mt" registered.
    assert "subaru_wrx_5mt" in host.dyno_presets
    dyno = host.dyno_presets.get("subaru_wrx_5mt")
    assert dyno == SUBARU_WRX_5MT_DYNO_PRESET

    # Unload leaves zero registry leaks across all registries.
    assert host.unload_plugin(SUBARU_PLUGIN_ID) is True
    assert host.get_plugin(SUBARU_PLUGIN_ID) is None
    assert SUBARU_PLUGIN_ID not in host.loaded_plugin_ids()
    assert "ssm" not in [p.protocol_id for p in host.protocols.providers()]
    assert not any(
        isinstance(p, (Subaru32BitDensoChecksumProvider, Subaru16BitChecksumProvider))
        for p in host.checksums.providers()
    )
    assert not any(
        isinstance(p, SubaruDiagnosticsProvider) for p in host.diagnostics.providers()
    )
    assert "P0244" not in host.diagnostics.merged_dtc_descriptions()
    assert "subaru_wrx_5mt" not in host.dyno_presets
