"""Built-in opt-in Subaru plugin (SSM2 & Denso) built on Plugin API v1.0."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    DiagnosticsExtensionProvider,
    DiagnosticTargetSpec,
    PluginManifest,
)
from nulz.protocols.ssm import SsmProtocol
from nulz.road_dyno import VehicleDynoProfile, tire_diameter_mm_from_size
from nulz.rom.checksums import (
    Subaru16BitChecksumProvider,
    Subaru32BitDensoChecksumProvider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.plugins.host import PluginContext

SUBARU_PLUGIN_ID = "subaru"
SUBARU_PLUGIN_VERSION = "1.0.0"

SUBARU_WRX_5MT_DYNO_PRESET = VehicleDynoProfile(
    name="Subaru Impreza WRX (EJ255 5MT, 3rd)",
    mass_kg=1540.0,
    cd=0.33,
    frontal_area_m2=2.14,
    crr=0.014,
    gear_ratio=1.366,
    final_drive=3.900,
    tire_diameter_mm=tire_diameter_mm_from_size(235, 45, 17),
    max_rpm=7000.0,
)

SUBARU_DTC_DESCRIPTIONS: Mapping[str, str] = {
    "P0011": "Intake Camshaft Position Timing - Over-Advanced (Bank 1 / AVCS RH)",
    "P0016": "Crankshaft Position - Camshaft Position Correlation (Bank 1 Sensor A)",
    "P0018": "Crankshaft Position - Camshaft Position Correlation (Bank 2 Sensor A)",
    "P0021": "Intake Camshaft Position Timing - Over-Advanced (Bank 2 / AVCS LH)",
    "P0030": "HO2S Heater Control Circuit (Bank 1 Sensor 1)",
    "P0031": "HO2S Heater Control Circuit Low (Bank 1 Sensor 1)",
    "P0032": "HO2S Heater Control Circuit High (Bank 1 Sensor 1)",
    "P0037": "HO2S Heater Control Circuit Low (Bank 1 Sensor 2)",
    "P0038": "HO2S Heater Control Circuit High (Bank 1 Sensor 2)",
    "P0102": "Mass or Volume Air Flow Circuit Low Input",
    "P0103": "Mass or Volume Air Flow Circuit High Input",
    "P0113": "Intake Air Temperature Circuit High Input",
    "P0117": "Engine Coolant Temperature Circuit Low Input",
    "P0118": "Engine Coolant Temperature Circuit High Input",
    "P0131": "Front A/F Sensor Circuit Low Input (Bank 1 Sensor 1)",
    "P0134": "Front A/F Sensor Circuit Slow Response / No Activity",
    "P0171": "System Too Lean (Bank 1)",
    "P0172": "System Too Rich (Bank 1)",
    "P0244": "Turbocharger Wastegate Solenoid A Range/Performance (Overboost)",
    "P0245": "Turbocharger Wastegate Solenoid A Low",
    "P0246": "Turbocharger Wastegate Solenoid A High",
    "P0300": "Random/Multiple Cylinder Misfire Detected",
    "P0301": "Cylinder 1 Misfire Detected",
    "P0302": "Cylinder 2 Misfire Detected",
    "P0303": "Cylinder 3 Misfire Detected",
    "P0304": "Cylinder 4 Misfire Detected",
    "P0327": "Knock Sensor 1 Circuit Low Input",
    "P0328": "Knock Sensor 1 Circuit High Input",
    "P0335": "Crankshaft Position Sensor A Circuit Malfunction",
    "P0340": "Camshaft Position Sensor A Circuit Malfunction (Bank 1)",
    "P0345": "Camshaft Position Sensor A Circuit Malfunction (Bank 2)",
    "P0420": "Catalyst System Efficiency Below Threshold (Bank 1)",
    "P0457": "Evaporative Emission Control System Leak Detected (Fuel Cap Loose/Off)",
    "P0500": "Vehicle Speed Sensor A Malfunction",
    "P0506": "Idle Control System RPM Lower Than Expected",
    "P0507": "Idle Control System RPM Higher Than Expected",
    "P0851": "Neutral Switch Input Circuit Low",
    "P0852": "Neutral Switch Input Circuit High",
    "P1152": "Front O2/A/F Sensor Circuit Range/Performance (Low)",
    "P1153": "Front O2/A/F Sensor Circuit Range/Performance (High)",
    "P1410": "Secondary Air Injection System Switching Valve Stuck Open",
    "P1418": "Secondary Air Injection System Relay Circuit Shorted",
    "P1491": "Positive Crankcase Ventilation (Blow-By) Function Problem",
    "P1518": "Starter Switch Circuit Low Input",
    "P2004": "Intake Manifold Runner Control (TGV) Stuck Open (Bank 1)",
    "P2005": "Intake Manifold Runner Control (TGV) Stuck Open (Bank 2)",
    "P2006": "Intake Manifold Runner Control (TGV) Stuck Closed (Bank 1)",
    "P2007": "Intake Manifold Runner Control (TGV) Stuck Closed (Bank 2)",
    "P2009": "Intake Manifold Runner Control (TGV) Circuit Low (Bank 1)",
    "P2011": "Intake Manifold Runner Control (TGV) Circuit Open (Bank 2)",
    "P2016": "TGV Position Sensor Circuit Low (Bank 1)",
    "P2017": "TGV Position Sensor Circuit High (Bank 1)",
    "P2021": "TGV Position Sensor Circuit Low (Bank 2)",
    "P2022": "TGV Position Sensor Circuit High (Bank 2)",
    "P2096": "Post Catalyst Fuel Trim System Too Lean (Bank 1)",
    "P2097": "Post Catalyst Fuel Trim System Too Rich (Bank 1)",
    "P2432": "Secondary Air Injection System Air Flow/Pressure Sensor Circuit Low",
    "P2433": "Secondary Air Injection System Air Flow/Pressure Sensor Circuit High",
    "P2440": "Secondary Air Injection System Switching Valve Stuck Open (Bank 1)",
    "P2441": "Secondary Air Injection System Switching Valve Stuck Closed (Bank 1)",
    "P2444": "Secondary Air Injection System Pump Stuck On (Bank 1)",
}


SUBARU_SSM_ECU_TARGET = DiagnosticTargetSpec(
    target_id="subaru.ssm.ecu",
    name="Subaru ECU (SSM2)",
    protocol_id="ssm",
    transport_hint="can",
    protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
    supports_clear=True,
    supports_freeze_frame=False,
    supports_live_polling=True,
    description="Subaru Select Monitor 2 (SSM2) ECU live polling and diagnostics",
    order=30,
)


class SubaruDiagnosticsProvider(DiagnosticsExtensionProvider):
    """Contributes Subaru SSM2 / Denso DTC descriptions and diagnostic targets."""

    provider_id = "subaru.diagnostics"
    display_name = "Subaru SSM2 / Denso Diagnostics"

    def diagnostic_targets(self) -> tuple[DiagnosticTargetSpec, ...]:
        return (SUBARU_SSM_ECU_TARGET,)

    def dtc_descriptions(self) -> Mapping[str, str]:
        return SUBARU_DTC_DESCRIPTIONS


class SubaruPlugin:
    """Built-in opt-in Subaru ECU support plugin (SSM2, Denso checksums, DTCs, dyno preset)."""

    manifest = PluginManifest(
        plugin_id=SUBARU_PLUGIN_ID,
        name="Subaru (SSM2 & Denso)",
        version=SUBARU_PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "Subaru Select Monitor 2 (SSM2) CAN/K-Line protocol, 16-bit and "
            "32-bit Denso ROM checksums, Subaru DTC catalog, and vehicle dyno presets."
        ),
        author="nulz",
        capabilities=("protocol", "checksum", "diagnostics", "preset"),
        builtin=True,
        source="builtin",
        default_enabled=False,
        tags=("subaru", "ssm2", "denso"),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_protocol(SsmProtocol())
        ctx.register_checksum(Subaru32BitDensoChecksumProvider())
        ctx.register_checksum(Subaru16BitChecksumProvider())
        ctx.register_diagnostics(SubaruDiagnosticsProvider())
        ctx.register_dyno_preset("subaru_wrx_5mt", SUBARU_WRX_5MT_DYNO_PRESET)


def create_plugin() -> SubaruPlugin:
    """Return a fresh ``SubaruPlugin`` instance."""
    return SubaruPlugin()


__all__ = [
    "SUBARU_DTC_DESCRIPTIONS",
    "SUBARU_PLUGIN_ID",
    "SUBARU_PLUGIN_VERSION",
    "SUBARU_SSM_ECU_TARGET",
    "SUBARU_WRX_5MT_DYNO_PRESET",
    "SubaruDiagnosticsProvider",
    "SubaruPlugin",
    "create_plugin",
]
