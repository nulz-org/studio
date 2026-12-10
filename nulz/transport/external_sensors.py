"""External auxiliary sensor TransportProvider (Wideband O2, GPS NMEA, UDP JSON/KV).

Provides pluggable parsers and a non-blocking ``ExternalSensorConnection`` so
external wideband O2 controllers (Innovate MTS, AEM UEGO Serial, AEM X-Series
CAN), NMEA 0183 GPS receivers, and generic UDP JSON/KV inputs merge directly
onto the session timeline and record alongside ECU channels.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import json
import math
import re
import socket
import struct
import time
from typing import Any, Callable, Mapping

from tools.can_dashboard.model import DEFAULT_BITRATE, FrameRecord
from tools.can_dashboard.transport.base import (
    DiscoveredDevice,
    ExternalChannelDef,
    ExternalSensorSample,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportOptionSpec,
    TransportProvider,
)

DEFAULT_STOICH_AFR = 14.7
DEFAULT_UDP_SENSOR_HOST = "127.0.0.1"
DEFAULT_UDP_SENSOR_PORT = 47830
AEM_XSERIES_DEFAULT_CAN_ID = 0x180
MAX_UDP_DYNAMIC_CHANNELS = 64
MAX_MLG_LABEL_BYTES = 33

_CLEAN_KEY_RE = re.compile(r"[^a-z0-9_]+")


def _validate_stoich_afr(value: float) -> float:
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"stoich_afr must be a positive finite number, got {value!r}")
    return num


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def make_external_label(ext_key: str) -> str:
    """Build a human-readable external channel label that fits within MLG limits."""
    short = ext_key.removeprefix("ext:").replace("_", " ").title()
    return _truncate_utf8_bytes(f"Ext {short}", MAX_MLG_LABEL_BYTES)


def sanitize_external_key(raw: str) -> str:
    """Normalize an external sensor channel key under the ``ext:`` namespace."""
    base = str(raw or "").strip().lower()
    if base.startswith("ext:"):
        base = base[4:]
    cleaned = _CLEAN_KEY_RE.sub("_", base).strip("_")
    if not cleaned:
        raise ValueError(f"invalid external sensor channel key: {raw!r}")
    return f"ext:{cleaned[:40]}"


class ExternalSensorParser(ABC):
    """Protocol parser turning raw bytes, lines, CAN frames, or datagrams into samples."""

    parser_id: str = ""
    display_name: str = ""

    @abstractmethod
    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        """Return static channel descriptors published by this parser."""

    def feed_bytes(self, data: bytes, *, now: float | None = None) -> list[ExternalSensorSample]:
        return []

    def feed_can_frame(
        self, frame: FrameRecord, *, now: float | None = None
    ) -> list[ExternalSensorSample]:
        return []


class InnovateMtsParser(ExternalSensorParser):
    """Innovate MTS / ISP2 serial wideband O2 parser (LC-1 / LC-2 / LM-2)."""

    parser_id = "innovate_mts"
    display_name = "Innovate MTS Wideband O2 (LC-1 / LC-2 / LM-2)"

    def __init__(self, *, source_id: str = "innovate_mts", stoich_afr: float = DEFAULT_STOICH_AFR) -> None:
        self.source_id = source_id
        self.stoich_afr = _validate_stoich_afr(stoich_afr)
        self._buf = bytearray()

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return (
            ExternalChannelDef("ext:wb_lambda", "Wideband Lambda", "lambda", 3, "External Sensors", "Innovate MTS measured lambda"),
            ExternalChannelDef("ext:wb_afr", "Wideband AFR", "AFR", 2, "External Sensors", "Innovate MTS measured AFR"),
            ExternalChannelDef("ext:wb_status", "Wideband Status", "", 0, "External Sensors", "Innovate MTS status code (0=normal)"),
        )

    def feed_bytes(self, data: bytes, *, now: float | None = None) -> list[ExternalSensorSample]:
        ts = time.monotonic() if now is None else float(now)
        self._buf.extend(data)
        out: list[ExternalSensorSample] = []
        while len(self._buf) >= 6:
            # ISP2 packet header: byte0 = 101R001L7 (0xA2/0xA3 or 0xB2/0xB3), byte1 has bit7=1.
            b0 = self._buf[0]
            b1 = self._buf[1]
            if (b0 & 0xEE) != 0xA2 or (b1 & 0x80) == 0:
                del self._buf[0]
                continue
            word_count = ((b0 & 0x01) << 7) | (b1 & 0x7F)
            pkt_len = 2 + word_count * 2
            if word_count < 2 or word_count > 64:
                del self._buf[0]
                continue
            # Check partial payload sync bits early so a false header cannot swallow later packets.
            avail_end = min(len(self._buf), pkt_len)
            if any((self._buf[i] & 0x80) != 0 for i in range(2, avail_end)):
                del self._buf[0]
                continue
            if len(self._buf) < pkt_len:
                break
            pkt = bytes(self._buf[:pkt_len])
            del self._buf[:pkt_len]
            # Locate the first valid LC-1 / LC-2 wideband word pair (bits 15..13 = 010, bit 9 = 1;
            # second word bits 15..14 = 00).
            lc_offset: int | None = None
            for off in range(2, pkt_len - 3, 2):
                w0, w1, w2, w3 = pkt[off], pkt[off + 1], pkt[off + 2], pkt[off + 3]
                if (w0 & 0xE2) == 0x42 and (w1 & 0x80) == 0 and (w2 & 0xC0) == 0x00 and (w3 & 0x80) == 0:
                    lc_offset = off
                    break
            if lc_offset is None:
                continue
            d0, d1, d2, d3 = pkt[lc_offset : lc_offset + 4]
            status = (d0 >> 2) & 0x07
            af_mult_raw = ((d0 & 0x01) << 7) | (d1 & 0x7F)
            af_mult = (af_mult_raw / 10.0) if af_mult_raw > 0 else self.stoich_afr
            raw_lambda = ((d2 & 0x3F) << 7) | (d3 & 0x7F)
            vals: dict[str, float] = {"ext:wb_status": float(status)}
            if status == 0:
                lam = (raw_lambda + 500.0) / 1000.0
                vals["ext:wb_lambda"] = round(lam, 4)
                vals["ext:wb_afr"] = round(lam * af_mult, 3)
            else:
                # Clear stale lambda/AFR during warmup, free-air DFCO, calibration, or fault.
                vals["ext:wb_lambda"] = math.nan
                vals["ext:wb_afr"] = math.nan
            out.append(ExternalSensorSample(source_id=self.source_id, timestamp=ts, values=vals))
        if len(self._buf) > 512:
            del self._buf[:-64]
        return out


class AemUegoSerialParser(ExternalSensorParser):
    """AEM UEGO ASCII serial wideband O2 parser (newline-delimited AFR values)."""

    parser_id = "aem_uego_serial"
    display_name = "AEM UEGO Wideband O2 (ASCII Serial)"

    def __init__(self, *, source_id: str = "aem_uego_serial", stoich_afr: float = DEFAULT_STOICH_AFR) -> None:
        self.source_id = source_id
        self.stoich_afr = _validate_stoich_afr(stoich_afr)
        self._buf = bytearray()

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return (
            ExternalChannelDef("ext:wb_afr", "Wideband AFR", "AFR", 2, "External Sensors", "AEM UEGO serial measured AFR"),
            ExternalChannelDef("ext:wb_lambda", "Wideband Lambda", "lambda", 3, "External Sensors", "AEM UEGO serial derived lambda"),
        )

    def feed_bytes(self, data: bytes, *, now: float | None = None) -> list[ExternalSensorSample]:
        ts = time.monotonic() if now is None else float(now)
        self._buf.extend(data)
        out: list[ExternalSensorSample] = []
        while b"\n" in self._buf or b"\r" in self._buf:
            idx_n = self._buf.find(b"\n")
            idx_r = self._buf.find(b"\r")
            splits = [i for i in (idx_n, idx_r) if i >= 0]
            cut = min(splits)
            raw_line = bytes(self._buf[:cut])
            del self._buf[: cut + 1]
            text = raw_line.decode("ascii", errors="ignore").strip()
            if not text:
                continue
            try:
                afr = float(text)
            except ValueError:
                continue
            if not math.isfinite(afr) or not (5.0 <= afr <= 30.0):
                continue
            out.append(
                ExternalSensorSample(
                    source_id=self.source_id,
                    timestamp=ts,
                    values={
                        "ext:wb_afr": round(afr, 3),
                        "ext:wb_lambda": round(afr / self.stoich_afr, 4),
                    },
                )
            )
        if len(self._buf) > 256:
            self._buf.clear()
        return out


class AemXSeriesCanParser(ExternalSensorParser):
    """AEM X-Series (30-0300) CAN wideband O2 parser (AEMnet 0x00000180)."""

    parser_id = "aem_xseries_can"
    display_name = "AEM X-Series Wideband O2 (CAN 0x180)"

    def __init__(
        self,
        *,
        source_id: str = "aem_xseries_can",
        can_id: int = AEM_XSERIES_DEFAULT_CAN_ID,
        is_extended_id: bool = True,
        stoich_afr: float = DEFAULT_STOICH_AFR,
    ) -> None:
        self.source_id = source_id
        self.can_id = int(can_id)
        self.is_extended_id = bool(is_extended_id)
        self.stoich_afr = _validate_stoich_afr(stoich_afr)

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return (
            ExternalChannelDef("ext:wb_lambda", "Wideband Lambda", "lambda", 3, "External Sensors", "AEM X-Series CAN measured lambda"),
            ExternalChannelDef("ext:wb_afr", "Wideband AFR", "AFR", 2, "External Sensors", "AEM X-Series CAN derived AFR"),
            ExternalChannelDef("ext:wb_o2_pct", "Wideband O2", "%", 2, "External Sensors", "AEM X-Series CAN oxygen percentage"),
            ExternalChannelDef("ext:wb_vbat", "Wideband Supply", "V", 2, "External Sensors", "AEM X-Series CAN supply voltage"),
        )

    def feed_can_frame(
        self, frame: FrameRecord, *, now: float | None = None
    ) -> list[ExternalSensorSample]:
        if frame.is_error_frame or frame.is_remote_frame:
            return []
        if bool(frame.is_extended_id) != self.is_extended_id:
            return []
        if frame.arbitration_id != self.can_id or len(frame.data) < 8:
            return []
        data = frame.data
        status_byte = data[6]
        fault_byte = data[7]
        data_valid = bool(status_byte & 0x80)
        sensor_fault = bool(fault_byte & 0x40)
        # AEM 30-0300 AEMnet: byte 4 = System Volts (uint8 * 0.1 V/bit).
        vbat = data[4] * 0.1
        ts = (
            float(now)
            if now is not None
            else (
                float(frame.received_monotonic)
                if frame.received_monotonic is not None
                else time.monotonic()
            )
        )
        if not data_valid or sensor_fault:
            return [
                ExternalSensorSample(
                    source_id=self.source_id,
                    timestamp=ts,
                    values={
                        "ext:wb_lambda": math.nan,
                        "ext:wb_afr": math.nan,
                        "ext:wb_o2_pct": math.nan,
                        "ext:wb_vbat": round(vbat, 2),
                    },
                )
            ]
        lam = struct.unpack_from(">H", data, 0)[0] * 0.0001
        o2_pct = struct.unpack_from(">h", data, 2)[0] * 0.001
        return [
            ExternalSensorSample(
                source_id=self.source_id,
                timestamp=ts,
                values={
                    "ext:wb_lambda": round(lam, 4),
                    "ext:wb_afr": round(lam * self.stoich_afr, 3),
                    "ext:wb_o2_pct": round(o2_pct, 3),
                    "ext:wb_vbat": round(vbat, 2),
                },
            )
        ]


def _verify_nmea_checksum(sentence: str) -> str | None:
    """Validate an NMEA 0183 ``$...*HH`` sentence and return its body without ``$``/checksum."""
    text = sentence.strip()
    if not text.startswith("$"):
        return None
    if "*" in text:
        body, cs_hex = text[1:].rsplit("*", 1)
        if len(cs_hex) != 2:
            return None
        try:
            expected = int(cs_hex, 16)
        except ValueError:
            return None
        calc = 0
        for ch in body:
            calc ^= ord(ch)
        if calc != expected:
            return None
        return body
    return None


def _parse_nmea_coord(raw: str, hemi: str) -> float | None:
    if not raw or not hemi:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    deg = math.floor(val / 100.0)
    minutes = val - deg * 100.0
    decimal = deg + minutes / 60.0
    h = hemi.strip().upper()
    if h in ("S", "W"):
        decimal = -decimal
    elif h not in ("N", "E"):
        return None
    return decimal


class NmeaGpsParser(ExternalSensorParser):
    """GPS NMEA 0183 parser supporting RMC and GGA sentences with XOR checksum verification."""

    parser_id = "nmea_gps"
    display_name = "GPS NMEA 0183 (Serial / TCP / Stream)"

    def __init__(self, *, source_id: str = "nmea_gps") -> None:
        self.source_id = source_id
        self._buf = bytearray()

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return (
            ExternalChannelDef("ext:gps_lat", "Ext GPS Latitude", "deg", 6, "External Sensors", "NMEA GPS latitude"),
            ExternalChannelDef("ext:gps_lon", "Ext GPS Longitude", "deg", 6, "External Sensors", "NMEA GPS longitude"),
            ExternalChannelDef("ext:gps_speed_kmh", "Ext GPS Speed", "km/h", 2, "External Sensors", "NMEA GPS ground speed"),
            ExternalChannelDef("ext:gps_course_deg", "Ext GPS Course", "deg", 1, "External Sensors", "NMEA GPS course over ground"),
            ExternalChannelDef("ext:gps_alt_m", "Ext GPS Altitude", "m", 1, "External Sensors", "NMEA GPS altitude above MSL"),
            ExternalChannelDef("ext:gps_sats", "Ext GPS Satellites", "", 0, "External Sensors", "NMEA GPS satellites in use"),
            ExternalChannelDef("ext:gps_fix", "Ext GPS Fix", "", 0, "External Sensors", "NMEA GPS fix quality (0=no fix)"),
        )

    def parse_sentence(self, line: str, *, now: float | None = None) -> ExternalSensorSample | None:
        body = _verify_nmea_checksum(line)
        if body is None:
            return None
        parts = body.split(",")
        if len(parts) < 6:
            return None
        tag = parts[0].upper()
        ts = time.monotonic() if now is None else float(now)
        vals: dict[str, float] = {}
        if tag.endswith("RMC") and len(parts) >= 9:
            status = parts[2].upper()
            if status != "A":
                vals["ext:gps_fix"] = 0.0
                vals["ext:gps_lat"] = math.nan
                vals["ext:gps_lon"] = math.nan
                vals["ext:gps_speed_kmh"] = math.nan
                vals["ext:gps_course_deg"] = math.nan
                return ExternalSensorSample(source_id=self.source_id, timestamp=ts, values=vals)
            lat = _parse_nmea_coord(parts[3], parts[4])
            lon = _parse_nmea_coord(parts[5], parts[6])
            vals["ext:gps_fix"] = 1.0
            if lat is not None:
                vals["ext:gps_lat"] = round(lat, 6)
            if lon is not None:
                vals["ext:gps_lon"] = round(lon, 6)
            if parts[7]:
                try:
                    knots = float(parts[7])
                    if math.isfinite(knots):
                        vals["ext:gps_speed_kmh"] = round(knots * 1.852, 3)
                except ValueError:
                    pass
            if parts[8]:
                try:
                    course = float(parts[8])
                    if math.isfinite(course):
                        vals["ext:gps_course_deg"] = round(course, 2)
                except ValueError:
                    pass
            return ExternalSensorSample(source_id=self.source_id, timestamp=ts, values=vals)
        if tag.endswith("GGA") and len(parts) >= 10:
            try:
                fix_q = int(parts[6] or "0")
            except ValueError:
                fix_q = 0
            vals["ext:gps_fix"] = float(fix_q)
            if fix_q > 0:
                lat = _parse_nmea_coord(parts[2], parts[3])
                lon = _parse_nmea_coord(parts[4], parts[5])
                if lat is not None:
                    vals["ext:gps_lat"] = round(lat, 6)
                if lon is not None:
                    vals["ext:gps_lon"] = round(lon, 6)
                if parts[7]:
                    try:
                        vals["ext:gps_sats"] = float(int(parts[7]))
                    except ValueError:
                        pass
                if parts[9]:
                    try:
                        alt = float(parts[9])
                        if math.isfinite(alt):
                            vals["ext:gps_alt_m"] = round(alt, 2)
                    except ValueError:
                        pass
            else:
                vals["ext:gps_lat"] = math.nan
                vals["ext:gps_lon"] = math.nan
                vals["ext:gps_alt_m"] = math.nan
            return ExternalSensorSample(source_id=self.source_id, timestamp=ts, values=vals)
        return None

    def feed_bytes(self, data: bytes, *, now: float | None = None) -> list[ExternalSensorSample]:
        ts = time.monotonic() if now is None else float(now)
        self._buf.extend(data)
        out: list[ExternalSensorSample] = []
        while b"\n" in self._buf:
            idx = self._buf.find(b"\n")
            raw_line = bytes(self._buf[:idx])
            del self._buf[: idx + 1]
            line = raw_line.decode("ascii", errors="ignore").strip()
            sample = self.parse_sentence(line, now=ts)
            if sample is not None:
                out.append(sample)
        if len(self._buf) > 1024:
            self._buf.clear()
        return out


class UdpJsonSensorParser(ExternalSensorParser):
    """Generic UDP JSON object or comma-separated ``key=value`` sensor datagram parser."""

    parser_id = "udp_json"
    display_name = "UDP Sensor Input (JSON / key=value)"

    def __init__(
        self,
        *,
        source_id: str = "udp_json",
        declared_channels: tuple[ExternalChannelDef, ...] = (),
        max_channels: int = MAX_UDP_DYNAMIC_CHANNELS,
    ) -> None:
        self.source_id = source_id
        self.max_channels = max(1, int(max_channels))
        self._channels: dict[str, ExternalChannelDef] = {
            ch.key: ch for ch in declared_channels
        }

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return tuple(self._channels.values())

    def parse_datagram(self, payload: bytes, *, now: float | None = None) -> ExternalSensorSample | None:
        ts = time.monotonic() if now is None else float(now)
        text = payload.decode("utf-8", errors="ignore").strip()
        if not text:
            return None
        raw_map: dict[str, Any] = {}
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError:
                return None
            if not isinstance(parsed, Mapping):
                return None
            # Allow flat {"wb_afr": 12.8} or {"values": {"wb_afr": 12.8}}
            inner = parsed.get("values") if isinstance(parsed.get("values"), Mapping) else parsed
            raw_map = dict(inner)
        else:
            for part in text.replace(";", ",").split(","):
                if "=" not in part:
                    continue
                k, v = part.split("=", 1)
                raw_map[k.strip()] = v.strip()
        vals: dict[str, float] = {}
        for k, v in raw_map.items():
            if isinstance(v, bool):
                continue
            try:
                num = float(v)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(num):
                continue
            try:
                ext_key = sanitize_external_key(k)
            except ValueError:
                continue
            if ext_key not in self._channels:
                if len(self._channels) >= self.max_channels:
                    continue
                self._channels[ext_key] = ExternalChannelDef(
                    key=ext_key,
                    label=make_external_label(ext_key),
                    unit="",
                    digits=2,
                    group="External Sensors",
                    description=f"UDP external sensor channel {ext_key}",
                )
            vals[ext_key] = num
        if not vals:
            return None
        return ExternalSensorSample(source_id=self.source_id, timestamp=ts, values=vals)

    def feed_bytes(self, data: bytes, *, now: float | None = None) -> list[ExternalSensorSample]:
        sample = self.parse_datagram(data, now=now)
        return [sample] if sample is not None else []


def _parse_can_id_opt(value: Any, default: int) -> int:
    if value is None or str(value).strip() == "":
        return default
    if isinstance(value, str):
        return int(value.strip(), 0)
    return int(value)


def create_external_parser(
    interface: str,
    *,
    source_id: str | None = None,
    channel: str | None = None,
    options: Mapping[str, Any] | None = None,
) -> ExternalSensorParser:
    opts = dict(options or {})
    key = (interface or "udp_json").strip().lower()
    sid = source_id or key
    stoich = _validate_stoich_afr(float(opts.get("stoich_afr", DEFAULT_STOICH_AFR)))
    if key == "innovate_mts":
        return InnovateMtsParser(source_id=sid, stoich_afr=stoich)
    if key == "aem_uego_serial":
        return AemUegoSerialParser(source_id=sid, stoich_afr=stoich)
    if key == "aem_xseries_can":
        raw_can_id = opts.get("can_id")
        if raw_can_id is None and channel:
            try:
                raw_can_id = _parse_can_id_opt(channel, AEM_XSERIES_DEFAULT_CAN_ID)
            except ValueError:
                raw_can_id = AEM_XSERIES_DEFAULT_CAN_ID
        can_id = _parse_can_id_opt(raw_can_id, AEM_XSERIES_DEFAULT_CAN_ID)
        is_ext = bool(opts.get("is_extended_id", True))
        return AemXSeriesCanParser(
            source_id=sid,
            can_id=can_id,
            is_extended_id=is_ext,
            stoich_afr=stoich,
        )
    if key == "nmea_gps":
        return NmeaGpsParser(source_id=sid)
    if key == "udp_json":
        max_ch = int(opts.get("max_channels", MAX_UDP_DYNAMIC_CHANNELS))
        return UdpJsonSensorParser(source_id=sid, max_channels=max_ch)
    raise TransportError(f"unsupported external sensor interface: {interface!r}")


class ExternalSensorConnection(TransportConnection):
    """Active auxiliary sensor connection backed by UDP socket, serial port, or CAN tap."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        parser: ExternalSensorParser | None = None,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        socket_factory: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(config)
        self.parser = parser or create_external_parser(
            config.interface,
            source_id=str(config.option("source_id") or config.interface),
            channel=config.channel,
            options=config.options,
        )
        self._serial_factory = serial_factory
        self._socket_factory = socket_factory
        self._sock: Any = None
        self._ser: Any = None
        self._bound_port: int | None = None

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return self.parser.channel_defs()

    def open(self) -> None:
        if self._open:
            return
        iface = (self.config.interface or "udp_json").strip().lower()
        if iface == "aem_xseries_can":
            # CAN-tapped wideband receives frames pushed from the active CAN source via feed_can_frame().
            self._open = True
            return
        if iface == "udp_json" or str(self.config.channel).lower().startswith("udp://"):
            host, port = self._parse_udp_endpoint(self.config.channel)
            sock = (
                self._socket_factory()
                if self._socket_factory is not None
                else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            )
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((host, port))
                sock.settimeout(0.05)
                addr = sock.getsockname()
                self._bound_port = int(addr[1]) if isinstance(addr, tuple) and len(addr) >= 2 else port
            except Exception as exc:
                try:
                    sock.close()
                except Exception:
                    pass
                raise TransportError(f"failed to bind UDP sensor on {host}:{port}: {exc}") from exc
            self._sock = sock
            self._open = True
            return

        # Serial-backed wideband / GPS NMEA receiver.
        port_name = self.config.channel.strip()
        if not port_name:
            raise TransportError(f"{iface} serial port is empty")
        default_baud = 19200 if iface == "innovate_mts" else 9600
        raw_baud = int(self.config.bitrate or 0)
        baud = default_baud if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE else raw_baud
        factory = self._serial_factory
        if factory is None:
            try:
                import serial
            except ImportError as exc:
                raise TransportError(
                    "pyserial is not installed; install pyserial for serial external sensors"
                ) from exc
            factory = lambda p, b, t: serial.Serial(port=p, baudrate=b, timeout=t)
        try:
            self._ser = factory(port_name, baud, 0.05)
            self._open = True
        except Exception as exc:
            raise TransportError(f"failed to open external sensor port {port_name!r}: {exc}") from exc

    @staticmethod
    def _parse_udp_endpoint(raw: str) -> tuple[str, int]:
        text = str(raw or "").strip()
        if text.lower().startswith("udp://"):
            text = text[6:]
        if not text:
            return DEFAULT_UDP_SENSOR_HOST, DEFAULT_UDP_SENSOR_PORT
        if ":" in text:
            host_part, port_part = text.rsplit(":", 1)
            host = host_part.strip() or DEFAULT_UDP_SENSOR_HOST
            try:
                port = int(port_part.strip())
            except ValueError as exc:
                raise TransportError(f"invalid UDP sensor port in {raw!r}") from exc
            if not (0 <= port <= 65535):
                raise TransportError(f"UDP sensor port out of range: {port}")
            return host, port
        try:
            port = int(text)
            if 0 <= port <= 65535:
                return DEFAULT_UDP_SENSOR_HOST, port
        except ValueError:
            pass
        return text, DEFAULT_UDP_SENSOR_PORT

    def close(self) -> None:
        self._open = False
        sock = self._sock
        self._sock = None
        self._bound_port = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        ser = self._ser
        self._ser = None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def feed_can_frame(
        self, frame: FrameRecord, *, now: float | None = None
    ) -> list[ExternalSensorSample]:
        return self.parser.feed_can_frame(frame, now=now)

    def poll_samples(self, timeout_s: float = 0.05) -> list[ExternalSensorSample]:
        if not self._open:
            raise TransportError("external sensor connection is not open")
        sock = self._sock
        if sock is not None:
            try:
                sock.settimeout(max(0.001, float(timeout_s)))
                payload, _addr = sock.recvfrom(4096)
            except (socket.timeout, TimeoutError, BlockingIOError):
                return []
            except OSError as exc:
                if not self._open:
                    return []
                raise TransportError(f"UDP sensor receive failed: {exc}") from exc
            if payload:
                return list(self.parser.feed_bytes(payload))
            return []
        ser = self._ser
        if ser is not None:
            try:
                if hasattr(ser, "timeout"):
                    ser.timeout = max(0.001, float(timeout_s))
                chunk = bytes(ser.read(256))
            except Exception as exc:
                if not self._open:
                    return []
                raise TransportError(f"serial sensor receive failed: {exc}") from exc
            if not chunk:
                return []
            return self.parser.feed_bytes(chunk)
        return []


class ExternalSensorTransport(TransportProvider):
    """Auxiliary sensor TransportProvider (Innovate/AEM wideband O2, GPS NMEA, UDP JSON/KV)."""

    provider_id: str = "external-sensor"
    display_name: str = "External Sensors (Wideband O2 / GPS NMEA / UDP)"
    kind = "external_sensor"
    capabilities = TransportCapabilities(
        can_frames=False,
        raw_tx=False,
        listen_only=True,
        external_channels=True,
    )

    def __init__(
        self,
        *,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        socket_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._serial_factory = serial_factory
        self._socket_factory = socket_factory

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("udp_json", "innovate_mts", "aem_uego_serial", "aem_xseries_can", "nmea_gps")

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return (
            TransportOptionSpec(
                key="interface",
                label="Sensor protocol",
                option_type="choice",
                default="udp_json",
                choices=(
                    ("UDP JSON / key=value", "udp_json"),
                    ("Innovate MTS Wideband (LC-1/LC-2/LM-2)", "innovate_mts"),
                    ("AEM UEGO Wideband (ASCII Serial)", "aem_uego_serial"),
                    ("AEM X-Series Wideband (CAN 0x180)", "aem_xseries_can"),
                    ("GPS NMEA 0183", "nmea_gps"),
                ),
                description="External sensor wire protocol",
            ),
            TransportOptionSpec(
                key="channel",
                label="Port / UDP endpoint",
                option_type="text",
                default=f"{DEFAULT_UDP_SENSOR_HOST}:{DEFAULT_UDP_SENSOR_PORT}",
                placeholder="127.0.0.1:47830 / COM5 / /dev/ttyUSB0",
                description="UDP host:port or serial device path",
            ),
        )

    def discover(self) -> list[DiscoveredDevice]:
        return [
            DiscoveredDevice(
                provider_id=self.provider_id,
                interface="udp_json",
                channel=f"{DEFAULT_UDP_SENSOR_HOST}:{DEFAULT_UDP_SENSOR_PORT}",
                label=f"UDP Sensor: {DEFAULT_UDP_SENSOR_HOST}:{DEFAULT_UDP_SENSOR_PORT}",
                protocol_hint="external_sensor",
            ),
            DiscoveredDevice(
                provider_id=self.provider_id,
                interface="aem_xseries_can",
                channel=f"0x{AEM_XSERIES_DEFAULT_CAN_ID:03X}",
                label=f"AEM X-Series CAN Wideband (0x{AEM_XSERIES_DEFAULT_CAN_ID:03X})",
                protocol_hint="external_sensor",
            ),
        ]

    def open(self, config: TransportConfig) -> ExternalSensorConnection:
        iface = (config.interface or "udp_json").strip().lower()
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=iface,
            channel=config.channel.strip(),
            bitrate=int(config.bitrate or 0),
            listen_only=True,
            reset_channel=False,
            protocol=iface,
            options=dict(config.options),
        )
        conn = ExternalSensorConnection(
            normalized,
            serial_factory=self._serial_factory,
            socket_factory=self._socket_factory,
        )
        conn.open()
        return conn
