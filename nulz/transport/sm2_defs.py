"""Constants, lazy ``nulz-sm2`` loader, option parsers, and error translation for SM2."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any, Literal

from nulz.model import FrameRecord
from nulz.transport.base import TransportError, UnsupportedProtocolError
from nulz.transport.isotp import IsoTpError, IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

SM2_USB_VID = 0x20A2
SM2_USB_PID = 0x0001
SM2_DEFAULT_KLINE_BAUDRATE = 10_400
SM2_CAN_RX_QUEUE_MAXLEN = 16_384
SM2_TIMESTAMP_SOURCE = (
    "host_monotonic_interpolated (SM2 wire protocol carries no hardware CAN timestamps)"
)
_SM2_MAX_BATCH_SPREAD_S = 0.5
_SM2_FIRST_BATCH_SPREAD_CAP_S = 0.05
_SM2_NOMINAL_CAN_FRAME_BITS = 120.0

SM2_CAN_PIN_PAIR_CHOICES: tuple[tuple[str, str], ...] = (
    ("6 / 14 (Standard OBD CAN)", "6/14"),
    ("3 / 11 (MS-CAN / Alt CAN)", "3/11"),
    ("13 / 12 (Alt CAN)", "13/12"),
    ("12 / 13 (Alt CAN swapped)", "12/13"),
)

SM2_KLINE_PIN_CHOICES: tuple[tuple[str, str], ...] = (
    ("Pin 7 (K) + Pin 15 (L)", "7/15"),
    ("Pin 7 (K-Line only)", "7"),
)

_CAN_PIN_PAIRS: dict[str, tuple[int, int]] = {
    "6/14": (6, 14),
    "3/11": (3, 11),
    "13/12": (13, 12),
    "12/13": (12, 13),
    "1/0": (1, 0),
    "1": (1, 0),
}

_KLINE_ALLOWED_PINS: frozenset[int] = frozenset({1, 2, 3, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15})
_KLINE_PROTOCOLS: frozenset[str] = frozenset({"iso9141", "iso14230", "kline", "kwp2000"})
_PROTOCOL_ALIASES: dict[str, str] = {
    "can": "can",
    "iso15765": "iso15765",
    "iso9141": "iso9141",
    "kline": "iso9141",
    "iso14230": "iso14230",
    "kwp2000": "iso14230",
}

_SM2_UNLOADED: object = object()
_sm2_cache: Any = _SM2_UNLOADED


def _load_sm2() -> Any:  # noqa: ANN401
    """Lazily import ``nulz_sm2`` so core/headless startup does not require USB deps."""
    global _sm2_cache  # noqa: PLW0603
    if _sm2_cache is not _SM2_UNLOADED:
        return _sm2_cache
    try:
        import nulz_sm2  # noqa: PLC0415
    except ImportError:  # pragma: no cover - minimal Qt-only environments
        _sm2_cache = None
    else:
        _sm2_cache = nulz_sm2
    return _sm2_cache


def _require_sm2() -> Any:  # noqa: ANN401
    sm2 = _load_sm2()
    if sm2 is None:
        raise TransportError(
            "nulz-sm2 is not installed; install nulz-sm2 and libusb to use Scanmatik 2 / 2 Pro"
        )
    return sm2


def _parse_int_option(value: Any, default: int) -> int:  # noqa: ANN401
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(text, 0)
    except ValueError as exc:
        raise TransportError(f"invalid integer SM2 option value: {value!r}") from exc


def parse_sm2_can_pins(value: Any) -> tuple[int, int]:  # noqa: ANN401
    """Parse session-only OBD CAN pin pair option (default ``(6, 14)``)."""
    if value is None or value == "":
        return (6, 14)
    if isinstance(value, (tuple, list)) and len(value) == 2:
        if isinstance(value[0], bool) or isinstance(value[1], bool):
            raise TransportError(f"unsupported SM2 CAN pin pair: {value!r}")
        try:
            pair = (int(value[0]), int(value[1]))
        except (TypeError, ValueError) as exc:
            raise TransportError(f"unsupported SM2 CAN pin pair: {value!r}") from exc
        if pair in _CAN_PIN_PAIRS.values():
            return pair
        raise TransportError(f"unsupported SM2 CAN pin pair: {pair!r}")
    text = str(value).strip().replace(" ", "").replace(",", "/").replace(":", "/")
    if text in _CAN_PIN_PAIRS:
        return _CAN_PIN_PAIRS[text]
    raise TransportError(
        f"unsupported SM2 CAN pin pair {value!r}; expected one of 6/14, 3/11, 13/12, 12/13"
    )


def parse_sm2_kline_pins(options: Mapping[str, Any]) -> tuple[int, int, bool]:
    """Resolve K-Line ``(k_pin, l_pin, k_line_only)`` from session options."""
    k_pin = 7
    l_pin = 15
    k_only = False
    raw_pair = options.get("kline_pins")
    if raw_pair is not None and str(raw_pair).strip():
        text = str(raw_pair).strip().replace(" ", "").replace(",", "/").replace(":", "/")
        parts = [p for p in text.split("/") if p]
        try:
            k_pin = int(parts[0], 0)
            if len(parts) == 1 or int(parts[1], 0) == 0:
                l_pin = 0
                k_only = True
            else:
                l_pin = int(parts[1], 0)
                k_only = False
        except (IndexError, ValueError) as exc:
            raise TransportError(f"invalid SM2 kline_pins option: {raw_pair!r}") from exc

    if "k_pin" in options and options["k_pin"] is not None:
        k_pin = _parse_int_option(options["k_pin"], k_pin)
    if "l_pin" in options and options["l_pin"] is not None:
        l_pin = _parse_int_option(options["l_pin"], l_pin)
        k_only = l_pin == 0
    if "k_line_only" in options and options["k_line_only"] is not None:
        k_only = bool(options["k_line_only"])
        if k_only:
            l_pin = 0

    if k_pin not in _KLINE_ALLOWED_PINS or (not k_only and l_pin not in _KLINE_ALLOWED_PINS):
        raise TransportError(f"unsupported SM2 K-Line pins (k={k_pin}, l={l_pin}, k_only={k_only})")
    return k_pin, (0 if k_only else l_pin), k_only


def parse_sm2_channel(channel: str) -> dict[str, Any]:
    """Parse an SM2 channel selector into ``Sm2Device.open`` keyword arguments."""
    text = str(channel or "").strip()
    if not text:
        return {"index": 0}
    if text.lower().startswith("usb:"):
        text = text[4:].strip()
    if ":" in text:
        bus_s, _, addr_s = text.partition(":")
        try:
            return {"bus": int(bus_s.strip(), 0), "address": int(addr_s.strip(), 0)}
        except ValueError as exc:
            raise TransportError(f"invalid SM2 bus:address channel {channel!r}") from exc
    if text.isdigit():
        num = int(text)
        return {"index": num} if num < 100 else {"serial": text}
    return {"serial": text}


def format_sm2_channel_label(channel: str) -> str:
    """Return a human-readable adapter label for an SM2 channel selector."""
    text = str(channel or "").strip()
    if text.lower().startswith("usb:"):
        text = text[4:].strip()
    if not text or text == "0":
        return "Scanmatik 2 / 2 Pro (Auto)"
    if ":" in text:
        return f"Scanmatik 2 / 2 Pro (USB {text})"
    if text.isdigit() and int(text) < 100:
        return f"Scanmatik 2 / 2 Pro (#{int(text)})"
    return f"Scanmatik 2 / 2 Pro (SN {text})"


def _resolve_sm2_protocol(interface: str | None, protocol: str | None) -> str:
    iface_key = (interface or "").strip().lower()
    proto_raw = (protocol or "").strip().lower()
    if iface_key == "sm2":
        iface_key = ""
    if proto_raw == "sm2":
        proto_raw = ""
    if proto_raw in _PROTOCOL_ALIASES and proto_raw != "can" and iface_key in ("", "can"):
        return _PROTOCOL_ALIASES[proto_raw]
    if iface_key in _PROTOCOL_ALIASES:
        return _PROTOCOL_ALIASES[iface_key]
    if not iface_key and proto_raw in _PROTOCOL_ALIASES:
        return _PROTOCOL_ALIASES[proto_raw]
    if not iface_key and not proto_raw:
        return "can"
    raise UnsupportedProtocolError(
        f"unsupported SM2 protocol/interface: {(iface_key or proto_raw)!r}"
    )


def _is_sm2_timeout(exc: Exception) -> bool:
    sm2 = _load_sm2()
    if sm2 is not None and isinstance(exc, sm2.Sm2TimeoutError):
        return True
    return type(exc).__name__ == "Sm2TimeoutError"


def _is_sm2_disconnect_error(exc: Exception) -> bool:
    sm2 = _load_sm2()
    if sm2 is not None and isinstance(exc, sm2.Sm2DisconnectedError):
        return True
    return type(exc).__name__ == "Sm2DisconnectedError"


def _is_sm2_usb_io_error(exc: Exception) -> bool:
    sm2 = _load_sm2()
    io_cls = getattr(sm2, "Sm2UsbIoError", None) if sm2 is not None else None
    if isinstance(io_cls, type) and isinstance(exc, io_cls):
        return True
    return type(exc).__name__ == "Sm2UsbIoError"


def _is_sm2_recoverable_io_error(exc: Exception) -> bool:
    return _is_sm2_usb_io_error(exc) and bool(getattr(exc, "recovered", False))


def _is_sm2_terminal_device_error(exc: Exception) -> bool:
    if _is_sm2_disconnect_error(exc):
        return True
    return _is_sm2_usb_io_error(exc) and not _is_sm2_recoverable_io_error(exc)


def _is_sm2_transient_exception(exc: Exception) -> bool:
    return _is_sm2_timeout(exc) or _is_sm2_recoverable_io_error(exc)


def _is_sm2_protocol_error(exc: Exception) -> bool:
    sm2 = _load_sm2()
    if sm2 is not None and isinstance(exc, sm2.Sm2ProtocolError):
        return True
    return type(exc).__name__ == "Sm2ProtocolError"


def _format_sm2_error_detail(exc: Exception) -> str:
    text = str(exc)
    if _is_sm2_recoverable_io_error(exc):
        return text
    low = text.lower()
    if ("errno 5" in low or "input/output error" in low) and "reconnect" not in low:
        return (
            f"{text}. Transient USB bulk I/O error; verify the USB cable and "
            "12V OBD power on pin 16, then reconnect the adapter."
        )
    return text


def _translate_sm2_error(exc: Exception, *, isotp: bool = False) -> Exception:
    if isinstance(exc, (TransportError, IsoTpError)):
        return exc
    if _is_sm2_timeout(exc):
        return IsoTpTimeoutError(str(exc)) if isotp else TransportError(str(exc))
    if isotp and _is_sm2_protocol_error(exc):
        return IsoTpError(str(exc))
    return TransportError(_format_sm2_error_detail(exc))


def _pace_interval(floor: float, end: float, count: int) -> list[float]:
    dt = end - floor
    if dt <= 0.0:
        return [end] * count
    step = dt / count
    return [end if idx == count - 1 else floor + step * (idx + 1) for idx in range(count)]


def _compute_legacy_batch_monos(
    count: int,
    *,
    prev_poll_mono: float | None,
    last_emitted_mono: float | None,
    end: float,
    bitrate: int,
) -> list[float]:
    if prev_poll_mono is not None and 0.0 < (end - prev_poll_mono) <= _SM2_MAX_BATCH_SPREAD_S:
        floor = (
            prev_poll_mono if last_emitted_mono is None else max(prev_poll_mono, last_emitted_mono)
        )
        return _pace_interval(floor, end, count)
    nominal = _SM2_NOMINAL_CAN_FRAME_BITS / max(10_000, int(bitrate))
    max_span = _SM2_FIRST_BATCH_SPREAD_CAP_S
    if prev_poll_mono is not None:
        max_span = min(max_span, max(0.0, end - prev_poll_mono))
    if last_emitted_mono is not None:
        max_span = min(max_span, max(0.0, end - last_emitted_mono))
    span = min(nominal * (count - 1), max_span)
    if span <= 0.0:
        return [end] * count
    if last_emitted_mono is not None and (end - span) <= last_emitted_mono:
        return _pace_interval(last_emitted_mono, end, count)
    start = end - span
    step = span / (count - 1)
    return [end if idx == count - 1 else start + step * idx for idx in range(count)]


def _pace_batch_timestamps(
    frames: Sequence[Any],
    *,
    prev_poll_mono: float | None,
    last_emitted_mono: float | None,
    now_mono: float,
    bitrate: int,
) -> tuple[list[tuple[float, float]], float, float]:
    """Resolve per-frame ``(timestamp_s, received_monotonic)`` without batch quantization."""
    count = len(frames)
    if count == 0:
        end = max(now_mono, last_emitted_mono) if last_emitted_mono is not None else now_mono
        return [], end, end if last_emitted_mono is None else max(last_emitted_mono, end)

    parsed_monos: list[float] = []
    for frame in frames:
        raw_m = getattr(frame, "monotonic_s", None)
        if not isinstance(raw_m, (int, float)) or isinstance(raw_m, bool):
            parsed_monos.clear()
            break
        parsed_monos.append(float(raw_m))
    if len(parsed_monos) == count:
        floor = last_emitted_mono
        resolved: list[tuple[float, float]] = []
        for frame, mono_val in zip(frames, parsed_monos, strict=True):
            clamped = floor if floor is not None and mono_val < floor else mono_val
            floor = clamped
            ts_val = float(getattr(frame, "timestamp_s", 0.0) or 0.0)
            if clamped > mono_val and ts_val > 0.0:
                ts_val += clamped - mono_val
            resolved.append((ts_val, clamped))
        end_mono = resolved[-1][1]
        return resolved, end_mono, end_mono

    end = max(now_mono, last_emitted_mono) if last_emitted_mono is not None else now_mono
    if count == 1:
        ts0 = float(getattr(frames[0], "timestamp_s", 0.0) or 0.0)
        return [(ts0, end)], end, end

    monos = _compute_legacy_batch_monos(
        count,
        prev_poll_mono=prev_poll_mono,
        last_emitted_mono=last_emitted_mono,
        end=end,
        bitrate=bitrate,
    )
    raw_ts = [float(getattr(frame, "timestamp_s", 0.0) or 0.0) for frame in frames]
    all_same_ts = len(set(raw_ts)) == 1 and raw_ts[0] > 0.0
    pairs = [
        ((ts_val - (end - mono_val)) if all_same_ts else ts_val, mono_val)
        for ts_val, mono_val in zip(raw_ts, monos, strict=True)
    ]
    return pairs, end, end


def _sm2_frames_to_records(
    frames: Sequence[Any],
    *,
    prev_poll_mono: float | None,
    last_emitted_mono: float | None,
    now_mono: float,
    bitrate: int,
) -> tuple[list[FrameRecord], float | None, float | None]:
    """Convert raw SM2 CAN frames (filtering status events) to paced ``FrameRecord`` objects."""
    bus_frames = [f for f in frames if not getattr(f, "is_status_event", False)]
    if not bus_frames:
        poll_mono = max(now_mono, last_emitted_mono) if last_emitted_mono is not None else now_mono
        return [], poll_mono, last_emitted_mono
    pairs, batch_mono, emitted_mono = _pace_batch_timestamps(
        bus_frames,
        prev_poll_mono=prev_poll_mono,
        last_emitted_mono=last_emitted_mono,
        now_mono=now_mono,
        bitrate=bitrate,
    )
    records = [
        FrameRecord(
            arbitration_id=int(frame.arbitration_id),
            data=(payload := bytes(frame.data)),
            timestamp=ts,
            received_monotonic=mono,
            is_extended_id=bool(getattr(frame, "is_extended_id", False)),
            is_remote_frame=False,
            is_error_frame=False,
            dlc=len(payload),
        )
        for frame, (ts, mono) in zip(bus_frames, pairs, strict=True)
    ]
    return records, batch_mono, emitted_mono


def _build_sm2_tx_frame(  # noqa: PLR0913
    can_id: int,
    data: bytes,
    *,
    is_extended_id: bool,
    is_remote_frame: bool,
    fd_data_bitrate: int,
    bus_idx: int,
) -> Any:  # noqa: ANN401
    if is_remote_frame:
        raise TransportError("SM2 CAN does not support remote frames")
    sm2 = _require_sm2()
    raw = bytes(data)
    is_fd = fd_data_bitrate > 0
    if not is_fd and len(raw) > 8:
        raise TransportError(f"classic CAN payload length {len(raw)} exceeds 8 bytes")
    return sm2.Sm2CanFrame(
        arbitration_id=int(can_id),
        data=raw,
        is_extended_id=bool(is_extended_id),
        is_fd=is_fd,
        bitrate_switch=is_fd,
        bus_idx=bus_idx,
    )


def _build_hw_can_filters(raw_filters: Any) -> list[Any] | None:  # noqa: ANN401
    if not raw_filters:
        return None
    sm2 = _require_sm2()
    out: list[Any] = []
    for entry in raw_filters:
        if isinstance(entry, sm2.CanFilter):
            out.append(entry)
            continue
        if isinstance(entry, dict):
            can_id = int(entry["can_id"])
            can_mask = int(entry["can_mask"])
            ext_opt = entry.get("extended")
            if ext_opt is None:
                masked = can_id & can_mask
                if masked <= 0x7FF:
                    out.append(
                        sm2.CanFilter(
                            filter_type=sm2.CanFilterType.PASS,
                            mask_id=can_mask & 0x7FF,
                            pattern_id=masked & 0x7FF,
                            is_extended_id=False,
                        )
                    )
                out.append(
                    sm2.CanFilter(
                        filter_type=sm2.CanFilterType.PASS,
                        mask_id=can_mask & 0x1FFFFFFF,
                        pattern_id=masked & 0x1FFFFFFF,
                        is_extended_id=True,
                    )
                )
            else:
                is_ext = bool(ext_opt)
                id_mask = 0x1FFFFFFF if is_ext else 0x7FF
                out.append(
                    sm2.CanFilter(
                        filter_type=sm2.CanFilterType.PASS,
                        mask_id=can_mask & id_mask,
                        pattern_id=(can_id & can_mask) & id_mask,
                        is_extended_id=is_ext,
                    )
                )
            continue
        raise TransportError(f"unsupported SM2 CAN filter entry: {entry!r}")
    return out


def _parse_kline_parity(raw: object) -> Literal["none", "odd", "even"]:
    parity_raw = str(raw or "none").strip().lower()
    if parity_raw == "none":
        return "none"
    if parity_raw == "odd":
        return "odd"
    if parity_raw == "even":
        return "even"
    raise TransportError(f"unsupported SM2 K-Line parity: {parity_raw!r}")


def _clear_sm2_can_rx_fifo(dev: Any, bus_idx: int) -> None:  # noqa: ANN401
    sm2 = _load_sm2()
    if sm2 is None:
        return
    mask = (
        sm2.FifoClearMask.CAN0_RX,
        sm2.FifoClearMask.CAN1_RX,
        sm2.FifoClearMask.CAN2_RX,
    )[bus_idx % 3]
    with contextlib.suppress(Exception):
        dev.clear_fifos(mask)


def _release_sm2_device(  # noqa: PLR0913
    dev: Any,  # noqa: ANN401
    *,
    owns: bool,
    was_vprog: bool,
    was_term: bool,
    was_configured: bool,
    proto: str,
    bus_idx: int,
) -> None:
    if was_vprog:
        with contextlib.suppress(Exception):
            dev.disable_programming_voltage()
    if owns:
        with contextlib.suppress(Exception):
            dev.close()
    elif was_configured and proto in ("can", "iso15765"):
        if was_term:
            with contextlib.suppress(Exception):
                dev.set_can_termination(enabled=False)
        with contextlib.suppress(Exception):
            dev.disable_can(bus_idx)
    elif was_configured and proto in _KLINE_PROTOCOLS:
        with contextlib.suppress(Exception):
            dev.disable_kline()


def _poll_legacy_can_shuttle(
    shuttle: Any,  # noqa: ANN401
    bus_idx: int,
    timeout_val: float,
    enqueue_frames: Any,  # noqa: ANN401
    pop_frame: Callable[[], FrameRecord | None],
) -> FrameRecord | None:
    deadline = time.monotonic() + timeout_val
    while True:
        rem = 0.0 if timeout_val == 0.0 else max(0.0, deadline - time.monotonic())
        try:
            _status, polled = shuttle(bus_idx, (), max_rx_frames=256, timeout_s=max(0.5, rem))
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc
        enqueue_frames(polled, use_prev_poll=True)
        frame = pop_frame()
        if frame is not None:
            return frame
        if timeout_val == 0.0:
            return None
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return None
        time.sleep(min(0.002, rem))


def _poll_legacy_can(
    dev: Any,  # noqa: ANN401
    bus_idx: int,
    timeout_val: float,
    enqueue_frames: Any,  # noqa: ANN401
    pop_frame: Callable[[], FrameRecord | None],
) -> FrameRecord | None:
    """Poll CAN frames on legacy ``nulz-sm2`` devices without ``open_can_stream``."""
    shuttle = getattr(dev, "can_shuttle", None)
    if callable(shuttle):
        return _poll_legacy_can_shuttle(shuttle, bus_idx, timeout_val, enqueue_frames, pop_frame)
    deadline = time.monotonic() + timeout_val
    while True:
        rem = 0.0 if timeout_val == 0.0 else max(0.0, deadline - time.monotonic())
        try:
            polled = dev.recv_can_frames(bus_idx, max_frames=256, timeout_s=rem)
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc
        enqueue_frames(polled, use_prev_poll=(rem == 0.0))
        frame = pop_frame()
        if frame is not None:
            return frame
        if timeout_val == 0.0 or time.monotonic() >= deadline or not polled:
            return None


__all__ = [
    "SM2_CAN_PIN_PAIR_CHOICES",
    "SM2_CAN_RX_QUEUE_MAXLEN",
    "SM2_DEFAULT_KLINE_BAUDRATE",
    "SM2_KLINE_PIN_CHOICES",
    "SM2_TIMESTAMP_SOURCE",
    "SM2_USB_PID",
    "SM2_USB_VID",
    "_KLINE_PROTOCOLS",
    "_build_hw_can_filters",
    "_build_sm2_tx_frame",
    "_clear_sm2_can_rx_fifo",
    "_is_sm2_disconnect_error",
    "_is_sm2_recoverable_io_error",
    "_is_sm2_terminal_device_error",
    "_is_sm2_timeout",
    "_is_sm2_transient_exception",
    "_load_sm2",
    "_pace_batch_timestamps",
    "_parse_int_option",
    "_parse_kline_parity",
    "_poll_legacy_can",
    "_release_sm2_device",
    "_require_sm2",
    "_resolve_sm2_protocol",
    "_sm2_frames_to_records",
    "_translate_sm2_error",
    "format_sm2_channel_label",
    "parse_sm2_can_pins",
    "parse_sm2_channel",
    "parse_sm2_kline_pins",
]
