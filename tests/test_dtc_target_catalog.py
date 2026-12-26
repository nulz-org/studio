"""Tests for Plugin API v1.1 target-scoped DTC descriptions and BitwiseSwitch search."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz_studio_sdk import (
    DiagnosticsExtensionProvider,
    DiagnosticsRegistry,
    DiagnosticTargetSpec,
    DtcEntry,
)

from nulz.diagnostics import DiagnosticsProvider, DtcDescriptionCatalog
from nulz.protocols.base import ProtocolParameter, ProtocolSample, ProtocolSession
from nulz.rom.models import BitDef, TableDef
from nulz.transport.base import TransportConfig, TransportConnection

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class _MultiModuleDiagExt(DiagnosticsExtensionProvider):
    provider_id = "acme.multi_module"
    display_name = "Acme Multi-Module Diagnostics"

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return (
            DiagnosticTargetSpec(
                target_id="acme.ecm",
                name="Acme ECM",
                protocol_id="mock.proto",
            ),
            DiagnosticTargetSpec(
                target_id="acme.tcm",
                name="Acme TCM",
                protocol_id="mock.proto",
            ),
        )

    def dtc_descriptions(self) -> Mapping[str, str]:
        return {
            "P1000": "Flat Generic Manufacturer Fault",
            "P1815": "Flat Ambiguous Fault",
        }

    def dtc_descriptions_for_target(self, target_id: str) -> Mapping[str, str]:
        tables = {
            "acme.ecm": {
                "P1815": "Manual Mode Switch Signal Circuit (ECM)",
                "P1217": "Engine Over Temperature",
            },
            "acme.tcm": {
                "P1815": "Manual Mode Switch Open/Short (TCM)",
                "P1705": "Throttle Position Sensor Signal (TCM)",
            },
        }
        return tables.get(target_id.strip().lower(), {})


class _DummyConn(TransportConnection):
    def __init__(self) -> None:
        super().__init__(
            TransportConfig(
                provider_id="mock",
                interface="virtual",
                channel="vcan0",
                bitrate=500_000,
                listen_only=False,
            )
        )
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del can_id, data, is_extended_id, is_remote_frame, timeout_s

    def recv_frame(self, timeout_s: float = 0.05) -> None:
        del timeout_s


class _DummySession(ProtocolSession):
    protocol_id = "mock.proto"

    def __init__(self, dtcs: list[DtcEntry]) -> None:
        super().__init__(_DummyConn())
        self._open = True
        self._dtcs = dtcs
        self.cleared = False

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(timestamp=0.0, protocol_id=self.protocol_id, values={})

    def read_dtcs(self, *, timeout_s: float = 1.0) -> list[DtcEntry]:
        del timeout_s
        return list(self._dtcs)

    def clear_dtcs(self, *, timeout_s: float = 2.0) -> bool:
        del timeout_s
        self.cleared = True
        return True


def test_target_scoped_dtc_catalog_resolves_cross_module_collision() -> None:
    reg = DiagnosticsRegistry([_MultiModuleDiagExt()])
    assert reg.merged_dtc_descriptions_for_target("acme.ecm")["P1815"].endswith("(ECM)")
    assert reg.merged_dtc_descriptions_for_target("acme.tcm")["P1815"].endswith("(TCM)")
    assert set(reg.all_target_dtc_descriptions()) == {"acme.ecm", "acme.tcm"}

    cat = DtcDescriptionCatalog(providers=reg.providers())
    assert cat.describe("P1815", target_id="acme.ecm") == "Manual Mode Switch Signal Circuit (ECM)"
    assert cat.describe("P1815", target_id="acme.tcm") == "Manual Mode Switch Open/Short (TCM)"
    assert (
        cat.describe("P1815-12", target_id="acme.tcm")
        == "Manual Mode Switch Open/Short (TCM) (FTB 0x12)"
    )
    # Falls back to flat manufacturer map when target has no override.
    assert cat.describe("P1000", target_id="acme.ecm") == "Flat Generic Manufacturer Fault"
    # Explicit target override takes precedence over provider table.
    cat.register_for_target("acme.ecm", "P1815", "Explicit ECM Override")
    assert cat.describe("P1815", target_id="acme.ecm") == "Explicit ECM Override"

    # Merging catalogs preserves both target overrides and provider lookups.
    merged = DtcDescriptionCatalog()
    merged.merge(cat)
    assert merged.describe("P1815", target_id="acme.ecm") == "Explicit ECM Override"
    assert merged.describe("P1815", target_id="acme.tcm") == "Manual Mode Switch Open/Short (TCM)"


def test_diagnostics_provider_for_session_uses_target_id_and_custom_delegate() -> None:
    class _Delegate:
        protocol_id = "mock.delegate"

        def __init__(self) -> None:
            self.read_calls = 0
            self.clear_calls = 0

        def read_dtcs(
            self,
            *,
            include_pending: bool = True,
            include_permanent: bool = False,
            timeout_s: float = 1.0,
        ) -> list[DtcEntry]:
            del include_pending, include_permanent, timeout_s
            self.read_calls += 1
            return [DtcEntry(code="P1815", raw_code=0x1815, status="confirmed")]

        def clear_dtcs(self, *, confirmed: bool = False, timeout_s: float = 2.0) -> bool:
            del confirmed, timeout_s
            self.clear_calls += 1
            return True

    delegate = _Delegate()

    class _ExtWithDelegate(_MultiModuleDiagExt):
        def create_provider(self, session: object) -> _Delegate | None:
            del session
            return delegate

    reg = DiagnosticsRegistry([_ExtWithDelegate()])
    cat = DtcDescriptionCatalog(providers=reg.providers())
    sess = _DummySession([])

    ecm_prov = DiagnosticsProvider.for_session(
        sess,
        catalog=cat,
        target_id="acme.ecm",
        diagnostics_registry=reg,
    )
    tcm_prov = DiagnosticsProvider.for_session(
        sess,
        catalog=cat,
        target_id="acme.tcm",
        diagnostics_registry=reg,
    )
    assert ecm_prov.protocol_id == "mock.delegate"
    ecm_entries = ecm_prov.read_dtcs()
    tcm_entries = tcm_prov.read_dtcs()
    assert delegate.read_calls == 2
    assert ecm_entries[0].description == "Manual Mode Switch Signal Circuit (ECM)"
    assert tcm_entries[0].description == "Manual Mode Switch Open/Short (TCM)"
    assert ecm_prov.clear_dtcs(confirmed=True) is True
    assert delegate.clear_calls == 1


def test_bitwise_switch_matches_query_indexes_bit_names() -> None:
    tbl = TableDef(
        id="dtc_grp_06",
        name="DTC Monitor Enable +0x06",
        category="Diagnostics / DTC",
        type="BitwiseSwitch",
        address=0x186CE,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        description="DTC group 0x06",
        bits=(
            BitDef(name="P0420 - Catalyst System Efficiency Bank 1", position=6),
            BitDef(name="P0300 - Random Misfire Detected", position=7),
        ),
    )
    assert tbl.matches_query("catalyst") is True
    assert tbl.matches_query("P0300") is True
    assert tbl.matches_query("0x06") is True
    assert tbl.matches_query("knock sensor") is False


def test_sdk_freeze_frame_exports_and_nrc23_reason() -> None:
    from nulz_studio_sdk import DiagnosticsProviderProtocol
    from nulz_studio_sdk import FreezeFrameField as SdkFreezeFrameField
    from nulz_studio_sdk import FreezeFrameSnapshot as SdkFreezeFrameSnapshot

    from nulz.diagnostics import (
        FreezeFrameField,
        FreezeFrameSnapshot,
        format_diagnostic_error,
    )
    from nulz.protocols.base import NegativeResponseError

    assert SdkFreezeFrameField is FreezeFrameField
    assert SdkFreezeFrameSnapshot is FreezeFrameSnapshot

    class _MinimalProvider:
        protocol_id = "mock.min"

        def read_dtcs(
            self,
            *,
            include_pending: bool = True,
            include_permanent: bool = False,
            timeout_s: float = 1.0,
        ) -> list[DtcEntry]:
            del include_pending, include_permanent, timeout_s
            return []

        def clear_dtcs(self, *, confirmed: bool = False, timeout_s: float = 2.0) -> bool:
            del confirmed, timeout_s
            return True

    assert isinstance(_MinimalProvider(), DiagnosticsProviderProtocol)

    class _FfProvider(_MinimalProvider):
        def read_freeze_frame(
            self,
            *,
            dtc_entry: DtcEntry | None = None,
            frame_number: int | None = None,
            timeout_s: float = 1.0,
        ) -> SdkFreezeFrameSnapshot:
            del dtc_entry, frame_number, timeout_s
            return SdkFreezeFrameSnapshot(
                protocol_id="mock.min",
                dtc_code="P0300",
                fields=(SdkFreezeFrameField("RPM", 1200.0, "rpm"),),
            )

    sess = _DummySession([])
    prov = DiagnosticsProvider(sess, delegate=_FfProvider())
    snap = prov.read_freeze_frame()
    assert isinstance(snap, SdkFreezeFrameSnapshot)
    assert snap.dtc_code == "P0300" and snap.fields[0].value == 1200.0

    user_msg, _tech = format_diagnostic_error(
        NegativeResponseError(0x32, 0x23), action="stop routine"
    )
    assert "not complete" in user_msg.lower()
