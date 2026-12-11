"""MLVLG recording for decoded VQ CAN telemetry snapshots."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import tempfile

from tools.logs import mlvlg
from tools.logs import can_telemetry
from tools.can_dashboard import model as dashboard_model
from tools.can_dashboard import stock
import json


DEFAULT_SCHEMA = can_telemetry.DEFAULT_SCHEMA
MAX_GAP_SECONDS = 0.3
SYNC_RECORD_INTERVAL = 500
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class FieldBinding:
    spec: mlvlg.FieldSpec
    source: str
    source_kind: str = "raw"


@dataclass(frozen=True)
class RecordingSummary:
    output: Path
    output_existed: bool
    fields: int
    event_records: int
    bridge_records: int
    record_length: int
    output_size: int
    marker_records: int = 0

    @property
    def records(self) -> int:
        return self.event_records + self.bridge_records


@dataclass(frozen=True)
class RecoverySummary:
    source: Path
    output: Path
    validation: mlvlg.ValidationSummary
    excluded_bytes: int
    tail_error: str | None


def _publish_recording(temporary: Path, output: Path, *, force: bool = False) -> None:
    if force:
        os.replace(temporary, output)
    else:
        os.link(temporary, output)
        temporary.unlink()


def recover_recording(source: Path, output: Path) -> RecoverySummary:
    """Copy and validate the retained record prefix without changing its source."""
    source, output = Path(source), Path(output)
    if output.exists():
        raise FileExistsError(f"output already exists: {output}")
    prefix = mlvlg.scan_mlg_prefix(source)
    source_size = source.stat().st_size
    if source_size < prefix.valid_bytes:
        raise mlvlg.MlvlgError("recording became shorter after prefix validation")
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{output.name}.recovery.", suffix=".tmp", dir=output.parent
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as destination, source.open("rb") as original:
            remaining = prefix.valid_bytes
            while remaining:
                chunk = original.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise mlvlg.MlvlgError("recording became shorter during recovery")
                if destination.write(chunk) != len(chunk):
                    raise OSError("short recording recovery write")
                remaining -= len(chunk)
            destination.flush()
            os.fsync(destination.fileno())
        validation = mlvlg.validate_mlg(temporary)
        if validation != prefix.validation:
            raise mlvlg.MlvlgError("copied recording prefix differs from its validation")
        _publish_recording(temporary, output)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as error:
            LOG.warning("incomplete recovery copy retained at %s: %s", temporary, error)
        raise
    return RecoverySummary(
        source=source, output=output, validation=validation,
        excluded_bytes=source_size-prefix.valid_bytes, tail_error=prefix.tail_error,
    )


def current_channel_name(name: str) -> str:
    """Return the name of a recorded channel without candidate marks.

    A channel keeps its identity when its transform gains or loses the
    candidate marker.
    """

    return name.replace("*", "").strip()


def mlg_scaling(calibration) -> tuple[float, float]:
    """Return the MLVLG scale and transform of one field calibration.

    MegaLogViewer evaluates ``(raw + transform) * scale``, so the transform is
    expressed in raw counts rather than in engineering units. A field without
    a calibration records its raw value.
    """

    if calibration is None:
        return 1.0, 0.0
    return calibration.factor, calibration.offset / calibration.factor


def _field_binding(field, calibration) -> FieldBinding:
    """The MLVLG channel of one telemetry field.

    The name, digits, and category are the presentation of the field in the
    schema, the units are its display unit, and the scale and transform are
    the calibration the dashboard itself applies, so a recorded channel
    cannot drift away from the live value. An asterisk in the units marks a
    candidate conversion, exactly as the dashboard marks it.
    """

    dashboard = field.get("dashboard", {})
    scale, transform = mlg_scaling(calibration)
    return FieldBinding(
        spec=mlvlg.FieldSpec(
            name=dashboard.get("label", field["name"]),
            units=can_telemetry.display_unit(field),
            category=dashboard.get("group", "Telemetry"),
            field_type=mlvlg.MLG_F32,
            display_style=mlvlg.MLG_FLOAT,
            scale=scale,
            transform=transform,
            digits=dashboard.get("digits", 0),
        ),
        source=field["name"],
    )


def watch_sidecar_path(mlg_path: Path) -> Path:
    """Return the companion Dynamic Watch manifest path for an MLG recording."""
    path = Path(mlg_path)
    return path.with_suffix(path.suffix + ".watch.json")


def load_watch_sidecar(path: Path) -> can_telemetry.WatchSession | None:
    """Load an optional Dynamic Watch sidecar manifest alongside an MLG or TRC."""
    sidecar = watch_sidecar_path(path)
    if not sidecar.exists():
        return None
    raw = json.loads(sidecar.read_text(encoding="utf-8"))
    return can_telemetry.WatchSession.from_dict(raw)


def _watch_slot_binding(slot, calibration=None) -> FieldBinding:
    scale, transform = mlg_scaling(calibration)
    return FieldBinding(
        spec=mlvlg.FieldSpec(
            name=slot.label or slot.name,
            units=slot.unit,
            category=slot.group or "Dynamic Watch",
            field_type=mlvlg.MLG_F32,
            display_style=mlvlg.MLG_FLOAT,
            scale=scale,
            transform=transform,
            digits=slot.digits,
        ),
        source=f"watch:{slot.name}",
        source_kind="watch",
    )


def build_bindings(
    schema_path: Path = DEFAULT_SCHEMA,
    *,
    watch_session: can_telemetry.WatchSession | None = None,
    external_channels: tuple = (),
    protocol_channels: tuple = (),
) -> tuple[FieldBinding, ...]:
    schema = can_telemetry.load_schema(schema_path)
    calibrations = can_telemetry.calibrations(schema)

    bindings = [
        FieldBinding(
            mlvlg.FieldSpec(
                "Date",
                "sec",
                "Time",
                mlvlg.MLG_U32,
                mlvlg.MLG_DATE,
                digits=0,
            ),
            "date",
            "synthetic",
        ),
        FieldBinding(
            mlvlg.FieldSpec(
                "Elapsed", "s", "Time", mlvlg.MLG_F32, digits=4
            ),
            "elapsed",
            "synthetic",
        ),
        FieldBinding(
            mlvlg.FieldSpec(
                "Schema verified",
                "",
                "Transport",
                mlvlg.MLG_F32,
                mlvlg.MLG_ON_OFF,
                digits=0,
            ),
            "schema_verified",
            "attribute",
        ),
    ]
    bindings.extend(
        _field_binding(field, calibrations.get(field["name"]))
        for field in can_telemetry.schema_fields(schema)
    )
    bindings.extend(
        FieldBinding(
            mlvlg.FieldSpec(label, unit, category, mlvlg.MLG_F32, digits=digits),
            key,
            "attribute",
        )
        for key, label, unit, digits, category in dashboard_model.DERIVED_SPECS
    )
    bindings.extend(
        (
            FieldBinding(
                mlvlg.FieldSpec(
                    "High-detonation surface selected",
                    "",
                    "Knock",
                    mlvlg.MLG_F32,
                    mlvlg.MLG_ON_OFF,
                    digits=0,
                ),
                "high_detonation_selected",
                "attribute",
            ),
            FieldBinding(
                mlvlg.FieldSpec(
                    "Stock CAN RPM", "rpm", "Context", mlvlg.MLG_F32, digits=0
                ),
                "stock_rpm",
                "attribute",
            ),
            FieldBinding(
                mlvlg.FieldSpec(
                    "Vehicle speed",
                    "km/h",
                    "Context",
                    mlvlg.MLG_F32,
                    digits=2,
                ),
                "vehicle_speed_kmh",
                "attribute",
            ),
            FieldBinding(
                mlvlg.FieldSpec(
                    "Selector code", "raw", "Context", mlvlg.MLG_F32, digits=0
                ),
                "gear_raw",
                "attribute",
            ),
            FieldBinding(
                mlvlg.FieldSpec(
                    "Gear", "gear", "Context", mlvlg.MLG_F32, digits=0
                ),
                "tcm_gear",
                "attribute",
            ),
            FieldBinding(
                mlvlg.FieldSpec(
                    "ASCD input code", "raw", "Context", mlvlg.MLG_F32, digits=0
                ),
                "ascd_button_raw",
                "attribute",
            ),
            FieldBinding(
                mlvlg.FieldSpec(
                    "Dashboard state code",
                    "raw",
                    "Context",
                    mlvlg.MLG_F32,
                    digits=0,
                ),
                "dashboard_state_raw",
                "attribute",
            ),
        )
    )
    bindings.extend(
        FieldBinding(
            mlvlg.FieldSpec(
                field.label, field.unit, field.category, mlvlg.MLG_F32, digits=field.digits
            ),
            field.key,
            "attribute",
        )
        for field in stock.FIELDS
    )
    if watch_session is not None:
        watch_cals = can_telemetry.watch_calibrations(watch_session)
        bindings.extend(
            _watch_slot_binding(slot, watch_cals.get(slot.name))
            for slot in watch_session.slots
        )
    seen_ext_names: set[str] = {b.spec.name for b in bindings}
    seen_ext_keys: set[str] = set()
    for ch in external_channels:
        ext_key = str(ch.key).strip()
        if not ext_key or ext_key in seen_ext_keys:
            continue
        seen_ext_keys.add(ext_key)

        def _fit_mlg(text: str, max_bytes: int) -> str:
            ascii_val = mlvlg._ascii_text(str(text or ""))
            if len(ascii_val) <= max_bytes:
                return ascii_val
            return ascii_val[:max_bytes].rstrip()

        base_name = _fit_mlg(ch.label or ext_key, mlvlg.MLG_FIELD_NAME_SIZE - 1) or _fit_mlg(
            ext_key, mlvlg.MLG_FIELD_NAME_SIZE - 1
        )
        name = base_name
        suffix = 2
        while name in seen_ext_names:
            tag = f" {suffix}"
            name = _fit_mlg(base_name, mlvlg.MLG_FIELD_NAME_SIZE - 1 - len(tag)) + tag
            suffix += 1
        seen_ext_names.add(name)
        unit = _fit_mlg(ch.unit or "", mlvlg.MLG_FIELD_UNITS_SIZE - 1)
        group = _fit_mlg(ch.group or "External Sensors", mlvlg.MLG_FIELD_CATEGORY_SIZE - 1) or "External"
        bindings.append(
            FieldBinding(
                mlvlg.FieldSpec(
                    name,
                    unit,
                    group,
                    mlvlg.MLG_F32,
                    digits=int(ch.digits),
                ),
                ext_key,
                "external",
            )
        )
    seen_proto_keys: set[str] = set()
    for ch in protocol_channels:
        p_key = str(getattr(ch, "key", "")).strip()
        if not p_key or p_key in seen_proto_keys:
            continue
        seen_proto_keys.add(p_key)

        def _fit_proto(text: str, max_bytes: int) -> str:
            ascii_val = mlvlg._ascii_text(str(text or ""))
            if len(ascii_val) <= max_bytes:
                return ascii_val
            return ascii_val[:max_bytes].rstrip()

        base_name = _fit_proto(getattr(ch, "label", "") or p_key, mlvlg.MLG_FIELD_NAME_SIZE - 1) or _fit_proto(
            p_key, mlvlg.MLG_FIELD_NAME_SIZE - 1
        )
        name = base_name
        suffix = 2
        while name in seen_ext_names:
            tag = f" {suffix}"
            name = _fit_proto(base_name, mlvlg.MLG_FIELD_NAME_SIZE - 1 - len(tag)) + tag
            suffix += 1
        seen_ext_names.add(name)
        unit = _fit_proto(getattr(ch, "unit", "") or "", mlvlg.MLG_FIELD_UNITS_SIZE - 1)
        group = _fit_proto(getattr(ch, "group", "") or "Diagnostics", mlvlg.MLG_FIELD_CATEGORY_SIZE - 1) or "Diagnostics"
        bindings.append(
            FieldBinding(
                mlvlg.FieldSpec(
                    name,
                    unit,
                    group,
                    mlvlg.MLG_F32,
                    digits=int(getattr(ch, "digits", 2)),
                ),
                p_key,
                "external" if p_key.startswith("ext:") else "protocol",
            )
        )
    return tuple(bindings)


def capture_row_values(
    bindings: tuple[FieldBinding, ...],
    start_epoch: float,
    model,
    elapsed: float,
) -> tuple[int | float, ...]:
    """Sample an immutable MLG row from the current model on the caller thread."""
    values = []
    for binding in bindings:
        if binding.source_kind == "synthetic":
            if binding.source == "date":
                value = math.floor(start_epoch + elapsed + 1e-9)
            elif binding.source == "elapsed":
                value = elapsed
            else:
                raise AssertionError(binding.source)
        elif binding.source_kind == "attribute":
            value = getattr(model, binding.source, None)
            if value is None:
                value = math.nan
        elif binding.source_kind == "watch":
            value = model.watch_raw.get(
                binding.source.removeprefix("watch:"), math.nan
            )
        elif binding.source_kind == "external":
            ext_vals = getattr(model, "external_values", None)
            value = ext_vals.get(binding.source, math.nan) if ext_vals is not None else math.nan
        elif binding.source_kind == "protocol":
            proto_vals = getattr(model, "protocol_values", None)
            value = proto_vals.get(binding.source, math.nan) if proto_vals is not None else math.nan
        else:
            value = model.raw.get(binding.source, math.nan)
        values.append(value)
    return tuple(values)


class TelemetryMlgRecorder:
    """Write atomic MLVLG files from complete dashboard snapshots."""

    def __init__(
        self,
        output: Path,
        start_epoch: float,
        *,
        force: bool = False,
        schema_path: Path = DEFAULT_SCHEMA,
        watch_session: can_telemetry.WatchSession | None = None,
        external_channels: tuple = (),
        protocol_channels: tuple = (),
    ):
        if not math.isfinite(start_epoch) or start_epoch < 0:
            raise ValueError(f"invalid recording start time: {start_epoch!r}")
        self.output = Path(output)
        self.start_epoch = float(start_epoch)
        self.force = force
        self.watch_session = watch_session
        self.external_channels = tuple(external_channels)
        self.protocol_channels = tuple(protocol_channels)
        self.bindings = build_bindings(
            schema_path,
            watch_session=watch_session,
            external_channels=self.external_channels,
            protocol_channels=self.protocol_channels,
        )
        self.fields = tuple(binding.spec for binding in self.bindings)
        self.output_existed = self.output.exists()
        if self.output_existed and not force:
            raise FileExistsError(f"output already exists: {self.output}")
        self.output.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.output.name}.",
            suffix=".tmp",
            dir=self.output.parent,
        )
        self.temporary = Path(temporary_name)
        stream = os.fdopen(descriptor, "wb")
        try:
            writer = mlvlg.StreamWriter(
                stream,
                self.fields,
                math.floor(self.start_epoch),
            )
        except Exception:
            stream.close()
            self.temporary.unlink(missing_ok=True)
            raise
        self._stream = stream
        self._writer = writer
        self.event_records = 0
        self.bridge_records = 0
        self.marker_records = 0
        self._last_elapsed: float | None = None
        self._last_values: tuple[int | float, ...] | None = None
        self._closed = False
        self.retained_path: Path | None = self.temporary
        self.close_error: OSError | None = None

    def _values(self, model, elapsed: float) -> tuple[int | float, ...]:
        return capture_row_values(self.bindings, self.start_epoch, model, elapsed)

    def _bridge_values(self, elapsed: float) -> tuple[int | float, ...]:
        if self._last_values is None:
            raise AssertionError("bridge requested before the first event")
        values = list(self._last_values)
        values[0] = math.floor(self.start_epoch + elapsed + 1e-9)
        values[1] = elapsed
        return tuple(values)

    def append(self, model, elapsed: float) -> None:
        self.append_values(self._values(model, elapsed), elapsed)

    def append_marker(self, message: str, elapsed: float) -> None:
        if self._closed:
            raise ValueError("recording is already closed")
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError(f"invalid marker elapsed time: {elapsed!r}")
        effective = elapsed
        if self._last_elapsed is not None and effective < self._last_elapsed:
            effective = self._last_elapsed
        try:
            if self._last_elapsed is not None and self._last_values is not None:
                bridge_elapsed = self._last_elapsed + MAX_GAP_SECONDS
                while bridge_elapsed < effective - 1e-12:
                    self._writer.write(
                        self._bridge_values(bridge_elapsed), bridge_elapsed
                    )
                    self.bridge_records += 1
                    bridge_elapsed += MAX_GAP_SECONDS
            self._writer.write_marker(message, effective)
            self.marker_records += 1
            self._last_elapsed = effective
            self._stream.flush()
        except (OSError, ValueError):
            self.abort()
            raise

    def append_values(
        self,
        values: tuple[int | float, ...],
        elapsed: float,
    ) -> None:
        if self._closed:
            raise ValueError("recording is already closed")
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError(f"invalid recording elapsed time: {elapsed!r}")
        if self._last_elapsed is not None and elapsed < self._last_elapsed:
            raise ValueError(
                f"recording time decreased from {self._last_elapsed} to {elapsed}"
            )
        try:
            self._append_values(values, elapsed)
        except (OSError, ValueError):
            self.abort()
            raise

    def _append_values(
        self,
        values: tuple[int | float, ...],
        elapsed: float,
    ) -> None:
        if self._last_elapsed is not None and self._last_values is not None:
            bridge_elapsed = self._last_elapsed + MAX_GAP_SECONDS
            while bridge_elapsed < elapsed - 1e-12:
                self._writer.write(
                    self._bridge_values(bridge_elapsed), bridge_elapsed
                )
                self.bridge_records += 1
                bridge_elapsed += MAX_GAP_SECONDS

        self._writer.write(values, elapsed)
        self.event_records += 1
        self._last_elapsed = elapsed
        self._last_values = values
        if self._writer.data_records % SYNC_RECORD_INTERVAL == 0:
            self._stream.flush()
            os.fsync(self._stream.fileno())

    def close(self) -> RecordingSummary:
        if self._closed:
            raise ValueError("recording is already closed")
        self._closed = True
        try:
            self._stream.flush()
            os.fsync(self._stream.fileno())
            self._stream.close()
        except OSError:
            self.abort()
            raise

        if self.event_records == 0:
            self.temporary.unlink(missing_ok=True)
            self.retained_path = None
            return RecordingSummary(
                output=self.output,
                output_existed=self.output_existed,
                fields=len(self.fields),
                event_records=0,
                bridge_records=0,
                record_length=self._writer.record_length,
                output_size=(
                    self.output.stat().st_size
                    if self.output.exists()
                    else 0
                ),
                marker_records=0,
            )

        try:
            validation = mlvlg.validate_mlg(self.temporary)
            if validation.fields != len(self.fields):
                raise mlvlg.MlvlgError(
                    "validated MLVLG field count differs from the writer"
                )
            if validation.record_length != self._writer.record_length:
                raise mlvlg.MlvlgError(
                    "validated MLVLG record length differs from the writer"
                )
            if validation.data_records != self._writer.data_records:
                raise mlvlg.MlvlgError(
                    "validated MLVLG record count differs from the writer"
                )
            if validation.marker_records != self._writer.marker_records:
                raise mlvlg.MlvlgError(
                    "validated MLVLG marker count differs from the writer"
                )
            _publish_recording(self.temporary, self.output, force=self.force)
            self.retained_path = self.output.absolute()
            if self.watch_session is not None:
                sidecar = watch_sidecar_path(self.output)
                sidecar.write_text(
                    json.dumps(self.watch_session.to_dict(), indent=2) + "\n",
                    encoding="utf-8",
                )
        except Exception:
            self.abort()
            raise

        return RecordingSummary(
            output=self.output,
            output_existed=self.output_existed,
            fields=len(self.fields),
            event_records=self.event_records,
            bridge_records=self.bridge_records,
            record_length=self._writer.record_length,
            output_size=self.output.stat().st_size,
            marker_records=self.marker_records,
        )

    def abort(self) -> Path | None:
        """Stop writing and retain the file, including any incomplete tail."""
        self._closed = True
        try:
            self._stream.close()
        except OSError as error:
            self.close_error = error
        return self.retained_path
