"""Cross-platform, toolkit-free locale detection for product analytics."""

from __future__ import annotations

import contextlib
import ctypes
import locale
import os
import plistlib
import re
import sys
from pathlib import Path

_CF_STRING_ENCODING_UTF8 = 0x08000100
_LOCALE_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8}){0,3}$")
_IGNORED_LOCALES = frozenset({"", "c", "posix", "utf-8", "utf8"})
_LOCALE_ENV_VARS = ("LC_ALL", "LC_MESSAGES", "LC_CTYPE", "LANG")
_MACOS_CF_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"


def normalize_locale(raw: str | None) -> str:
    """Normalize a locale tag (strip encoding/modifiers) or return ``''`` if unusable."""
    if raw is None or not raw:
        return ""
    cleaned = raw.strip()
    if "@" in cleaned:
        cleaned = cleaned.split("@", 1)[0]
    if "." in cleaned:
        cleaned = cleaned.split(".", 1)[0]
    cleaned = cleaned.strip()
    if not cleaned or len(cleaned) > 64:
        return ""
    if cleaned.lower() in _IGNORED_LOCALES:
        return ""
    if not _LOCALE_TAG_RE.match(cleaned):
        return ""
    return cleaned


def _detect_env_locale() -> str:
    for key in _LOCALE_ENV_VARS:
        loc = normalize_locale(os.environ.get(key))
        if loc:
            return loc
    language = os.environ.get("LANGUAGE", "")
    if language:
        first = language.split(":", 1)[0]
        loc = normalize_locale(first)
        if loc:
            return loc
    return ""


def _detect_macos_cf_locale() -> str:
    """Query macOS CoreFoundation ``CFLocaleCopyCurrent()`` in-process."""
    try:
        cf = ctypes.CDLL(_MACOS_CF_PATH)
        cf.CFLocaleCopyCurrent.argtypes = []
        cf.CFLocaleCopyCurrent.restype = ctypes.c_void_p
        cf.CFLocaleGetIdentifier.argtypes = [ctypes.c_void_p]
        cf.CFLocaleGetIdentifier.restype = ctypes.c_void_p
        cf.CFStringGetCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_long,
            ctypes.c_uint32,
        ]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        cf_locale = cf.CFLocaleCopyCurrent()
        if not cf_locale:
            return ""
        try:
            cf_ident = cf.CFLocaleGetIdentifier(cf_locale)
            if not cf_ident:
                return ""
            buf = ctypes.create_string_buffer(128)
            ok = cf.CFStringGetCString(cf_ident, buf, len(buf), _CF_STRING_ENCODING_UTF8)
            if not ok:
                return ""
            return normalize_locale(buf.value.decode("utf-8", errors="ignore"))
        finally:
            cf.CFRelease(cf_locale)
    except Exception:  # noqa: BLE001
        return ""


def _detect_macos_plist_locale(plist_path: Path | None = None) -> str:
    """Fallback to macOS ``.GlobalPreferences.plist`` when CoreFoundation is unavailable."""
    target = (
        plist_path
        if plist_path is not None
        else Path.home() / "Library" / "Preferences" / ".GlobalPreferences.plist"
    )
    try:
        with target.open("rb") as fh:
            data = plistlib.load(fh)
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""
    apple_locale = data.get("AppleLocale")
    if isinstance(apple_locale, str):
        loc = normalize_locale(apple_locale)
        if loc:
            return loc
    apple_langs = data.get("AppleLanguages")
    if isinstance(apple_langs, list):
        for entry in apple_langs:
            if isinstance(entry, str):
                loc = normalize_locale(entry)
                if loc:
                    return loc
    return ""


def _detect_windows_locale() -> str:
    """Query ``GetUserDefaultLocaleName`` when ``locale.getlocale()`` returns empty on Windows."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(85)
        length = int(windll.kernel32.GetUserDefaultLocaleName(buf, len(buf)))
        if length > 0:
            return normalize_locale(buf.value)
    except Exception:  # noqa: BLE001
        return ""
    return ""


def detect_locale() -> str:
    """Detect the host user locale without importing Qt or spawning subprocesses."""
    with contextlib.suppress(ValueError, TypeError, OSError):
        loc, _enc = locale.getlocale()
        normalized = normalize_locale(str(loc) if loc is not None else "")
        if normalized:
            return normalized

    env_loc = _detect_env_locale()
    if env_loc:
        return env_loc

    if sys.platform == "darwin":
        cf_loc = _detect_macos_cf_locale()
        if cf_loc:
            return cf_loc
        plist_loc = _detect_macos_plist_locale()
        if plist_loc:
            return plist_loc

    if sys.platform == "win32":
        win_loc = _detect_windows_locale()
        if win_loc:
            return win_loc

    return "unknown"


__all__ = ["detect_locale", "normalize_locale"]
