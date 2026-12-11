"""Pure live-data model, derived math channels, and v3 demo generator."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from pathlib import Path
import time
from typing import Iterable, Mapping

from tools.can_dashboard.acceleration import AccelerationTimer
from tools.can_dashboard.selected_map import MAP_COUNT, MapTracker
from tools.can_dashboard import stock
from tools.logs import can_telemetry, can_telemetry_schema


TCM_GEAR_ID = 0x174
STOCK_RPM_ID = 0x180
ASCD_BUTTON_ID = 0x239
VEHICLE_SPEED_ID = 0x280
PRND_ID = 0x421
DASHBOARD_STATE_ID = 0x551
DEFAULT_CAN_ID = 0x6F0
DEFAULT_BITRATE = 500_000
BASE_TICK_SECONDS = can_telemetry.TICK_SECONDS
OBSERVED_IDS = (
    *stock.IDS,
    TCM_GEAR_ID,
    STOCK_RPM_ID,
    ASCD_BUTTON_ID,
    VEHICLE_SPEED_ID,
    PRND_ID,
    DASHBOARD_STATE_ID,
)

PRND_CODES = {
    0x08: "P",
    0x10: "R",
    0x18: "N",
    0x20: "D",
    0x28: "DS",
    0x80: "M1",
    0x88: "M2",
    0x90: "M3",
    0x98: "M4",
    0xA0: "M5",
}
TCM_GEARS = range(1, 8)
ASCD_BUTTON_CODES = {
    0x20: "RELEASE",
    0x10: "RES",
    0x08: "SET",
    0x02: "CANCEL",
    0x01: "MAIN",
}
DASHBOARD_STATE_CODES = {
    0x02: "STOCK",
    0x42: "ASCD STATE 4",
    0x52: "ASCD STATE 5",
    0x62: "ASCD STATE 6",
    0x72: "ASCD STATE 7",
}

KNOCK_MARGIN_IDLE = 0x7FFF
KNOCK_MARGIN_FIELDS = (
    "knock_margin_min_ch1_raw",
    "knock_margin_min_ch2_raw",
    "knock_margin_min_ch4_raw",
    "knock_margin_min_ch6_raw",
)
KNOCK_MARGIN_FIELDS_SET = frozenset(KNOCK_MARGIN_FIELDS)
_INJECTION_KEYS = ("injection_0", "injection_1")
_STOCK_FIELD_KEYS = tuple(field.key for field in stock.FIELDS)
HIGH_DETONATION_MASK = 0x40
FUEL_INHIBIT_ALL = 0x3F
STOICH_AFR = 14.7
GRAVITY_M_S2 = 9.80665

CMD_ERROR_LABELS = {
    0: "OK",
    1: "CRC error",
    2: "Unknown opcode",
    3: "Bad argument",
    4: "Bad watch slot",
    5: "Bad watch commit",
}

DERIVED_SPECS = (
    ("injection_average_ms", "Injection pulse avg", "ms", 2, "Injection"),
    ("target_afr", "Target AFR", "AFR", 2, "Air and fuel"),
    ("lambda_error_b1_pct", "Lambda error B1", "%", 1, "Air and fuel"),
    ("lambda_error_b2_pct", "Lambda error B2", "%", 1, "Air and fuel"),
    ("total_fuel_trim_b1_pct", "Total fuel trim B1", "%", 1, "Fuel trims"),
    ("total_fuel_trim_b2_pct", "Total fuel trim B2", "%", 1, "Fuel trims"),
    ("idc_b1_pct", "Injector duty B1", "%", 1, "Injection"),
    ("idc_b2_pct", "Injector duty B2", "%", 1, "Injection"),
    ("rear_wheel_slip_pct", "Rear wheel slip", "%", 1, "Vehicle dynamics"),
    ("longitudinal_g", "Longitudinal G", "g", 3, "Vehicle dynamics"),
)
DERIVED_KEYS = frozenset(spec[0] for spec in DERIVED_SPECS)


def _set_bits(mask):
    return " ".join(str(bit + 1) for bit in range(8) if mask >> bit & 1)


def inhibited_cylinders(mask):
    """Name the cylinders a fuel inhibit mask cuts; bit k is cylinder k + 1."""
    if mask == 0:
        return "none"
    if mask == FUEL_INHIBIT_ALL:
        return "all"
    return f"cyl {_set_bits(mask)}"


def knock_channels(mask):
    """Name the knock channels a latched mask holds; bit c - 1 is channel c."""
    return "none" if mask == 0 else f"ch {_set_bits(mask)}"


def knock_surface_mode(state):
    """Name the ignition surface a knock surface state selects."""
    return "HIGH DETONATION" if state & HIGH_DETONATION_MASK else "HIGH OCTANE"


def format_watch_state(value: int) -> str:
    gen = value & 0x3F
    if gen == 0:
        return "OFF"
    groups = ((value >> 6) & 0x03) + 1
    return f"gen {gen} ({groups} grp)"


def format_cmd_status(value: int) -> str:
    err = value & 0x0F
    rej = (value >> 4) & 0x0F
    name = CMD_ERROR_LABELS.get(err, f"err {err}")
    return f"{name} (rej {rej})" if rej else name


CODE_DISPLAYS = {
    "fuel_inhibit_mask": inhibited_cylinders,
    "knock_channel_mask_latched": knock_channels,
    "knock_surface_state": knock_surface_mode,
    "watch_state": format_watch_state,
    "cmd_status": format_cmd_status,
}


def _spelled(name):
    return name.replace("_", " ")


def _packed_display(field):
    packed = field["field"]
    mask = (1 << (packed["high"] - packed["low"] + 1)) - 1
    bits = tuple((entry["bit"], _spelled(entry["name"])) for entry in field["bits"])
    if "values" in packed:
        names = {entry["value"]: _spelled(entry["name"]) for entry in packed["values"]}

        def value_text(value):
            return names.get(value, f"0x{value:02X}")
    else:
        conversion = packed["conversion"]
        digits = field.get("dashboard", {}).get("digits", 0)
        unit = can_telemetry.DISPLAY_UNITS.get(
            packed.get("unit", ""), packed.get("unit", "")
        )

        def value_text(value):
            number = value * conversion["factor"] + conversion["offset"]
            return f"{number:.{digits}f}" + (f" {unit}" if unit else "")

    return lambda raw: ", ".join((
        value_text(raw >> packed["low"] & mask),
        *(name for bit, name in bits if raw >> bit & 1),
    ))


def field_display(field, calibration=None):
    """Return the function from raw value to display value, or None if shown raw."""
    if field["name"] in CODE_DISPLAYS:
        return CODE_DISPLAYS[field["name"]]
    if calibration is not None:
        return calibration.apply
    if "field" in field:
        return _packed_display(field)
    if "values" in field:
        names = {entry["value"]: _spelled(entry["name"]) for entry in field["values"]}
        return lambda code: names.get(code, f"0x{code:02X}")
    if "bits" in field:
        bits = tuple((entry["bit"], _spelled(entry["name"])) for entry in field["bits"])
        return lambda mask: ", ".join(
            name for bit, name in bits if mask >> bit & 1
        ) or "none"
    return None


@dataclass(frozen=True, slots=True)
class FrameRecord:
    arbitration_id: int
    data: bytes
    timestamp: float | None = None
    received_monotonic: float | None = None
    is_extended_id: bool = False
    is_remote_frame: bool = False
    is_error_frame: bool = False
    dlc: int | None = None
    recording_started: float | None = None
    recording_elapsed: float | None = None


@dataclass(frozen=True)
class SnapshotRecord:
    """One snapshot of a dashboard MLG or CSV recording."""

    timestamp: float
    values: dict
    received_monotonic: float | None = None
    logparam_values: dict | None = None
    decoded: bool = False


FRAME_CLOCK_TOLERANCE_SECONDS = 1.0


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def speed_counts(stock_rpm):
    if not _finite(stock_rpm):
        return None
    return int(round(stock_rpm * 8)) // 25


RPM_PER_COUNT = 12.5


def rpm_counts(stock_rpm):
    counts = speed_counts(stock_rpm)
    return None if counts is None else counts >> 2


class FrameClock:
    """Elapsed seconds of one source session, measured on the frame clock."""

    def __init__(self, started: float):
        self.started = started
        self.source_clock = False
        self._source_time = None
        self._host_time = None
        self._elapsed = 0.0

    def elapsed(self, frame, fallback: float):
        host_time = (
            frame.received_monotonic
            if _finite(frame.received_monotonic)
            else fallback
        )
        if not _finite(self.started) or not _finite(host_time):
            return None
        if host_time < self.started:
            return None
        source_time = (
            frame.timestamp
            if _finite(frame.timestamp) and frame.timestamp >= 0.0
            else None
        )
        if (
            self._host_time is not None
            and self.source_clock
            and self._source_time is not None
            and self._source_time > 0.0
            and source_time == 0.0
            and getattr(frame, "is_error_frame", False)
        ):
            host_step = max(host_time - self._host_time, 0.0)
            self._host_time = host_time
            self._elapsed += host_step
            return self._elapsed
        if self._host_time is None:
            self.source_clock = source_time is not None
            self._source_time = source_time
            self._host_time = host_time
            self._elapsed = host_time - self.started
            return self._elapsed
        host_step = max(host_time - self._host_time, 0.0)
        source_step = (
            source_time - self._source_time
            if self.source_clock
            and source_time is not None
            and self._source_time is not None
            else None
        )
        if source_step is None:
            step = host_step
        elif 0.0 <= source_step <= host_step + FRAME_CLOCK_TOLERANCE_SECONDS:
            step = source_step
        elif -0.005 <= source_step < 0.0:
            step = 0.0
            source_time = self._source_time
        else:
            self.source_clock = False
            step = host_step
        self._source_time = source_time
        self._host_time = host_time
        self._elapsed += step
        return self._elapsed


class DriveObserver:
    """Feed the selected-map tracker and the acceleration timer."""

    def __init__(self, can_id=DEFAULT_CAN_ID, timer_ranges=None):
        self.can_id = can_id
        self.map = MapTracker()
        self.acceleration = AccelerationTimer(timer_ranges)

    def clone(self) -> "DriveObserver":
        """Return a fast copy of map tracker and acceleration timers for replay checkpoints."""
        copy_obj = DriveObserver.__new__(DriveObserver)
        copy_obj.can_id = self.can_id
        copy_obj.map = self.map.clone()
        copy_obj.acceleration = self.acceleration.clone()
        return copy_obj

    def frame(self, time, can_id, data):
        self.map.activity(time)
        if can_id == self.can_id and len(data) == 8:
            self.map.tick(time, data[0])
        elif can_id == VEHICLE_SPEED_ID and len(data) >= 6:
            self.acceleration.speed(
                time, int.from_bytes(data[4:6], "big") / 100.0
            )
        elif can_id == ASCD_BUTTON_ID and len(data) >= 4:
            self.map.button(time, data[3])
        elif can_id == DASHBOARD_STATE_ID and len(data) >= 6:
            self.map.dashboard(time, data[5])

    def record(self, time, values):
        self.map.activity(time)
        seq = values.get("seq8")
        if _finite(seq):
            self.map.tick(time, int(seq))
        speed = values.get("vehicle_speed_kmh")
        if _finite(speed):
            self.acceleration.speed(time, speed)
        button = values.get("ascd_button_raw")
        if _finite(button):
            self.map.button(time, int(button))
        dashboard = values.get("dashboard_state_raw")
        if _finite(dashboard):
            self.map.dashboard(time, int(dashboard))


@dataclass(frozen=True)
class LiveStats:
    snapshot_hz: float
    telemetry_frame_hz: float
    completed_groups: int
    missed_snapshots: int
    unexpected_tick_steps: int
    producer_restarts: int
    incomplete_groups: int
    malformed_frames: int
    schema_mismatches: int
    error_frames: int
    last_snapshot_age: float | None


RATE_WINDOW_SECONDS = 2.0


def _trim_window(samples, now, window=RATE_WINDOW_SECONDS):
    while samples and now - samples[0] > window:
        samples.popleft()


def _window_rate(samples, now, window=RATE_WINDOW_SECONDS):
    _trim_window(samples, now, window)
    if len(samples) < 2:
        return 0.0
    elapsed = samples[-1] - samples[0]
    return (len(samples) - 1) / elapsed if elapsed > 0 else 0.0


class DashboardModel:
    """Retain latest Multi-ID core fields, Dynamic Watch slots, stock bus, and derived math."""

    def __init__(
        self,
        can_id=DEFAULT_CAN_ID,
        tick_divisor=1,
        schema_path=can_telemetry.DEFAULT_SCHEMA,
        timer_ranges=None,
        watch_session: can_telemetry.WatchSession | None = None,
    ):
        if type(tick_divisor) is not int or not 1 <= tick_divisor <= 0xFF:
            raise ValueError("tick_divisor must be in 1..255")
        self.can_id = can_id
        self.tick_divisor = tick_divisor
        self.schema_path = Path(schema_path)
        self.decoder = can_telemetry.Decoder(
            can_id, self.schema_path, watch_session=watch_session
        )
        self.raw: dict[str, int] = {}
        self.engineering: dict[str, object] = {}
        self.updated_at: dict[str, float] = {}
        self.watch_raw: dict[str, int] = {}
        self.watch_engineering: dict[str, object] = {}
        self.watch_updated_at: dict[str, float] = {}
        self.external_values: dict[str, float] = {}
        self.external_updated_at: dict[str, float] = {}
        self.protocol_values: dict[str, float] = {}
        self.protocol_updated_at: dict[str, float] = {}
        self.logparam_values: dict[str, float] = {}
        self._watch_calibrations: dict[str, can_telemetry.Calibration] = {}
        self._numeric_cache: dict[str, float] | None = None
        self.schema_verified = False
        self.protocol_version: int | None = None
        self.schema_crc16: int | None = None
        self.watch_state: int | None = None
        self.cmd_status: int | None = None
        self.last_tick: int | None = None
        self.last_run: int | None = None
        self.last_snapshot_monotonic: float | None = None
        self.missed_snapshots = 0
        self.unexpected_tick_steps = 0
        self.error_frames = 0
        self.stock_rpm: float | None = None
        self.vehicle_speed_raw: int | None = None
        self.vehicle_speed_kmh: float | None = None
        self.gear = "?"
        self.gear_raw: int | None = None
        self.tcm_gear: int | None = None
        for field in stock.FIELDS:
            setattr(self, field.key, None)
        self.ascd_button = "?"
        self.ascd_button_raw: int | None = None
        self.dashboard_state = "?"
        self.dashboard_state_raw: int | None = None
        self.gps_lat: float | None = None
        self.gps_lon: float | None = None
        self.gps_status = "not observed on primary CAN"
        self.longitudinal_g: float | None = None
        self._last_speed_sample: tuple[float, float] | None = None
        self.drive = DriveObserver(can_id, timer_ranges=timer_ranges)
        self.clock = None
        self.recorded_groups = 0
        self._recorded_selected_map: int | None = None
        self._record_seq8: int | None = None
        self._record_time: float | None = None
        self._record_run = 0
        self._record_unwrapped: int | None = None

        fields = can_telemetry.schema_fields(self.decoder.schema)
        self._field_names = tuple(field["name"] for field in fields)
        self._csv_meta_keys: frozenset[str] = frozenset(
            set(_STOCK_FIELD_KEYS)
            | {
                "seq8",
                "schema_verified",
                "date",
                "elapsed",
                "stock_rpm",
                "rpm",
                "coolant",
                "coolant_551_c",
                "selected_map",
                "vehicle_speed_kmh",
                "gear_raw",
                "tcm_gear",
                "ascd_button_raw",
                "dashboard_state_raw",
            }
        )
        self._known_stock_or_meta: frozenset[str] = self._csv_meta_keys | frozenset(
            self._field_names
        )
        self._displays: dict[str, tuple[str, object]] = {}
        self._displays_by_raw: dict[str, tuple[str, object]] = {}
        self._raw_keys: dict[str, str] = {}
        for field in fields:
            name = field["name"]
            key = can_telemetry.engineering_key(name)
            display = field_display(field, self.decoder.calibrations.get(name))
            if display is None:
                self._raw_keys[key] = name
            else:
                self._displays[key] = (name, display)
                self._displays_by_raw[name] = (key, display)
        self._snapshot_times = deque()
        self._telemetry_frame_times = deque()
        if watch_session is not None:
            self.set_watch_session(watch_session)

    @property
    def watch_session(self) -> can_telemetry.WatchSession | None:
        return self.decoder.watch_session

    def set_watch_session(self, session: can_telemetry.WatchSession | None) -> None:
        self.decoder.watch_session = session
        self.watch_raw.clear()
        self.watch_engineering.clear()
        self.watch_updated_at.clear()
        self._watch_calibrations.clear()
        if session is not None:
            self._watch_calibrations = can_telemetry.watch_calibrations(session)
        self._numeric_cache = None

    def is_telemetry_id(self, can_id: int) -> bool:
        return self.can_id <= can_id <= self.can_id + self.decoder.watch_offset

    def _update_longitudinal_g(self, event_time: float | None, speed_kmh: float) -> None:
        if event_time is None or not _finite(event_time):
            return
        prev = self._last_speed_sample
        self._last_speed_sample = (event_time, speed_kmh)
        if prev is None:
            return
        dt = event_time - prev[0]
        if not 0.005 <= dt <= 0.5:
            return
        dv_m_s = (speed_kmh - prev[1]) / 3.6
        raw_g = (dv_m_s / dt) / GRAVITY_M_S2
        if abs(raw_g) > 3.0:
            return
        if self.longitudinal_g is None:
            self.longitudinal_g = raw_g
        else:
            self.longitudinal_g = 0.7 * self.longitudinal_g + 0.3 * raw_g

    def process_frame(self, frame, now=None):
        """Consume a source-neutral frame and return a completed snapshot."""
        if not isinstance(frame, FrameRecord):
            raise TypeError("frame must be FrameRecord")
        if now is None:
            now = (
                frame.received_monotonic
                if frame.received_monotonic is not None
                else time.monotonic()
            )
        if frame.is_error_frame:
            self.error_frames += 1
            return None
        if frame.is_extended_id or frame.is_remote_frame:
            return None

        self._numeric_cache = None
        can_id = frame.arbitration_id
        data = frame.data if type(frame.data) is bytes else bytes(frame.data)
        event_time = self._event_time(frame, now)
        if event_time is not None:
            self.drive.frame(event_time, can_id, data)
        is_telem = self.can_id <= can_id <= self.can_id + self.decoder.watch_offset
        if not is_telem:
            self._decode_stock_context_raw(can_id, data, event_time=event_time)
            return None
        self._telemetry_frame_times.append(now)
        _trim_window(self._telemetry_frame_times, now)
        snapshot = self.decoder.feed(
            can_id,
            data,
            frame.timestamp,
        )
        if snapshot is None:
            if self.schema_verified and not self.decoder.schema_verified:
                self._clear_telemetry()
            self.schema_verified = self.decoder.schema_verified
            return None
        self._accept_snapshot(snapshot, now)
        return snapshot

    def process_frame_raw(
        self,
        can_id: int,
        data: bytes,
        timestamp: float,
        is_error: bool,
        now: float,
    ):
        """Fast allocation-free frame ingestion for bulk TRC replay analysis."""
        if is_error:
            self.error_frames += 1
            return None
        self._numeric_cache = None
        self.drive.frame(timestamp, can_id, data)
        if not (self.can_id <= can_id <= self.can_id + self.decoder.watch_offset):
            self._decode_stock_context_raw(can_id, data, event_time=timestamp)
            return None
        self._telemetry_frame_times.append(now)
        _trim_window(self._telemetry_frame_times, now)
        snapshot = self.decoder.feed(can_id, data, timestamp)
        if snapshot is None:
            if self.schema_verified and not self.decoder.schema_verified:
                self._clear_telemetry()
            self.schema_verified = self.decoder.schema_verified
            return None
        self._accept_snapshot(snapshot, now)
        return snapshot

    def process_record(self, record, now=None):
        """Consume one snapshot of a dashboard MLG recording."""
        if not isinstance(record, SnapshotRecord):
            raise TypeError("record must be SnapshotRecord")
        if now is None:
            now = (
                record.received_monotonic
                if record.received_monotonic is not None
                else time.monotonic()
            )
        values = record.values
        self._numeric_cache = None
        self.drive.record(record.timestamp, values)
        self._record_stock_context(values, event_time=record.timestamp)
        # Synchronize canonical RPM / coolant aliases when replaying CSV or protocol-only records.
        if not _finite(values.get("stock_rpm")) and "rpm" in values:
            rpm_val = values["rpm"]
            self.stock_rpm = float(rpm_val) if _finite(rpm_val) else None
        if not _finite(values.get("coolant_551_c")) and "coolant" in values:
            cool_val = values["coolant"]
            self.coolant_551_c = float(cool_val) if _finite(cool_val) else None

        seq = values.get("seq8")
        has_seq = _finite(seq)
        ext_updates: dict[str, float] = {}
        proto_updates: dict[str, float] = {}
        if record.decoded:
            for k, v in values.items():
                if not isinstance(k, str) or isinstance(v, bool):
                    continue
                if k.startswith("ext:"):
                    if _finite(v) or (isinstance(v, float) and math.isnan(v)):
                        ext_updates[k] = float(v)
                elif k not in self._csv_meta_keys:
                    if _finite(v) or (isinstance(v, float) and math.isnan(v)):
                        proto_updates[k] = float(v)
            if ext_updates:
                self.update_external_values(ext_updates, now=now)
            if proto_updates or record.logparam_values:
                self.update_protocol_values(
                    proto_updates,
                    logparam_values=record.logparam_values,
                    now=now,
                )
            self.recorded_groups += 1
            self.last_snapshot_monotonic = now
            self._snapshot_times.append(now)
            _trim_window(self._snapshot_times, now)
            return record

        for k, v in values.items():
            if not isinstance(k, str) or isinstance(v, bool):
                continue
            if k.startswith("ext:"):
                if _finite(v) or (isinstance(v, float) and math.isnan(v)):
                    ext_updates[k] = float(v)
            elif k.startswith(("obd:", "uds:", "ncs:", "ssm:", "csv:", "mlg:")) or (
                not has_seq and k not in self._known_stock_or_meta
            ):
                if _finite(v) or (isinstance(v, float) and math.isnan(v)):
                    proto_updates[k] = float(v)
        if ext_updates:
            self.update_external_values(ext_updates, now=now)
        if proto_updates or record.logparam_values:
            self.update_protocol_values(
                proto_updates,
                logparam_values=record.logparam_values,
                now=now,
            )

        if not has_seq:
            return None
        seq8 = int(seq) & 0xFF
        if self._record_seq8 is None:
            unwrapped = seq8
        else:
            step = can_telemetry.tick_step(
                self._record_seq8,
                seq8,
                can_telemetry.receive_gap(self._record_time, record.timestamp),
            )
            if step is can_telemetry.TickStep.STALE:
                return None
            if step is can_telemetry.TickStep.RESTART:
                self._record_run += 1
                unwrapped = seq8
            else:
                unwrapped = self._record_unwrapped + ((seq8 - self._record_seq8) & 0xFF)
        self._record_seq8 = seq8
        self._record_time = record.timestamp
        self._record_unwrapped = unwrapped
        verified = values.get("schema_verified") == 1
        fields = {}
        for name in self._field_names:
            value = values.get(name)
            if _finite(value):
                fields[name] = int(round(value))
        watch_fields = {}
        if self.watch_session is not None:
            for slot in self.watch_session.slots:
                value = values.get(f"watch:{slot.name}")
                if value is None:
                    value = values.get(slot.name)
                if _finite(value):
                    watch_fields[slot.name] = int(round(value))
        snapshot = can_telemetry.Snapshot(
            seq8=seq8,
            phase=seq8 & 7,
            run=self._record_run,
            unwrapped_tick=unwrapped,
            fields=fields,
            schema_verified=verified,
            timestamp=record.timestamp,
            watch_fields=watch_fields,
        )
        self.recorded_groups += 1
        self._accept_snapshot(snapshot, now)
        return snapshot

    def process_record_columns(
        self,
        timestamp: float,
        index: int,
        *,
        seq_col,
        verified_col,
        speed_col,
        rpm_col,
        gear_col,
        tcm_gear_col,
        ascd_col,
        dash_col,
        stock_cols: tuple[tuple[str, object], ...],
        field_cols: tuple[tuple[str, object], ...],
        watch_cols: tuple[tuple[str, object], ...] = (),
        now: float,
    ):
        """Fast columnar variant of ``process_record`` for bulk MLG analysis."""
        self._numeric_cache = None
        isfinite = math.isfinite
        drive = self.drive
        drive_map = drive.map
        drive_map.activity(timestamp)
        seq = seq_col[index] if seq_col is not None else None
        seq_ok = seq is not None and seq == seq and isfinite(seq)
        if seq_ok:
            drive_map.tick(timestamp, int(seq))
        speed = speed_col[index] if speed_col is not None else None
        speed_ok = speed is not None and speed == speed and isfinite(speed)
        if speed_ok:
            drive.acceleration.speed(timestamp, speed)
            self.vehicle_speed_raw = int(round(speed * 100))
            self.vehicle_speed_kmh = self.vehicle_speed_raw / 100.0
            self._update_longitudinal_g(timestamp, self.vehicle_speed_kmh)
        ascd = ascd_col[index] if ascd_col is not None else None
        if ascd is not None and ascd == ascd and isfinite(ascd):
            ascd_i = int(ascd)
            drive_map.button(timestamp, ascd_i)
            self._set_ascd_button(ascd_i)
        dash = dash_col[index] if dash_col is not None else None
        if dash is not None and dash == dash and isfinite(dash):
            dash_i = int(dash)
            drive_map.dashboard(timestamp, dash_i)
            self._set_dashboard_state(dash_i)

        inst_dict = self.__dict__
        for skey, scol in stock_cols:
            sval = scol[index]
            inst_dict[skey] = sval if (sval == sval and isfinite(sval)) else None
        if rpm_col is not None:
            rpm = rpm_col[index]
            if rpm == rpm and isfinite(rpm):
                self.stock_rpm = rpm
        if gear_col is not None:
            gv = gear_col[index]
            if gv == gv and isfinite(gv):
                self._set_gear(int(gv))
        if tcm_gear_col is not None:
            tg = tcm_gear_col[index]
            if tg == tg and isfinite(tg):
                tgi = int(tg)
                self.tcm_gear = tgi if tgi in TCM_GEARS else None
            else:
                self.tcm_gear = None

        if not seq_ok:
            return None
        seq8 = int(seq) & 0xFF
        if self._record_seq8 is None:
            unwrapped = seq8
        else:
            step = can_telemetry.tick_step(
                self._record_seq8,
                seq8,
                can_telemetry.receive_gap(self._record_time, timestamp),
            )
            if step is can_telemetry.TickStep.STALE:
                return None
            if step is can_telemetry.TickStep.RESTART:
                self._record_run += 1
                unwrapped = seq8
            else:
                unwrapped = self._record_unwrapped + ((seq8 - self._record_seq8) & 0xFF)
        self._record_seq8 = seq8
        self._record_time = timestamp
        self._record_unwrapped = unwrapped
        verified = (verified_col[index] == 1) if verified_col is not None else False
        fields = {}
        for name, col in field_cols:
            val = col[index]
            if val == val and isfinite(val):
                fields[name] = int(round(val))
        watch_fields = {}
        for name, col in watch_cols:
            val = col[index]
            if val == val and isfinite(val):
                watch_fields[name] = int(round(val))
        snapshot = can_telemetry.Snapshot(
            seq8=seq8,
            phase=seq8 & 7,
            run=self._record_run,
            unwrapped_tick=unwrapped,
            fields=fields,
            schema_verified=verified,
            timestamp=timestamp,
            watch_fields=watch_fields,
        )
        self.recorded_groups += 1
        self._accept_snapshot(snapshot, now)
        return snapshot

    def _event_time(self, frame, now):
        if self.clock is not None:
            return self.clock.elapsed(frame, now)
        return frame.timestamp if _finite(frame.timestamp) else now

    def _accept_snapshot(self, snapshot, now):
        if (
            snapshot.run != self.last_run
            or snapshot.schema_verified != self.schema_verified
        ):
            self._clear_telemetry()
        if self.last_run is not None and snapshot.run != self.last_run:
            self.last_tick = None
        self.last_run = snapshot.run
        if self.last_tick is not None:
            delta = snapshot.unwrapped_tick - self.last_tick
            if delta % self.tick_divisor:
                self.unexpected_tick_steps += 1
            if delta > self.tick_divisor:
                self.missed_snapshots += max(0, delta // self.tick_divisor - 1)
        self.last_tick = snapshot.unwrapped_tick
        self.last_snapshot_monotonic = now
        self._snapshot_times.append(now)
        _trim_window(self._snapshot_times, now)
        self.schema_verified = snapshot.schema_verified
        knock_set = KNOCK_MARGIN_FIELDS_SET
        idle = KNOCK_MARGIN_IDLE
        snap_fields = snapshot.fields
        if "protocol_version" in snap_fields:
            self.protocol_version = snap_fields["protocol_version"]
        if "schema_crc16" in snap_fields:
            self.schema_crc16 = snap_fields["schema_crc16"]
        if "watch_state" in snap_fields:
            prev_ws = self.watch_state
            self.watch_state = snap_fields["watch_state"]
            if prev_ws is not None and (prev_ws & 0x3F) != (self.watch_state & 0x3F):
                self.watch_raw.clear()
                self.watch_engineering.clear()
                self.watch_updated_at.clear()
        if "cmd_status" in snap_fields:
            self.cmd_status = snap_fields["cmd_status"]

        raw = self.raw
        updated_at = self.updated_at
        if self.schema_verified:
            eng = self.engineering
            displays_by_raw = self._displays_by_raw
            for name, value in snap_fields.items():
                if name in knock_set and value == idle:
                    continue
                prev = raw.get(name)
                raw[name] = value
                updated_at[name] = now
                entry = displays_by_raw.get(name)
                if entry is not None and (prev != value or entry[0] not in eng):
                    eng[entry[0]] = entry[1](value)
            for name, value in snapshot.watch_fields.items():
                self.watch_raw[name] = value
                self.watch_updated_at[name] = now
                cal = self._watch_calibrations.get(name)
                self.watch_engineering[name] = cal.apply(value) if cal is not None else value
        else:
            for name, value in snap_fields.items():
                if name in knock_set and value == idle:
                    continue
                raw[name] = value
                updated_at[name] = now

    def _clear_telemetry(self):
        self.raw.clear()
        self.engineering.clear()
        self.updated_at.clear()
        self.watch_raw.clear()
        self.watch_engineering.clear()
        self.watch_updated_at.clear()
        self.protocol_version = None
        self.schema_crc16 = None
        self.watch_state = None
        self.cmd_status = None
        self._numeric_cache = None

    @property
    def watch_active_generation(self) -> int | None:
        if not self.schema_verified or self.watch_state is None:
            return None
        return self.watch_state & 0x3F

    @property
    def watch_active_groups(self) -> int:
        gen = self.watch_active_generation
        if not gen or self.watch_state is None:
            return 0
        return ((self.watch_state >> 6) & 0x03) + 1

    @property
    def cmd_last_error(self) -> int | None:
        if not self.schema_verified or self.cmd_status is None:
            return None
        return self.cmd_status & 0x0F

    @property
    def cmd_reject_count(self) -> int | None:
        if not self.schema_verified or self.cmd_status is None:
            return None
        return (self.cmd_status >> 4) & 0x0F

    def _set_gear(self, code):
        self.gear_raw = code
        self.gear = "TRANSITION" if code == 0 else PRND_CODES.get(code, f"0x{code:02X}")

    def _set_tcm_gear(self, code):
        current = code & 0x0F
        self.tcm_gear = current if current in TCM_GEARS else None

    def _set_ascd_button(self, code):
        self.ascd_button_raw = code
        self.ascd_button = ASCD_BUTTON_CODES.get(code, f"0x{code:02X}")

    def _set_dashboard_state(self, code):
        self.dashboard_state_raw = code
        self.dashboard_state = DASHBOARD_STATE_CODES.get(code, f"0x{code:02X}")

    def _decode_stock_context(self, frame, *, event_time=None):
        data = frame.data if type(frame.data) is bytes else bytes(frame.data)
        self._decode_stock_context_raw(frame.arbitration_id, data, event_time=event_time)

    def _decode_stock_context_raw(self, can_id: int, data: bytes, *, event_time=None):
        decoded = stock.decode(can_id, data)
        if decoded:
            inst = self.__dict__
            for key, value in decoded.items():
                inst[key] = value
        if can_id == STOCK_RPM_ID and len(data) >= 2:
            self.stock_rpm = ((data[0] << 8) | data[1]) / 8.0
        elif can_id == TCM_GEAR_ID and len(data) >= 4:
            self._set_tcm_gear(data[3])
        elif can_id == VEHICLE_SPEED_ID and len(data) >= 6:
            self.vehicle_speed_raw = (data[4] << 8) | data[5]
            self.vehicle_speed_kmh = self.vehicle_speed_raw / 100.0
            self._update_longitudinal_g(event_time, self.vehicle_speed_kmh)
        elif can_id == ASCD_BUTTON_ID and len(data) >= 4:
            self._set_ascd_button(data[3])
        elif can_id == PRND_ID and data:
            self._set_gear(data[0])
        elif can_id == DASHBOARD_STATE_ID and len(data) >= 6:
            self._set_dashboard_state(data[5])

    def _record_stock_context(self, values, *, event_time=None):
        for field in stock.FIELDS:
            value = values.get(field.key)
            setattr(self, field.key, value if _finite(value) else None)
        if "stock_rpm" in values:
            rpm = values["stock_rpm"]
            self.stock_rpm = float(rpm) if _finite(rpm) else None
        if "vehicle_speed_kmh" in values:
            speed = values["vehicle_speed_kmh"]
            if _finite(speed):
                self.vehicle_speed_raw = int(round(speed * 100))
                self.vehicle_speed_kmh = self.vehicle_speed_raw / 100.0
                self._update_longitudinal_g(event_time, self.vehicle_speed_kmh)
            else:
                self.vehicle_speed_raw = None
                self.vehicle_speed_kmh = None
                self._last_speed_sample = None
                self.longitudinal_g = None
        for name, label_attr, setter in (
            ("gear_raw", "gear", self._set_gear),
            ("ascd_button_raw", "ascd_button", self._set_ascd_button),
            ("dashboard_state_raw", "dashboard_state", self._set_dashboard_state),
        ):
            if name in values:
                code = values[name]
                if _finite(code):
                    setter(int(code))
                else:
                    setattr(self, name, None)
                    setattr(self, label_attr, "?")
        if "tcm_gear" in values:
            gear = values["tcm_gear"]
            self.tcm_gear = (
                int(gear) if _finite(gear) and int(gear) in TCM_GEARS else None
            )
        if "selected_map" in values:
            raw_map = values["selected_map"]
            self._recorded_selected_map = (
                int(round(raw_map)) if _finite(raw_map) else None
            )

    def stats(self, now=None):
        now = time.monotonic() if now is None else now
        snapshot_hz = _window_rate(self._snapshot_times, now)
        frame_hz = _window_rate(self._telemetry_frame_times, now)
        age = None
        if self.last_snapshot_monotonic is not None:
            age = max(0.0, now - self.last_snapshot_monotonic)
        return LiveStats(
            snapshot_hz=snapshot_hz,
            telemetry_frame_hz=frame_hz,
            completed_groups=(self.decoder.completed_groups + self.recorded_groups),
            missed_snapshots=self.missed_snapshots,
            unexpected_tick_steps=self.unexpected_tick_steps,
            producer_restarts=(self.decoder.producer_restarts + self._record_run),
            incomplete_groups=self.decoder.incomplete_groups,
            malformed_frames=self.decoder.malformed_frames,
            schema_mismatches=self.decoder.schema_mismatches,
            error_frames=self.error_frames,
            last_snapshot_age=age,
        )

    def field_age(self, name, now=None):
        now = time.monotonic() if now is None else now
        updated = self.updated_at.get(name)
        if updated is None:
            updated = self.watch_updated_at.get(name)
        if updated is None:
            updated = self.external_updated_at.get(name)
        if updated is None:
            updated = self.protocol_updated_at.get(name)
        return None if updated is None else max(0.0, now - updated)

    # Derived engineering properties -----------------------------------------

    @property
    def coolant(self) -> float | None:
        return self.coolant_551_c

    @property
    def app_pct(self) -> float | None:
        return self.app_180_pct

    @property
    def injection_average_ms(self) -> float | None:
        if not self.schema_verified:
            return None
        vals = [
            self.engineering[k]
            for k in _INJECTION_KEYS
            if k in self.engineering and _finite(self.engineering[k])
        ]
        return sum(vals) / len(vals) if vals else None

    @property
    def target_afr(self) -> float | None:
        if not self.schema_verified:
            return None
        factor = self.engineering.get("af_state_factor")
        if _finite(factor) and factor > 0.0:
            return STOICH_AFR / float(factor)
        return None

    @property
    def lambda_error_b1_pct(self) -> float | None:
        tgt = self.target_afr
        meas = self.engineering.get("measured_afr_b1") if self.schema_verified else None
        if tgt is None or not _finite(meas) or tgt <= 0.0:
            return None
        return ((float(meas) / tgt) - 1.0) * 100.0

    @property
    def lambda_error_b2_pct(self) -> float | None:
        tgt = self.target_afr
        meas = self.engineering.get("measured_afr_b2") if self.schema_verified else None
        if tgt is None or not _finite(meas) or tgt <= 0.0:
            return None
        return ((float(meas) / tgt) - 1.0) * 100.0

    @property
    def total_fuel_trim_b1_pct(self) -> float | None:
        if not self.schema_verified:
            return None
        stft = self.engineering.get("stft_b1")
        ltft = self.engineering.get("ltft_b1")
        if not (_finite(stft) and _finite(ltft)):
            return None
        return (float(stft) - 100.0) + (float(ltft) - 100.0)

    @property
    def total_fuel_trim_b2_pct(self) -> float | None:
        if not self.schema_verified:
            return None
        stft = self.engineering.get("stft_b2")
        ltft = self.engineering.get("ltft_b2")
        if not (_finite(stft) and _finite(ltft)):
            return None
        return (float(stft) - 100.0) + (float(ltft) - 100.0)

    @property
    def idc_b1_pct(self) -> float | None:
        if not self.schema_verified or not _finite(self.stock_rpm):
            return None
        pw = self.engineering.get("injection_0")
        if not _finite(pw):
            return None
        return float(pw) * float(self.stock_rpm) / 1200.0

    @property
    def idc_b2_pct(self) -> float | None:
        if not self.schema_verified or not _finite(self.stock_rpm):
            return None
        pw = self.engineering.get("injection_1")
        if not _finite(pw):
            return None
        return float(pw) * float(self.stock_rpm) / 1200.0

    @property
    def rear_wheel_slip_pct(self) -> float | None:
        fl = self.wheel_speed_fl_kmh
        fr = self.wheel_speed_fr_kmh
        rl = self.wheel_speed_rl_kmh
        rr = self.wheel_speed_rr_kmh
        if not (_finite(fl) and _finite(fr) and _finite(rl) and _finite(rr)):
            return None
        front = 0.5 * (float(fl) + float(fr))
        if front < 5.0:
            return 0.0
        rear = 0.5 * (float(rl) + float(rr))
        return ((rear - front) / front) * 100.0

    def derived_values(self) -> dict[str, float]:
        out: dict[str, float] = {}
        isfinite = math.isfinite
        if self.schema_verified:
            eng = self.engineering
            inj0 = eng.get("injection_0")
            inj1 = eng.get("injection_1")
            inj0_ok = type(inj0) in (int, float) and isfinite(inj0)
            inj1_ok = type(inj1) in (int, float) and isfinite(inj1)
            if inj0_ok and inj1_ok:
                out["injection_average_ms"] = (float(inj0) + float(inj1)) * 0.5
            elif inj0_ok:
                out["injection_average_ms"] = float(inj0)
            elif inj1_ok:
                out["injection_average_ms"] = float(inj1)

            factor = eng.get("af_state_factor")
            if type(factor) in (int, float) and isfinite(factor) and factor > 0.0:
                tgt = STOICH_AFR / float(factor)
                out["target_afr"] = tgt
                inv_tgt = 1.0 / tgt
                meas1 = eng.get("measured_afr_b1")
                if type(meas1) in (int, float) and isfinite(meas1):
                    out["lambda_error_b1_pct"] = (float(meas1) * inv_tgt - 1.0) * 100.0
                meas2 = eng.get("measured_afr_b2")
                if type(meas2) in (int, float) and isfinite(meas2):
                    out["lambda_error_b2_pct"] = (float(meas2) * inv_tgt - 1.0) * 100.0

            stft1 = eng.get("stft_b1")
            ltft1 = eng.get("ltft_b1")
            if (
                type(stft1) in (int, float)
                and isfinite(stft1)
                and type(ltft1) in (int, float)
                and isfinite(ltft1)
            ):
                out["total_fuel_trim_b1_pct"] = (float(stft1) - 100.0) + (float(ltft1) - 100.0)

            stft2 = eng.get("stft_b2")
            ltft2 = eng.get("ltft_b2")
            if (
                type(stft2) in (int, float)
                and isfinite(stft2)
                and type(ltft2) in (int, float)
                and isfinite(ltft2)
            ):
                out["total_fuel_trim_b2_pct"] = (float(stft2) - 100.0) + (float(ltft2) - 100.0)

            srpm = self.stock_rpm
            if type(srpm) in (int, float) and isfinite(srpm):
                srpm_div = float(srpm) / 1200.0
                if inj0_ok:
                    out["idc_b1_pct"] = float(inj0) * srpm_div
                if inj1_ok:
                    out["idc_b2_pct"] = float(inj1) * srpm_div

        slip = self.rear_wheel_slip_pct
        if slip is not None and isfinite(slip):
            out["rear_wheel_slip_pct"] = float(slip)
        lg = self.longitudinal_g
        if lg is not None and isfinite(lg):
            out["longitudinal_g"] = float(lg)
        return out

    def update_external_values(
        self, values: Mapping[str, float], now: float | None = None
    ) -> bool:
        """Merge finite external sensor readings (or clear keys on NaN) into live model state."""
        ts = time.monotonic() if now is None else float(now)
        changed = False
        for raw_key, raw_val in values.items():
            if isinstance(raw_val, bool):
                continue
            try:
                num = float(raw_val)
            except (TypeError, ValueError):
                continue
            key = str(raw_key).strip()
            if not key:
                continue
            if not key.startswith("ext:"):
                key = f"ext:{key}"
            if math.isnan(num):
                if key in self.external_values:
                    del self.external_values[key]
                    self.external_updated_at[key] = ts
                    changed = True
                continue
            if not math.isfinite(num):
                continue
            self.external_values[key] = num
            self.external_updated_at[key] = ts
            changed = True
        if changed:
            self._numeric_cache = None
        return changed

    def clear_external_values(self, keys: Iterable[str] | None = None) -> bool:
        """Remove stale external sensor values (all or a specific subset of keys)."""
        changed = False
        if keys is None:
            if self.external_values or self.external_updated_at:
                self.external_values.clear()
                self.external_updated_at.clear()
                changed = True
        else:
            for key in keys:
                if key in self.external_values:
                    del self.external_values[key]
                    changed = True
                if key in self.external_updated_at:
                    del self.external_updated_at[key]
                    changed = True
        if changed:
            self._numeric_cache = None
        return changed

    def update_protocol_values(
        self,
        values: Mapping[str, float],
        *,
        logparam_values: Mapping[str, float] | None = None,
        now: float | None = None,
    ) -> bool:
        """Merge finite diagnostic protocol readings (OBD-II / UDS / SSM) into model state."""
        ts = time.monotonic() if now is None else float(now)
        changed = False
        for raw_key, raw_val in values.items():
            if isinstance(raw_val, bool):
                continue
            try:
                num = float(raw_val)
            except (TypeError, ValueError):
                continue
            key = str(raw_key).strip()
            if not key:
                continue
            if math.isnan(num):
                if key in self.protocol_values:
                    del self.protocol_values[key]
                    self.protocol_updated_at[key] = ts
                    changed = True
                continue
            if not math.isfinite(num):
                continue
            self.protocol_values[key] = num
            self.protocol_updated_at[key] = ts
            changed = True
        if logparam_values:
            for lp_key, lp_val in logparam_values.items():
                if isinstance(lp_val, bool):
                    continue
                try:
                    num = float(lp_val)
                except (TypeError, ValueError):
                    continue
                lp = str(lp_key).strip()
                if not lp:
                    continue
                if math.isnan(num):
                    if lp in self.logparam_values:
                        del self.logparam_values[lp]
                        changed = True
                    continue
                if math.isfinite(num):
                    self.logparam_values[lp] = num
                    changed = True
        if changed:
            self._numeric_cache = None
        return changed

    def clear_protocol_values(
        self,
        keys: Iterable[str] | None = None,
        *,
        logparams: Iterable[str] | None = None,
    ) -> bool:
        """Remove stale diagnostic protocol values (all or a specific subset)."""
        changed = False
        if keys is None:
            if self.protocol_values or self.protocol_updated_at or self.logparam_values:
                self.protocol_values.clear()
                self.protocol_updated_at.clear()
                self.logparam_values.clear()
                changed = True
        else:
            for key in keys:
                if key in self.protocol_values:
                    del self.protocol_values[key]
                    changed = True
                if key in self.protocol_updated_at:
                    del self.protocol_updated_at[key]
                    changed = True
            if logparams is not None:
                for lp in logparams:
                    if lp in self.logparam_values:
                        del self.logparam_values[lp]
                        changed = True
        if changed:
            self._numeric_cache = None
        return changed

    def value(self, key, default=None):
        """Return shown value of any metric key (core, watch, derived, or stock)."""
        if key == "coolant":
            return self.coolant_551_c if self.coolant_551_c is not None else default
        if key == "selected_map":
            val = self.selected_map
            if val is not None:
                return val
        if key in ("rpm", "stock_rpm") and self.stock_rpm is not None:
            return self.stock_rpm
        if key == "vehicle_speed_kmh" and self.vehicle_speed_kmh is not None:
            return self.vehicle_speed_kmh
        if key == "tcm_gear" and self.tcm_gear is not None:
            return self.tcm_gear
        if key == "longitudinal_g" and key in self.protocol_values:
            return self.protocol_values[key]
        if key in DERIVED_KEYS:
            val = getattr(self, key, None)
            if val is not None:
                return val
            return self.protocol_values.get(key, default)
        if key.startswith("watch:"):
            wname = key[6:]
            if not self.schema_verified:
                if key in self.protocol_values:
                    return self.protocol_values[key]
                return default
            if wname in self.watch_engineering:
                return self.watch_engineering[wname]
            return self.watch_raw.get(wname, default)
        if key.startswith("ext:"):
            return self.external_values.get(key, default)
        if key in self.protocol_values:
            return self.protocol_values[key]
        if key in self.logparam_values:
            return self.logparam_values[key]
        if key in _STOCK_FIELD_KEYS:
            val = getattr(self, key, None)
            return default if val is None else val
        if not self.schema_verified:
            return default
        if key in self.engineering:
            return self.engineering[key]
        if key in self.watch_engineering:
            return self.watch_engineering[key]
        name = self._raw_keys.get(key)
        if name is not None:
            return self.raw.get(name, default)
        if key in self.watch_raw:
            return self.watch_raw[key]
        return default

    def numeric_values(self) -> dict[str, float]:
        """Return a flat dict of finite numeric channel values by canonical key."""
        cached = self._numeric_cache
        if cached is not None:
            return cached
        out: dict[str, float] = {}
        isfinite = math.isfinite
        if self.schema_verified:
            for key, val in self.engineering.items():
                t = type(val)
                if t is float:
                    if isfinite(val):
                        out[key] = val
                elif t is int:
                    out[key] = float(val)
            raw = self.raw
            for key, raw_name in self._raw_keys.items():
                val = raw.get(raw_name)
                if val is None:
                    continue
                t = type(val)
                if t is int:
                    out[key] = float(val)
                elif t is float and isfinite(val):
                    out[key] = val
            for wname, val in self.watch_engineering.items():
                if _finite(val):
                    out[f"watch:{wname}"] = float(val)
            for key, val in self.derived_values().items():
                out[key] = val
        srpm = self.stock_rpm
        if srpm is not None and isfinite(srpm):
            srpm_f = float(srpm)
            out["stock_rpm"] = srpm_f
            out["rpm"] = srpm_f
        spd = self.vehicle_speed_kmh
        if spd is not None and isfinite(spd):
            out["vehicle_speed_kmh"] = float(spd)
        tgear = self.tcm_gear
        if tgear is not None:
            out["tcm_gear"] = float(tgear)
        selected = self.selected_map
        if type(selected) is int:
            out["selected_map"] = float(selected)
        inst_dict = self.__dict__
        for skey in _STOCK_FIELD_KEYS:
            val = inst_dict.get(skey)
            if val is None:
                continue
            t = type(val)
            if t is float:
                if isfinite(val):
                    out[skey] = val
            elif t is int:
                out[skey] = float(val)
        if self.coolant_551_c is not None and isfinite(self.coolant_551_c):
            out["coolant"] = float(self.coolant_551_c)
        if self.longitudinal_g is not None and isfinite(self.longitudinal_g):
            out["longitudinal_g"] = float(self.longitudinal_g)
        for ext_key, ext_val in self.external_values.items():
            if isfinite(ext_val):
                out[ext_key] = ext_val
        for proto_key, proto_val in self.protocol_values.items():
            if isfinite(proto_val):
                out[proto_key] = proto_val
        for lp_key, lp_val in self.logparam_values.items():
            if isfinite(lp_val) and lp_key not in out:
                out[lp_key] = lp_val
        if self.rear_wheel_slip_pct is not None and isfinite(self.rear_wheel_slip_pct):
            out["rear_wheel_slip_pct"] = float(self.rear_wheel_slip_pct)
        self._numeric_cache = out
        return out

    @property
    def engine_speed_counts(self):
        return rpm_counts(self.stock_rpm)

    @property
    def telemetry_map(self):
        if not self.schema_verified:
            return None
        index = self.raw.get("active_map_index")
        if index is None:
            return None
        return index + 1 if 0 <= index < MAP_COUNT else 1

    @property
    def selected_map(self):
        number = self.telemetry_map
        if number is not None:
            return number
        if self.drive.map.number is not None:
            return self.drive.map.number
        return self._recorded_selected_map

    @property
    def high_detonation_selected(self):
        if not self.schema_verified or "knock_surface_state" not in self.raw:
            return None
        return int(bool(self.raw["knock_surface_state"] & HIGH_DETONATION_MASK))

    @property
    def telemetry_status_flags(self):
        if not self.schema_verified:
            return {}
        value = self.raw.get("telemetry_status", 0)
        return {
            "overrun_latched": bool(value & 0x01),
            "abort_latched": bool(value & 0x02),
            "event_overflow": bool(value & 0x04),
            "preempted": bool(value & 0x08),
        }

    @property
    def telemetry_autostart_enabled(self):
        if not self.schema_verified or "telemetry_status" not in self.raw:
            return None
        return bool(self.raw["telemetry_status"] & 0x10)

    @property
    def telemetry_autostart_saved(self):
        if not self.schema_verified or "telemetry_status" not in self.raw:
            return None
        return bool(self.raw["telemetry_status"] & 0x20)

    @property
    def telemetry_autostart_state(self):
        enabled = self.telemetry_autostart_enabled
        saved = self.telemetry_autostart_saved
        if enabled is None or saved is None:
            return None
        if enabled:
            return "on" if saved else "on (saving)"
        return "off" if saved else "off (saving)"


class DemoGenerator:
    """Generate wire-valid v3 Multi-ID groups (`0x6F0..0x6F9`) and stock bus frames."""

    def __init__(
        self,
        can_id=DEFAULT_CAN_ID,
        schema_path=can_telemetry.DEFAULT_SCHEMA,
    ):
        self.can_id = can_id
        self.schema = can_telemetry.load_schema(schema_path)
        self.fields = can_telemetry.schema_fields(self.schema)
        self._fields_by_frame = self.schema["_fields_by_frame"]
        self._phase_frames = self.schema["_phase_frames"]
        self._watch_offset = self.schema["_watch_offset"]
        self.autostart_enabled = False
        self.autostart_saved = True
        self.stream_enabled = True
        # Dynamic Watch simulated ECU state
        self.watch_gen = 0
        self.watch_groups: tuple[tuple[tuple[int, int], ...], ...] = ()
        self.watch_div_mask = 0
        self.watch_sub_group = 0
        self._staged_gen = 0
        self._staged_slots: dict[tuple[int, int], tuple[int, int]] = {}
        self.cmd_status = 0

    def _record_cmd_error(self, code: int) -> bool:
        self._staged_gen = 0
        self._staged_slots.clear()
        rej = ((self.cmd_status >> 4) + 1) & 0x0F
        self.cmd_status = (rej << 4) | (code & 0x0F)
        return False

    def _record_cmd_ok(self) -> bool:
        self.cmd_status &= 0xF0
        return True

    def control(self, payload) -> bool:
        """Apply one v3 unified `0x6FF` control frame identically to SH-2E firmware."""
        data = bytes(payload)
        if len(data) != 8:
            return False
        crc = can_telemetry_schema.crc16_ccitt_false(data[:6])
        if crc != int.from_bytes(data[6:8], "big"):
            return self._record_cmd_error(1)
        op = data[0]
        if op == can_telemetry_schema.OPCODE_START:
            if any(data[1:6]):
                return self._record_cmd_error(3)
            self.stream_enabled = True
            return self._record_cmd_ok()
        if op == can_telemetry_schema.OPCODE_STOP:
            if any(data[1:6]):
                return self._record_cmd_error(3)
            self.stream_enabled = False
            return self._record_cmd_ok()
        if op == can_telemetry_schema.OPCODE_AUTOSTART:
            if any(data[2:6]) or data[1] not in (0, 1):
                return self._record_cmd_error(3)
            self.autostart_enabled = bool(data[1])
            self.autostart_saved = True
            return self._record_cmd_ok()
        if op == can_telemetry_schema.OPCODE_WATCH_CLEAR:
            if any(data[1:6]):
                return self._record_cmd_error(3)
            self.watch_gen = 0
            self.watch_groups = ()
            self.watch_sub_group = 0
            self._staged_gen = 0
            self._staged_slots.clear()
            return self._record_cmd_ok()
        if op == can_telemetry_schema.OPCODE_WATCH_SLOT:
            gen = data[1]
            meta = data[2]
            grp = (meta >> 6) & 0x03
            idx = (meta >> 3) & 0x07
            width = meta & 0x07
            addr24 = int.from_bytes(data[3:6], "big")
            if (
                not 1 <= gen <= 63
                or idx >= 7
                or width not in (1, 2, 4)
                or (addr24 & (width - 1)) != 0
                or not 0x00FF0000 <= addr24 <= 0x00FFC000 - width
            ):
                return self._record_cmd_error(4)
            if self._staged_gen != gen:
                self._staged_gen = gen
                self._staged_slots.clear()
            self._staged_slots[(grp, idx)] = (width, 0xFF000000 | addr24)
            return self._record_cmd_ok()
        if op == can_telemetry_schema.OPCODE_WATCH_COMMIT:
            gen = data[1]
            div_pow2 = (data[2] >> 4) & 0x0F
            groups = data[2] & 0x0F
            counts = (
                (data[3] >> 4) & 0x0F,
                data[3] & 0x0F,
                (data[4] >> 4) & 0x0F,
                data[4] & 0x0F,
            )
            if (
                not 1 <= gen <= 63
                or gen != self._staged_gen
                or data[5] != 0
                or div_pow2 > 3
                or not 1 <= groups <= 4
            ):
                return self._record_cmd_error(5)
            built = []
            for g in range(4):
                cnt = counts[g]
                present = sorted(idx for (grp, idx) in self._staged_slots if grp == g)
                if g >= groups:
                    if cnt != 0 or present:
                        return self._record_cmd_error(5)
                    continue
                if not 1 <= cnt <= 7 or present != list(range(cnt)):
                    return self._record_cmd_error(5)
                slots = tuple(self._staged_slots[(g, idx)] for idx in range(cnt))
                if sum(w for w, _a in slots) > 7:
                    return self._record_cmd_error(5)
                built.append(slots)
            self.watch_gen = gen
            self.watch_groups = tuple(built)
            self.watch_div_mask = (1 << div_pow2) - 1
            self.watch_sub_group = 0
            self._staged_gen = 0
            self._staged_slots.clear()
            return self._record_cmd_ok()
        return self._record_cmd_error(2)

    @property
    def watch_state_byte(self) -> int:
        if not self.watch_gen or not self.watch_groups:
            return 0
        return ((len(self.watch_groups) - 1) << 6) | (self.watch_gen & 0x3F)

    @staticmethod
    def _encode(payload, offset, field, value):
        width = field["width"]
        signed = field["signed"]
        minimum = -(1 << (width * 8 - 1)) if signed else 0
        maximum = (1 << (width * 8 - (1 if signed else 0))) - 1
        value = max(minimum, min(maximum, int(round(value))))
        payload[offset : offset + width] = value.to_bytes(width, "big", signed=signed)

    def _values(self, elapsed):
        wave = (math.sin(elapsed * 0.9) + 1.0) / 2.0
        rpm = 850.0 + 3100.0 * wave
        load = 18.0 + 62.0 * wave
        maf_total = 4.0 + rpm * load / 28_000.0
        injection = 1.4 + load / 28.0
        cvtc = 4.0 + 27.0 * wave
        timing = round(8.0 + 12.0 * (1.0 - wave))
        bfs_ms = 2.0 + 4.0 * wave
        launch = wave > 0.97
        return {
            "stock_rpm": rpm,
            "bfs_raw": bfs_ms * 2048.0,
            "normalized_load_raw": min(255.0, bfs_ms * 2048.0 * 128.0 / 27226.0),
            "apc_command_raw": 110 - timing,
            "final_timing_raw": timing,
            "knock_timing_state_raw": 0x1020,
            "maf_total_raw": maf_total * 100.0,
            "throttle_target_channel_0_raw": 60.0 + 2200.0 * wave,
            "absolute_throttle_raw": 20.0 + 180.0 * wave,
            "fuel_inhibit_mask": 0,
            "knock_count_latched": 1 if wave > 0.94 else 0,
            "knock_channel_mask_latched": 0x04 if wave > 0.94 else 0,
            "injection_0_raw": injection * 100.0,
            "injection_1_raw": (injection + 0.02) * 100.0,
            "request_flow_raw": 655.0 * load,
            "knock_surface_state": 0x40 if wave > 0.5 else 0,
            "rolling_launch_phase": 1 if launch else 0,
            "measured_afr_b1_raw": (14.70 - 2.2 * wave + 0.12 * math.sin(elapsed * 2.1)) * 500.0,
            "measured_afr_b2_raw": (14.72 - 2.2 * wave + 0.11 * math.sin(elapsed * 2.0 + 0.2)) * 500.0,
            "af_state_factor_raw": 16_384,
            "alpha_n_flow_raw": 16.0 + 2.39 * load,
            "active_map_index": 0,
            "knock_margin_min_ch1_raw": 900.0 - 650.0 * wave,
            "knock_margin_min_ch2_raw": 935.0 - 650.0 * wave,
            "knock_margin_min_ch4_raw": -120 if wave > 0.94 else 970.0 - 650.0 * wave,
            "knock_margin_min_ch6_raw": KNOCK_MARGIN_IDLE if wave < 0.5 else 1010.0 - 650.0 * wave,
            "intake_cvtc_target_raw": (5.0 + 35.0 * wave + 64.0) * 2.0,
            "intake_cvtc_actual_b1_raw": (cvtc + 64.0) * 2.0,
            "intake_cvtc_actual_b2_raw": (cvtc - 0.5 + 64.0) * 2.0,
            "intake_cvtc_duty_b1_raw": (18.0 + 55.0 * wave) * 256.0 / 100.0,
            "intake_cvtc_duty_b2_raw": (19.0 + 54.0 * wave) * 256.0 / 100.0,
            "exhaust_cvtc_target_raw": (20.0 * wave + 64.0) * 2.0,
            "exhaust_cvtc_actual_b1_raw": (2.0 + 18.0 * wave + 64.0) * 2.0,
            "exhaust_cvtc_actual_b2_raw": (1.5 + 17.5 * wave + 64.0) * 2.0,
            "maf_b1_raw": (1.05 + 2.2 * wave) * 200.0,
            "maf_b2_raw": (1.08 + 2.15 * wave) * 200.0,
            "stft_b1_raw": (100.0 + 1.7 * math.sin(elapsed * 0.4)) * 256.0,
            "stft_b2_raw": (100.0 + 1.4 * math.sin(elapsed * 0.4 + 0.3)) * 256.0,
            "iat_raw": 32 + 50,
            "oil_temperature_did_source_raw": 126,
            "battery_voltage_raw": 175,
            "rolling_launch_abort_reason": 0 if launch else 8,
            "ltft_b1_raw": 102.1 * 256.0,
            "ltft_b2_raw": 101.6 * 256.0,
            "protocol_version": can_telemetry_schema.PROTOCOL_VERSION,
            "schema_crc16": self.schema["_crc16"],
            "telemetry_status": (
                (0x10 if self.autostart_enabled else 0)
                | (0x20 if self.autostart_saved else 0)
            ),
            "snapshot_overrun_count": 0,
            "tx_abort_count": 0,
            "watch_state": self.watch_state_byte,
            "cmd_status": self.cmd_status,
        }

    def _watch_frame(self, seq8: int, elapsed: float) -> FrameRecord | None:
        if not self.watch_gen or not self.watch_groups:
            return None
        if (seq8 & self.watch_div_mask) != 0:
            return None
        sub = self.watch_sub_group
        self.watch_sub_group = (sub + 1) % len(self.watch_groups)
        payload = bytearray(8)
        payload[0] = (sub << 6) | (self.watch_gen & 0x3F)
        offset = 1
        wave = (math.sin(elapsed * 1.1) + 1.0) / 2.0
        for width, addr in self.watch_groups[sub]:
            raw = int(round(((addr & 0xFF) + 100.0 * wave))) & ((1 << (8 * width)) - 1)
            payload[offset : offset + width] = raw.to_bytes(width, "big")
            offset += width
        return FrameRecord(self.can_id + self._watch_offset, bytes(payload), elapsed)

    def group(self, tick, elapsed=None):
        """Emit the staggered v3 Multi-ID frames for one tick (`seq8 = tick & 0xFF`)."""
        if not self.stream_enabled:
            return ()
        elapsed = tick * BASE_TICK_SECONDS if elapsed is None else elapsed
        seq8 = tick & 0xFF
        phase = seq8 & 7
        values = self._values(elapsed)
        values["seq8"] = seq8
        frame_indices = self._phase_frames[phase]
        watch_frame = self._watch_frame(seq8, elapsed)
        records = []
        for idx in frame_indices:
            if idx == frame_indices[-1] and watch_frame is not None:
                records.append(watch_frame)
            payload = bytearray(8)
            for field in self._fields_by_frame[idx]:
                self._encode(
                    payload,
                    field["offset"],
                    field,
                    values.get(field["name"], 0),
                )
            records.append(FrameRecord(self.can_id + idx, bytes(payload), elapsed))
        return tuple(records)

    def stock_context(self, tick, elapsed=None, *, bus_detail=False):
        elapsed = tick * BASE_TICK_SECONDS if elapsed is None else elapsed
        wave = (math.sin(elapsed * 0.9) + 1.0) / 2.0
        rpm = int(850.0 + 3100.0 * wave)
        app_raw = int(round((10.0 + 75.0 * wave) * 8.0))
        rpm_payload = bytearray(8)
        rpm_payload[0:2] = int(rpm * 8).to_bytes(2, "big")
        rpm_payload[5] = (app_raw >> 2) & 0xFF
        rpm_payload[6] = (app_raw & 0x03) << 6
        prnd = bytearray(8)
        prnd[0] = 0x20
        button = bytearray(8)
        button[3] = 0x20
        speed_kmh = 55.0 * wave
        speed = bytearray(8)
        speed[4:6] = int(speed_kmh * 100.0).to_bytes(2, "big")
        w284 = bytearray(8)
        w284[0:2] = int(speed_kmh * 200.0).to_bytes(2, "big")
        w284[2:4] = int(speed_kmh * 200.0).to_bytes(2, "big")
        w284[4:6] = int(speed_kmh * 100.0).to_bytes(2, "big")
        w285 = bytearray(8)
        rear_kmh = speed_kmh * (1.03 if wave > 0.85 else 1.0)
        w285[0:2] = int(rear_kmh * 200.0).to_bytes(2, "big")
        w285[2:4] = int(rear_kmh * 200.0).to_bytes(2, "big")
        steer = bytearray(8)
        steer[0:2] = int(round(35.0 * math.sin(elapsed * 0.7) * 10.0)).to_bytes(
            2, "little", signed=True
        )
        steer[2] = 4
        gsens = bytearray(8)
        lat_raw = int(round(0x8000 - (0.45 * math.sin(elapsed * 0.7)) / 0.005))
        yaw_raw = int(round(0x8000 - (12.0 * math.sin(elapsed * 0.7)) / 0.20))
        gsens[1:3] = lat_raw.to_bytes(2, "big")
        gsens[3:5] = yaw_raw.to_bytes(2, "big")
        brake_p = bytearray(8)
        brake_p[0:2] = (120 if wave < 0.15 else 0).to_bytes(2, "big")
        vdc = bytearray(8)
        vdc[6] = 0x10 if wave < 0.15 else 0x00
        dashboard = bytearray(8)
        dashboard[0] = 90 + 40  # coolant_551_c = 90 degC
        dashboard[5] = 0x72 if rpm > 3200 else 0x02
        tcm = bytearray(8)
        gear = min(5, 1 + int(speed_kmh // 12))
        tcm[3] = gear << 4 | gear
        details = (
            FrameRecord(0x176, (500).to_bytes(2, "big") + (1000).to_bytes(2, "big") + bytes(3), elapsed),
            FrameRecord(0x177, bytes((0, 0, gear - 1, 0, 0, 0x78)), elapsed),
            FrameRecord(0x160, bytes.fromhex("32032000000000"), elapsed),
            FrameRecord(0x182, bytes((0, 0, 0, 0, int(20 + 180 * wave), 0, 0, 0)), elapsed),
            FrameRecord(0x002, bytes(steer), elapsed),
            FrameRecord(0x284, bytes(w284), elapsed),
            FrameRecord(0x285, bytes(w285), elapsed),
            FrameRecord(0x2A0, bytes(gsens), elapsed),
            FrameRecord(0x2B4, bytes(brake_p), elapsed),
            FrameRecord(0x354, bytes(vdc), elapsed),
        ) if bus_detail else ()
        return (
            FrameRecord(TCM_GEAR_ID, bytes(tcm), elapsed),
            *details,
            FrameRecord(STOCK_RPM_ID, bytes(rpm_payload), elapsed),
            FrameRecord(PRND_ID, bytes(prnd), elapsed),
            FrameRecord(ASCD_BUTTON_ID, bytes(button), elapsed),
            FrameRecord(VEHICLE_SPEED_ID, bytes(speed), elapsed),
            FrameRecord(DASHBOARD_STATE_ID, bytes(dashboard), elapsed),
        )
