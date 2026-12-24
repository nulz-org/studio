"""Constants, lazy ``nulz-sm2`` loader, option parsers, and error translation for SM2."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nulz.transport.base import TransportError, UnsupportedProtocolError
from nulz.transport.isotp import IsoTpError, IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Mapping

SM2_USB_VID = 0x20A2
SM2_USB_PID = 0x0001
SM2_DEFAULT_KLINE_BAUDRATE = 10_400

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


def _is_sm2_protocol_error(exc: Exception) -> bool:
    sm2 = _load_sm2()
    if sm2 is not None and isinstance(exc, sm2.Sm2ProtocolError):
        return True
    return type(exc).__name__ == "Sm2ProtocolError"


def _translate_sm2_error(exc: Exception, *, isotp: bool = False) -> Exception:
    if isinstance(exc, (TransportError, IsoTpError)):
        return exc
    if _is_sm2_timeout(exc):
        return IsoTpTimeoutError(str(exc)) if isotp else TransportError(str(exc))
    if isotp and _is_sm2_protocol_error(exc):
        return IsoTpError(str(exc))
    return TransportError(str(exc))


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


__all__ = [
    "SM2_CAN_PIN_PAIR_CHOICES",
    "SM2_DEFAULT_KLINE_BAUDRATE",
    "SM2_KLINE_PIN_CHOICES",
    "SM2_USB_PID",
    "SM2_USB_VID",
    "_KLINE_PROTOCOLS",
    "_build_hw_can_filters",
    "_is_sm2_timeout",
    "_load_sm2",
    "_parse_int_option",
    "_require_sm2",
    "_resolve_sm2_protocol",
    "_translate_sm2_error",
    "format_sm2_channel_label",
    "parse_sm2_can_pins",
    "parse_sm2_channel",
    "parse_sm2_kline_pins",
]
