"""VQ HR CAN Telemetry v3 ProtocolProvider (Multi-ID 0x6F0..0x6F8, Dynamic Watch 0x6F9, 0x6FF control)."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Mapping, Sequence

from tools.can_dashboard.plugins.vq_hr.data_pack import VqDataPack, discover_default_data_pack
from tools.can_dashboard.protocols.base import (
    EcuInfo,
    ProtocolCapabilities,
    ProtocolError,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
)
from tools.can_dashboard.transport.base import TransportConnection

VQ_TELEMETRY_V3_PROTOCOL_ID = "vq-telemetry-v3"
VQ_DEFAULT_CAN_ID = 0x6F0
VQ_DYNAMIC_WATCH_OFFSET = 9
VQ_CONTROL_OFFSET = 0x0F
VQ_STOCK_CAN_IDS: tuple[int, ...] = (
    0x002,
    0x160,
    0x180,
    0x182,
    0x1F9,
    0x239,
    0x284,
    0x285,
    0x2DE,
    0x512,
    0x551,
)


class VqTelemetryV3Session(ProtocolSession):
    """ProtocolSession binding a CAN transport to the VQ HR v3 telemetry model."""

    protocol_id = VQ_TELEMETRY_V3_PROTOCOL_ID

    def __init__(
        self,
        connection: TransportConnection,
        *,
        can_id: int = VQ_DEFAULT_CAN_ID,
        tick_divisor: int = 1,
        data_pack: VqDataPack | None = None,
        parameters: tuple[ProtocolParameter, ...] = (),
    ) -> None:
        super().__init__(connection)
        self.can_id = int(can_id)
        self.tick_divisor = int(tick_divisor)
        self.data_pack = data_pack or discover_default_data_pack()
        self._parameters = parameters
        self._model: Any = None
        if self.data_pack.has_telemetry_schema:
            from tools.can_dashboard.model import DashboardModel

            self._model = DashboardModel(
                self.can_id,
                self.tick_divisor,
                self.data_pack.schema_path,
            )

    @property
    def model(self) -> Any:
        return self._model

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return self._parameters

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        """Probe ECU calibration/ROM identity via OBD 09 04 -> Nissan 0x10 0xC0 / 0x21 0x10."""
        from tools.can_dashboard.sources import (
            CALIBRATION_FLOW_CONTROL,
            CALIBRATION_REQUEST,
            CALIBRATION_REQUEST_ID,
            CALIBRATION_RESPONSE_ID,
            CalibrationProbe,
            _FallbackToNextProbe,
        )

        probe = CalibrationProbe()
        req = CALIBRATION_REQUEST
        step_timeout = min(0.15, max(0.01, float(timeout_s) / 8.0))
        for _attempt in range(4):
            try:
                self.connection.send_can(CALIBRATION_REQUEST_ID, req)
            except Exception as exc:
                raise ProtocolError(f"failed to send ECU identity probe: {exc}") from exc
            for _step in range(12):
                frame = self.connection.recv_can(timeout=step_timeout)
                if frame is None:
                    break
                if frame.arbitration_id != CALIBRATION_RESPONSE_ID:
                    continue
                try:
                    need_fc, ids = probe.receive(bytes(frame.data))
                except _FallbackToNextProbe as fb:
                    req = probe.next_request(target_mode=fb.target_mode)
                    break
                except ValueError as exc:
                    raise ProtocolError(str(exc)) from exc
                if need_fc:
                    self.connection.send_can(CALIBRATION_REQUEST_ID, CALIBRATION_FLOW_CONTROL)
                if ids:
                    return EcuInfo(
                        protocol_id=VQ_TELEMETRY_V3_PROTOCOL_ID,
                        cal_id=ids[0],
                        ecu_id=ids[0],
                        extra={"calibration_ids": ",".join(ids)},
                    )
            else:
                break
        return EcuInfo(protocol_id=VQ_TELEMETRY_V3_PROTOCOL_ID)

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        """Drain waiting CAN frames into the v3 decoder and return selected metric values."""
        now = time.monotonic()
        if self._model is None:
            return ProtocolSample(protocol_id=self.protocol_id, timestamp=now, values={})
        first_timeout = min(0.02, max(0.0, float(timeout_s)))
        for idx in range(32):
            frame = self.connection.recv_can(timeout=first_timeout if idx == 0 else 0.0)
            if frame is None:
                break
            self._model.ingest_frame(
                frame.timestamp,
                frame.arbitration_id,
                bytes(frame.data),
                is_extended_id=frame.is_extended_id,
            )
        selected = self.selected_parameters() or tuple(p.key for p in self._parameters)
        values: dict[str, float] = {}
        for key in selected:
            val = self._model.value(key)
            if isinstance(val, (int, float)):
                values[key] = float(val)
        return ProtocolSample(
            protocol_id=self.protocol_id,
            timestamp=now,
            values=values,
            logparam_values=dict(values),
        )


class VqTelemetryV3Protocol(ProtocolProvider):
    """ProtocolProvider for Nissan/Infiniti VQ HR CAN Telemetry v3 + Dynamic Watch."""

    protocol_id = VQ_TELEMETRY_V3_PROTOCOL_ID
    display_name = "VQ HR CAN Telemetry v3 (0x6F0..0x6F9 + Stock CAN)"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        fast_poll=True,
        read_dtc=False,
        clear_dtc=False,
        read_ecu_info=True,
        read_memory=False,
        active_tests=False,
        work_support=False,
        supported_transports=("can",),
    )

    def __init__(self, *, data_pack: VqDataPack | None = None) -> None:
        self._data_pack = data_pack or discover_default_data_pack()
        self._cached_params: tuple[ProtocolParameter, ...] | None = None

    @property
    def data_pack(self) -> VqDataPack:
        return self._data_pack

    def set_data_pack(self, data_pack: VqDataPack) -> None:
        self._data_pack = data_pack
        self._cached_params = None

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
    ) -> VqTelemetryV3Session:
        return VqTelemetryV3Session(
            connection,
            can_id=int(options.get("can_id", VQ_DEFAULT_CAN_ID)),
            tick_divisor=int(options.get("tick_divisor", 1)),
            data_pack=self._data_pack,
            parameters=self.supported_parameters(),
        )

    def supported_parameters(self) -> tuple[ProtocolParameter, ...]:
        if self._cached_params is not None:
            return self._cached_params
        if not self._data_pack.has_telemetry_schema:
            return ()
        from tools.can_dashboard.channels import ChannelCatalog
        from tools.logs import can_telemetry

        schema = can_telemetry.load_schema(self._data_pack.schema_path)
        catalog = ChannelCatalog.from_schema(schema)
        params = tuple(
            ProtocolParameter(
                key=spec.key,
                param_id=spec.key,
                label=spec.label,
                group=spec.group,
                unit=spec.unit,
                digits=spec.digits,
                numeric=spec.numeric,
                description=spec.description,
                logparam=spec.key,
            )
            for spec in catalog
        )
        self._cached_params = params
        return params

    def create_demo_generator(
        self,
        *,
        can_id: int = VQ_DEFAULT_CAN_ID,
        schema_path: Path | None = None,
    ) -> Any:
        from tools.can_dashboard.model import DemoGenerator

        resolved_schema = schema_path or self._data_pack.schema_path
        return DemoGenerator(can_id, schema_path=resolved_schema)

    def control_can_id(self, base_can_id: int = VQ_DEFAULT_CAN_ID) -> int:
        return int(base_can_id) + VQ_CONTROL_OFFSET

    def watch_can_id(self, base_can_id: int = VQ_DEFAULT_CAN_ID) -> int:
        return int(base_can_id) + VQ_DYNAMIC_WATCH_OFFSET

    def stock_can_ids(self) -> tuple[int, ...]:
        return VQ_STOCK_CAN_IDS

    def metadata(self) -> Mapping[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "default_can_id": VQ_DEFAULT_CAN_ID,
            "watch_offset": VQ_DYNAMIC_WATCH_OFFSET,
            "control_offset": VQ_CONTROL_OFFSET,
            "stock_can_ids": VQ_STOCK_CAN_IDS,
            "data_pack_id": self._data_pack.pack_id,
            "data_pack_version": self._data_pack.version,
        }


__all__ = [
    "VQ_CONTROL_OFFSET",
    "VQ_DEFAULT_CAN_ID",
    "VQ_DYNAMIC_WATCH_OFFSET",
    "VQ_STOCK_CAN_IDS",
    "VQ_TELEMETRY_V3_PROTOCOL_ID",
    "VqTelemetryV3Protocol",
    "VqTelemetryV3Session",
]
