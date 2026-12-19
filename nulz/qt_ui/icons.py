"""HiDPI-aware SVG vector icon renderer for the PySide6 workbench."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import struct
import sys

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from tools.can_dashboard import PRODUCT_SLUG

APP_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">'
    "<defs>"
    '<linearGradient id="shellBg" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0%" stop-color="#222a36"/>'
    '<stop offset="48%" stop-color="#121720"/>'
    '<stop offset="100%" stop-color="#090c11"/>'
    "</linearGradient>"
    '<linearGradient id="bezelGrad" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0%" stop-color="#52627a" stop-opacity="0.85"/>'
    '<stop offset="50%" stop-color="#273244" stop-opacity="0.65"/>'
    '<stop offset="100%" stop-color="#111722" stop-opacity="0.9"/>'
    "</linearGradient>"
    '<radialGradient id="dialFace" cx="50%" cy="42%" r="58%">'
    '<stop offset="0%" stop-color="#17202d"/>'
    '<stop offset="72%" stop-color="#0d121a"/>'
    '<stop offset="100%" stop-color="#070a0f"/>'
    "</radialGradient>"
    '<linearGradient id="tachArc" x1="0" y1="1" x2="1" y2="0">'
    '<stop offset="0%" stop-color="#0284c7"/>'
    '<stop offset="55%" stop-color="#38bdf8"/>'
    '<stop offset="100%" stop-color="#7dd3fc"/>'
    "</linearGradient>"
    '<linearGradient id="redArc" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0%" stop-color="#fb923c"/>'
    '<stop offset="100%" stop-color="#ef4444"/>'
    "</linearGradient>"
    '<linearGradient id="hubCap" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0%" stop-color="#f1f5f9"/>'
    '<stop offset="100%" stop-color="#94a3b8"/>'
    "</linearGradient>"
    '<linearGradient id="needleGrad" x1="0" y1="1" x2="1" y2="0">'
    '<stop offset="0%" stop-color="#cbd5e1"/>'
    '<stop offset="100%" stop-color="#ffffff"/>'
    "</linearGradient>"
    "</defs>"
    # Apple HIG macOS squircle shell (824x824 inset inside 1024x1024)
    '<rect x="100" y="100" width="824" height="824" rx="186" fill="url(#shellBg)" '
    'stroke="url(#bezelGrad)" stroke-width="14"/>'
    # Recessed precision instrument dial
    '<circle cx="512" cy="516" r="322" fill="url(#dialFace)" stroke="#233044" stroke-width="10"/>'
    '<circle cx="512" cy="516" r="306" fill="none" stroke="#0c1018" stroke-width="8"/>'
    # Full 270-degree dark recessed tachometer track
    '<path d="M 336.6 691.4 A 248 248 0 1 1 687.4 691.4" fill="none" '
    'stroke="#1b2534" stroke-width="46" stroke-linecap="round"/>'
    # Luminous cyan-to-sky active sweep (135 deg -> 344 deg)
    '<path d="M 336.6 691.4 A 248 248 0 1 1 750.4 447.6" fill="none" '
    'stroke="url(#tachArc)" stroke-width="44" stroke-linecap="round"/>'
    # Redline zone (364 deg -> 405 deg) with crisp break
    '<path d="M 759.4 533.3 A 248 248 0 0 1 687.4 691.4" fill="none" '
    'stroke="url(#redArc)" stroke-width="44" stroke-linecap="round"/>'
    # Precision radial tick marks inside dial
    '<g stroke="#64748b" stroke-width="10" stroke-linecap="round">'
    '<line x1="376.2" y1="651.8" x2="393.2" y2="634.8"/>'
    '<line x1="323.7" y1="553.5" x2="347.2" y2="548.8"/>'
    '<line x1="334.6" y1="442.5" x2="356.8" y2="451.7"/>'
    '<line x1="405.3" y1="356.4" x2="418.7" y2="376.3"/>'
    '<line x1="512.0" y1="324.0" x2="512.0" y2="348.0"/>'
    '<line x1="618.7" y1="356.4" x2="605.3" y2="376.3"/>'
    '<line x1="689.4" y1="442.5" x2="667.2" y2="451.7"/>'
    "</g>"
    '<g stroke="#f87171" stroke-width="10" stroke-linecap="round">'
    '<line x1="700.3" y1="553.5" x2="676.8" y2="548.8"/>'
    '<line x1="647.8" y1="651.8" x2="630.8" y2="634.8"/>'
    "</g>"
    # Tapered motorsport needle pointing toward high RPM (324 deg)
    '<polygon points="706,375 524,533 458,555 500,499" fill="url(#needleGrad)"/>'
    # Precision machined center hub + cyan jewel
    '<circle cx="512" cy="516" r="44" fill="#1e293b" stroke="#475569" stroke-width="8"/>'
    '<circle cx="512" cy="516" r="28" fill="url(#hubCap)"/>'
    '<circle cx="512" cy="516" r="12" fill="#38bdf8"/>'
    # Geometric VQ monogram in lower open mouth (font-independent vector paths)
    '<path d="M 432 678 L 464 748 L 496 678" fill="none" stroke="#94a3b8" '
    'stroke-width="18" stroke-linecap="round" stroke-linejoin="round"/>'
    '<circle cx="554" cy="713" r="34" fill="none" stroke="#94a3b8" stroke-width="18"/>'
    '<path d="M 566 728 L 594 754" fill="none" stroke="#38bdf8" '
    'stroke-width="18" stroke-linecap="round"/>'
    "</svg>"
)

TRAY_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
    'fill="none" stroke="#000000" stroke-width="2.1" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M 4.6 17.4 A 9.2 9.2 0 1 1 19.4 17.4"/>'
    '<path d="M 12 13 L 17.2 8.2"/>'
    '<circle cx="12" cy="13" r="1.8" fill="#000000" stroke="none"/>'
    '<path d="M 7.5 19.5 L 16.5 19.5" stroke-width="1.8"/>'
    "</svg>"
)


SVG_SHAPES: dict[str, str] = {
    "plug": '<path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z"/>',
    "plugOff": '<path d="M9 8V2"/><path d="M15 8V2"/><path d="M6 8h2.5"/><path d="M13 8h5v5a4 4 0 0 1-.8 2.4"/><path d="M14.5 17H10a4 4 0 0 1-4-4V8"/><path d="M12 22v-5"/><path d="M3 3l18 18"/>',
    "streamPlay": '<polygon points="7,4.5 20,12 7,19.5" fill="currentColor" stroke="none"/>',
    "streamStop": '<rect x="6" y="6" width="12" height="12" rx="1.8" fill="currentColor" stroke="none"/>',
    "rec": '<circle cx="12" cy="12" r="5.2" fill="currentColor" stroke="none"/>',
    "mark": '<path d="M6 3h12v18l-6-4.5L6 21V3z"/>',
    "replay": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/><polygon points="10,11.5 16,15 10,18.5" fill="currentColor" stroke="none"/>',
    "gear": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    "channels": '<path d="M3 4h18v16H3z M9 4v16 M12 9h6 M12 13h6 M12 17h4"/>',
    "dynPage": '<path d="M4 5h16v5H4z M4 14h7v5H4z M15 14h5v5h-5z"/>',
    "clock": '<path d="M12 6v6l4 2"/><circle cx="12" cy="12" r="9"/>',
    "check": '<path d="M4 12l5 5L20 6"/>',
    "warn": '<path d="M12 3L2 20h20z M12 9v4m0 3v.2"/>',
    "down": '<path d="M6 9l6 6 6-6"/>',
    "up": '<path d="M6 15l6-6 6 6"/>',
    "right": '<path d="M9 6l6 6-6 6"/>',
    "close": '<path d="M5 5l14 14M19 5L5 19"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "ellipsis": '<circle cx="6" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="18" cy="12" r="1.4" fill="currentColor" stroke="none"/>',
    "play": '<polygon points="7.5,4.5 19.5,12 7.5,19.5" fill="currentColor" stroke="none"/>',
    "pause": '<rect x="6.5" y="4.5" width="3.8" height="15" rx="0.8" fill="currentColor" stroke="none"/><rect x="13.7" y="4.5" width="3.8" height="15" rx="0.8" fill="currentColor" stroke="none"/>',
    "loop": '<path d="M17 2l4 4-4 4"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><path d="M7 22l-4-4 4-4"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>',
    "events": '<path d="M9 6h11"/><path d="M9 12h11"/><path d="M9 18h11"/><circle cx="4.5" cy="6" r="1.15" fill="currentColor" stroke="none"/><circle cx="4.5" cy="12" r="1.15" fill="currentColor" stroke="none"/><circle cx="4.5" cy="18" r="1.15" fill="currentColor" stroke="none"/>',
    "export": '<path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M4 17v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/>',
    "exportUp": '<path d="M12 15V3"/><path d="M7 8l5-5 5 5"/><path d="M4 17v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/>',
    "folderOpen": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v1H3z"/><path d="M3 10h18l-1.4 8.5a1.5 1.5 0 0 1-1.5 1.5H5.9a1.5 1.5 0 0 1-1.5-1.5z"/>',
    "health": '<path d="M3 19v-4m5 4v-8m5 8V7m5 12V3"/>',
    "chip": '<path d="M5 5h14v14H5z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/>',
    "compare": '<path d="M16 3l4 4-4 4"/><path d="M20 7H9"/><path d="M8 21l-4-4 4-4"/><path d="M4 17h11"/>',
    "diff": '<path d="M12 4v8"/><path d="M8 8h8"/><path d="M8 18h8"/>',
    "defs": '<path d="M4 4h11l5 5v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1z"/><path d="M14 4v5h5"/><path d="M8 13h8"/><path d="M8 17h5"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4"/><circle cx="12" cy="8" r="0.8" fill="currentColor" stroke="none"/>',
    "grid3d": '<rect x="3" y="4" width="18" height="16" rx="1.5"/><path d="M3 9.5h18"/><path d="M3 14.5h18"/><path d="M9 4v16"/><path d="M15 4v16"/>',
    "curve2d": '<path d="M4 19V5"/><path d="M4 19h16"/><path d="M6 16c3-1 4-8 7-8s4 4 7 2"/>',
    "param": '<path d="M4 7h16"/><circle cx="9" cy="7" r="2.2" fill="currentColor"/><path d="M4 17h16"/><circle cx="15" cy="17" r="2.2" fill="currentColor"/>',
    "fx": '<path d="M5 18l2-11a3 3 0 0 1 3-2h1.5"/><path d="M4 11h6"/><path d="M13 11l6 7"/><path d="M19 11l-6 7"/>',
    "revert": '<path d="M3 10a9 9 0 1 0 3-6.7L3 6"/><path d="M3 2v4h4"/>',
    "sparkle": '<path d="M12 3.5l2.2 6.3L20.5 12l-6.3 2.2L12 20.5l-2.2-6.3L3.5 12l6.3-2.2z"/>',
    "crosshair": '<circle cx="12" cy="12" r="6"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/><circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/>',
    "camera": '<path d="M4 7h3l1.6-2h6.8L17 7h3a1.5 1.5 0 0 1 1.5 1.5v10A1.5 1.5 0 0 1 20 20H4a1.5 1.5 0 0 1-1.5-1.5v-10A1.5 1.5 0 0 1 4 7z"/><circle cx="12" cy="13.2" r="3.4"/>',
    "paperclip": '<path d="M21.4 11.1l-8.5 8.5a5 5 0 0 1-7.1-7.1l9.2-9.2a3.3 3.3 0 0 1 4.7 4.7l-9.2 9.2a1.7 1.7 0 0 1-2.4-2.4l8.5-8.5"/>',
    "compact": '<path d="M4 12h16"/><path d="M12 3v6M9.5 6.5L12 9l2.5-2.5"/><path d="M12 21v-6M9.5 17.5L12 15l2.5 2.5"/>',
    "send": '<path d="M21 3L10 14"/><path d="M21 3l-7 18-4-7-7-4z"/>',
    "arrowDown": '<path d="M12 5v14"/><path d="M6.5 13.5L12 19l5.5-5.5"/>',
    "chevronRight": '<path d="M9 6l6 6-6 6"/>',
    "chevronDown": '<path d="M6 9l6 6 6-6"/>',
    "notes": '<path d="M5 6h14"/><path d="M5 12h14"/><path d="M5 18h9"/>',
    "pencil": '<path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/>',
    "image": '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5" fill="currentColor" stroke="none"/><path d="M21 15l-5-5L5 20"/>',
    "wrench": '<path d="M14.7 6.3a4.5 4.5 0 0 0-5.8 5.8L4 17a2 2 0 1 0 2.8 2.8l4.9-4.9a4.5 4.5 0 0 0 5.8-5.8l-2.6 2.6-2.8-2.8z"/>',
    "pin": '<path d="M12 16v6"/><path d="M8 4h8"/><path d="M9 4v5.5L6.5 14v2h11v-2L15 9.5V4"/>',
    "pinTilted": '<path d="M15.5 4.5l4 4"/><path d="M16.5 5.5l-4 4-3.8-.8-1.7 1.7 6.6 6.6 1.7-1.7-.8-3.8 4-4"/><path d="M10.3 13.7L5 19"/>',
}


def svg_document(name: str, color: str) -> bytes:
    """Build a standalone 24x24 SVG document tinted with ``color``."""
    if name not in SVG_SHAPES:
        raise KeyError(f"unknown icon: {name!r}")
    body = SVG_SHAPES[name].replace("currentColor", color)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="1.65" '
        f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    )
    return svg.encode("utf-8")


@lru_cache(maxsize=512)
def _render_pixmap_cached(name: str, color: str, size: int, scale: int, opacity: float = 1.0) -> QPixmap:
    pixel_size = max(1, int(size) * max(1, int(scale)))
    pixmap = QPixmap(pixel_size, pixel_size)
    pixmap.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(svg_document(name, color)))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if opacity < 1.0:
        painter.setOpacity(opacity)
    renderer.render(painter, QRectF(0.0, 0.0, float(pixel_size), float(pixel_size)))
    painter.end()
    pixmap.setDevicePixelRatio(float(max(1, int(scale))))
    return pixmap


def render_pixmap(name: str, color: str, size: int = 16, dpr: float = 2.0) -> QPixmap:
    """Render an SVG icon into a cached HiDPI QPixmap."""
    scale = max(1, int(round(dpr)))
    return _render_pixmap_cached(name, color, int(size), scale, 1.0)


def render_icon(name: str, color: str, size: int = 16) -> QIcon:
    """Build a HiDPI QIcon carrying 1x and 2x pixmaps for Normal and Disabled modes."""
    icon = QIcon()
    icon.addPixmap(render_pixmap(name, color, size=size, dpr=1.0), QIcon.Mode.Normal)
    icon.addPixmap(render_pixmap(name, color, size=size, dpr=2.0), QIcon.Mode.Normal)
    icon.addPixmap(_render_pixmap_cached(name, color, int(size), 1, 0.28), QIcon.Mode.Disabled)
    icon.addPixmap(_render_pixmap_cached(name, color, int(size), 2, 0.28), QIcon.Mode.Disabled)
    return icon


def app_icon_svg_bytes() -> bytes:
    """Return the unified dashboard application icon SVG payload."""
    return APP_ICON_SVG.encode("utf-8")


@lru_cache(maxsize=16)
def render_app_icon_pixmap(size: int = 256) -> QPixmap:
    """Render the unified application icon into a square transparent QPixmap."""
    px = max(16, int(size))
    pixmap = QPixmap(px, px)
    pixmap.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(app_icon_svg_bytes()))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
    painter.end()
    return pixmap


@lru_cache(maxsize=1)
def render_app_icon() -> QIcon:
    """Return the cached multi-resolution unified QIcon for windows, Dock, and notifications."""
    icon = QIcon()
    for sz in (16, 32, 48, 64, 128, 256, 512):
        icon.addPixmap(render_app_icon_pixmap(sz))
    return icon


@lru_cache(maxsize=1)
def render_tray_icon() -> QIcon:
    """Return a crisp monochrome template tray icon on macOS, or the full-color app icon elsewhere."""
    if sys.platform != "darwin":
        return render_app_icon()
    icon = QIcon()
    svg_data = QByteArray(TRAY_ICON_SVG.encode("utf-8"))
    renderer = QSvgRenderer(svg_data)
    for pt_size, dpr in ((18, 1), (18, 2)):
        px = pt_size * dpr
        pm = QPixmap(px, px)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
        painter.end()
        pm.setDevicePixelRatio(float(dpr))
        icon.addPixmap(pm)
    icon.setIsMask(True)
    return icon


def render_app_icon_png(size: int) -> bytes:
    """Render the unified app icon at ``size``x``size`` into PNG bytes (headless-safe QImage)."""
    px = max(16, int(size))
    image = QImage(px, px, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    renderer = QSvgRenderer(QByteArray(app_icon_svg_bytes()))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
    painter.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buf, "PNG")
    buf.close()
    return bytes(buf.data())


def build_icns_bytes(png_by_size: dict[int, bytes]) -> bytes:
    """Pack PNG images into a valid macOS ICNS container using PNG-native OSTypes only (stdlib-only).

    Avoids legacy ``icp4``/``icp5``/``icp6`` chunks that macOS IconServices can misinterpret as raw
    ARGB pixels at 16pt/32pt in Activity Monitor and Finder list views.
    """
    # (tag, pixel_size) in standard macOS iconutil order
    slots: tuple[tuple[bytes, int], ...] = (
        (b"ic11", 32),    # 16pt @2x
        (b"ic12", 64),    # 32pt @2x
        (b"ic07", 128),   # 128pt @1x
        (b"ic13", 256),   # 128pt @2x
        (b"ic08", 256),   # 256pt @1x
        (b"ic14", 512),   # 256pt @2x
        (b"ic09", 512),   # 512pt @1x
        (b"ic10", 1024),  # 512pt @2x
    )
    chunks = bytearray()
    for tag, sz in slots:
        data = png_by_size.get(sz)
        if not data:
            continue
        chunks.extend(tag)
        chunks.extend(struct.pack(">I", 8 + len(data)))
        chunks.extend(data)
    return b"icns" + struct.pack(">I", 8 + len(chunks)) + bytes(chunks)


def build_ico_bytes(png_by_size: dict[int, bytes]) -> bytes:
    """Pack PNG images into a multi-size Windows ICO container (stdlib-only)."""
    ordered = [(sz, png_by_size[sz]) for sz in sorted(png_by_size) if sz <= 256 and png_by_size[sz]]
    count = len(ordered)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = bytearray()
    payload = bytearray()
    for sz, data in ordered:
        dim = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset))
        payload.extend(data)
        offset += len(data)
    return header + bytes(entries) + bytes(payload)


def export_app_icon_files(dest_dir: Path, *, basename: str = PRODUCT_SLUG) -> tuple[Path, Path]:
    """Render and write ``<basename>.icns`` and ``<basename>.ico`` into ``dest_dir``."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    pngs = {sz: render_app_icon_png(sz) for sz in (16, 32, 48, 64, 128, 256, 512, 1024)}
    icns_path = dest_dir / f"{basename}.icns"
    ico_path = dest_dir / f"{basename}.ico"
    icns_path.write_bytes(build_icns_bytes(pngs))
    ico_path.write_bytes(build_ico_bytes(pngs))
    return icns_path, ico_path


if __name__ == "__main__":
    from PySide6.QtGui import QGuiApplication

    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    _app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])
    icns, ico = export_app_icon_files(out_dir)
    print(icns)
    print(ico)
