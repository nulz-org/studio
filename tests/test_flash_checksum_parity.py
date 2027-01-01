"""Tests for FlashDialog/preflight checksum parity and flash_preflight_completed (#193)."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, cast

from nulz import analytics
from nulz.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashPolicy,
    FlashStateMachine,
    expected_confirmation_token,
)
from nulz.flashing.helpers import audit_writable_image_checksums
from nulz.plugins.api import FlashResult
from nulz.rom.checksums import ChecksumDomainStatus, ChecksumRegistry, ChecksumReport
from nulz.rom.defs import RomDefinition, RomIdDef

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest


class _PluginFlasherWithFallbackChecksums:
    """Simulates a plugin flasher exposing dual-SUM16 fallback checksum verification."""

    provider_id = "acme.flasher"
    display_name = "ACME Plugin Flasher"
    capabilities = FlashCapabilities(
        supports_read=True,
        supports_write=True,
        supports_recovery=True,
        supports_verify=False,
        write_hardware_qualified=True,
        expected_rom_sizes=(0x1000,),
        protected_prefix_bytes=0,
    )

    def __init__(self, *, valid_fallback: bool = True, empty_domains: bool = False) -> None:
        self.valid_fallback = valid_fallback
        self.empty_domains = empty_domains
        self.verify_calls = 0

    @property
    def supported_ecus(self) -> tuple[str, ...]:
        return ("ACME01",)

    def identify(self, connection: Any) -> FlashEcuIdentity:
        del connection
        return FlashEcuIdentity(ecu_id="ACME01", rom_id="XML_NO_CS", mcu="SH", rom_size=0x1000)

    def read_rom(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        del connection, on_progress
        return b"\x11" * 0x1000

    def verify_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        del connection, image, on_progress
        return FlashResult(ok=True, detail="verified")

    def write_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        del connection, image, confirmed, on_progress
        return FlashResult(ok=True, detail="wrote image")

    def recover_ecu(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        del connection, image, confirmed, on_progress
        return FlashResult(ok=True, detail="recovered image")

    def verify_image_checksums(self, image: bytes) -> ChecksumReport:
        del image
        self.verify_calls += 1
        if self.empty_domains:
            return ChecksumReport(layout_key="acme_sum16", domains=())
        stored = 0x1234 if self.valid_fallback else 0xDEAD
        return ChecksumReport(
            layout_key="acme_sum16",
            domains=(
                ChecksumDomainStatus(
                    key="boot_sum16",
                    kind="sum16",
                    field=0x0800,
                    stored=stored,
                    calculated=0x1234,
                ),
            ),
        )


def _xml_def_without_checksums() -> RomDefinition:
    return RomDefinition(
        rom_id=RomIdDef(
            xmlid="XML_NO_CS",
            internal_id_address=0x0000,
            internal_id_string="ACME",
            file_size=0x1000,
        ),
        tables=(),
        checksum_layout=None,
        format_id="romraider-xml",
    )


def test_audit_and_preflight_fail_closed_for_xml_without_checksum_when_plugin_active(
    tmp_path: Path,
) -> None:
    image = b"ACME" + b"\x00" * (0x1000 - 4)
    rom_def = _xml_def_without_checksums()
    provider = _PluginFlasherWithFallbackChecksums(valid_fallback=True)
    empty_cs_reg = ChecksumRegistry(())

    audit = audit_writable_image_checksums(
        image,
        rom_definition=rom_def,
        checksum_verifier=None,
        checksum_registry=empty_cs_reg,
        provider=provider,
        prot_end=0,
    )
    assert audit.ok is False
    assert audit.source == "missing"
    assert audit.report is None
    assert provider.verify_calls == 0

    machine = FlashStateMachine(checksum_registry=empty_cs_reg)
    img_sha = hashlib.sha256(image).hexdigest()
    for op in ("write", "recovery"):
        token = expected_confirmation_token("XML_NO_CS", img_sha, operation=op)
        report = machine.preflight_write(
            provider,
            object(),
            image,
            rom_definition=rom_def,
            policy=FlashPolicy(
                read_only=False,
                dry_run=False,
                require_checksum=True,
                require_readback_backup=False,
                backup_dir=tmp_path / "backups",
            ),
            confirmed=True,
            confirm_token=token,
            operation=op,
        )
        assert report.passed is False
        assert "checksum_valid" in [c.code for c in report.blocking_failures]
    assert provider.verify_calls == 0


def test_audit_provider_fallback_still_works_when_rom_definition_is_none() -> None:
    image = b"\x00" * 0x1000
    prov_ok = _PluginFlasherWithFallbackChecksums(valid_fallback=True)
    audit_ok = audit_writable_image_checksums(
        image,
        rom_definition=None,
        checksum_verifier=None,
        checksum_registry=ChecksumRegistry(()),
        provider=prov_ok,
        prot_end=0,
    )
    assert audit_ok.ok is True
    assert audit_ok.source == "provider_fallback"
    assert audit_ok.report is not None
    assert prov_ok.verify_calls == 1

    # Empty domains from provider must fail closed as missing.
    prov_empty = _PluginFlasherWithFallbackChecksums(empty_domains=True)
    audit_empty = audit_writable_image_checksums(
        image,
        rom_definition=None,
        checksum_verifier=None,
        checksum_registry=ChecksumRegistry(()),
        provider=prov_empty,
        prot_end=0,
    )
    assert audit_empty.ok is False
    assert audit_empty.source == "missing"
    assert audit_empty.report is None


def test_audit_non_bool_and_raising_checksum_verifier_fail_closed() -> None:
    image = b"\x00" * 0x1000
    bad_verifier = cast("Any", lambda _img: "CHECKSUM FAILED!")
    audit_str = audit_writable_image_checksums(
        image,
        rom_definition=None,
        checksum_verifier=bad_verifier,
        checksum_registry=ChecksumRegistry(()),
        provider=None,
        prot_end=0,
    )
    assert audit_str.ok is False
    assert audit_str.source == "error"

    def _boom(_img: bytes) -> bool:
        raise RuntimeError("verifier exploded")

    audit_err = audit_writable_image_checksums(
        image,
        rom_definition=None,
        checksum_verifier=_boom,
        checksum_registry=ChecksumRegistry(()),
        provider=None,
        prot_end=0,
    )
    assert audit_err.ok is False
    assert audit_err.source == "error"
    assert "verifier exploded" in audit_err.detail


def test_flash_preflight_completed_emits_on_write_recover_and_direct_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(analytics, "track", lambda n, p=None: events.append((n, dict(p or {}))))

    image = b"ACME" + b"\x22" * (0x1000 - 4)
    img_sha = hashlib.sha256(image).hexdigest()
    provider = _PluginFlasherWithFallbackChecksums(valid_fallback=True)
    machine = FlashStateMachine(checksum_registry=ChecksumRegistry(()))
    write_token = expected_confirmation_token("ECU", img_sha, operation="write")
    rec_token = expected_confirmation_token("ECU", img_sha, operation="recovery")
    policy_ok = FlashPolicy(
        read_only=False,
        dry_run=False,
        require_checksum=True,
        require_rom_id_match=False,
        require_readback_backup=False,
        verify_after_write=False,
        backup_dir=tmp_path / "backups",
    )

    # 1) write_rom() blocked (unconfirmed + missing ROM ID match) emits flash_preflight_completed.
    res_blocked = machine.write_rom(
        provider,
        object(),
        image,
        policy=FlashPolicy(read_only=False, dry_run=False, require_readback_backup=False),
        confirmed=False,
    )
    assert res_blocked.ok is False
    pf_events = [p for n, p in events if n == "flash_preflight_completed"]
    assert len(pf_events) == 1
    assert pf_events[0]["operation"] == "write"
    assert pf_events[0]["provider"] == "custom"
    assert pf_events[0]["passed"] is False
    assert "operator_confirmation" in pf_events[0]["blocker_codes"]

    # 2) write_rom() passing emits flash_preflight_completed(passed=True, blocker_codes=[]).
    ecu_ident = provider.identify(object())
    events.clear()
    res_ok = machine.write_rom(
        provider,
        object(),
        image,
        policy=policy_ok,
        confirmed=True,
        confirm_token=write_token,
        ecu_identity=ecu_ident,
    )
    assert res_ok.ok is True
    pf_events = [p for n, p in events if n == "flash_preflight_completed"]
    assert len(pf_events) == 1
    assert pf_events[0] == {
        "operation": "write",
        "provider": "custom",
        "passed": True,
        "blocker_codes": [],
    }

    # 3) recover_ecu() emits flash_preflight_completed(operation="recovery") once.
    events.clear()
    rec_ok = machine.recover_ecu(
        provider,
        object(),
        image,
        policy=policy_ok,
        confirmed=True,
        confirm_token=rec_token,
        ecu_identity=ecu_ident,
    )
    assert rec_ok.ok is True
    pf_events = [p for n, p in events if n == "flash_preflight_completed"]
    assert len(pf_events) == 1
    assert pf_events[0]["operation"] == "recovery"
    assert pf_events[0]["passed"] is True

    # 4) Direct preflight_write() emits exactly once (no double emission).
    events.clear()
    report = machine.preflight_write(
        provider,
        object(),
        image,
        policy=policy_ok,
        confirmed=True,
        confirm_token=write_token,
    )
    assert report.passed is True
    pf_events = [p for n, p in events if n == "flash_preflight_completed"]
    assert len(pf_events) == 1
