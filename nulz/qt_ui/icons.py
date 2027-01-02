"""HiDPI-aware SVG vector icon renderer for the PySide6 workbench."""

from __future__ import annotations

import struct
import sys
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
from PySide6.QtGui import QIcon, QImage, QImageWriter, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from nulz import PRODUCT_SLUG

APP_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024">'
    "<defs>"
    '<linearGradient id="bg" x1="0%" y1="0%" x2="22%" y2="100%">'
    '<stop offset="0%" stop-color="#272727"/>'
    '<stop offset="39%" stop-color="#101010"/>'
    '<stop offset="74%" stop-color="#050505"/>'
    '<stop offset="100%" stop-color="#030303"/>'
    "</linearGradient>"
    '<linearGradient id="rim" x1="50%" y1="0%" x2="50%" y2="100%">'
    '<stop offset="0%" stop-color="#8A8A8A" stop-opacity="0.72"/>'
    '<stop offset="30%" stop-color="#3A3A3A" stop-opacity="0.45"/>'
    '<stop offset="75%" stop-color="#222222" stop-opacity="0.55"/>'
    '<stop offset="100%" stop-color="#585858" stop-opacity="0.62"/>'
    "</linearGradient>"
    '<linearGradient id="innerRim" x1="50%" y1="0%" x2="50%" y2="100%">'
    '<stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.16"/>'
    '<stop offset="50%" stop-color="#FFFFFF" stop-opacity="0.02"/>'
    '<stop offset="100%" stop-color="#FFFFFF" stop-opacity="0.08"/>'
    "</linearGradient>"
    "</defs>"
    # Apple HIG macOS squircle shell (824x824 inset inside 1024x1024)
    '<rect x="100" y="100" width="824" height="824" rx="186" fill="url(#bg)" '
    'stroke="url(#rim)" stroke-width="10"/>'
    '<rect x="109" y="109" width="806" height="806" rx="177" fill="none" '
    'stroke="url(#innerRim)" stroke-width="4"/>'
    # nulz studio wave hedgehog mark centered inside squircle
    '<g transform="translate(237.68 379.18) scale(1.894)">'
    '<path fill="#FCFCFC" fill-rule="evenodd" d="'
    "M3.62 135.23C0.58 133.8 -0 133.03 0 130.44C0.01 128.17 0.01 128.17 3.33 124.75"
    "C10.14 117.73 15.23 109.43 23.27 92.17C24.73 89.05 27.33 83.58 29.07 80.00"
    "C30.8 76.42 32.49 72.9 32.83 72.17C41.98 51.94 48.82 42.42 58.22 36.80"
    "C68.72 30.53 84.8 29.97 97.08 35.44C99.22 36.4 99.33 36.66 98.23 38.14"
    "C95.02 42.41 91.5 48.78 85.22 61.67C66.9 99.27 65.95 101.1 60.7 108.95"
    "C50.7 123.91 41.62 130.86 25.81 135.69C23.46 136.4 5.31 136.03 3.62 135.23Z"
    "M56.17 135.67C55.8 135.51 55.11 135.37 54.62 135.36C52.82 135.31 52.85 134.54 54.73 132.79"
    "C55.68 131.9 57.43 130.27 58.61 129.17C67.34 121.03 74.93 110.27 83.18 94.35"
    "C87.25 86.49 100 61.34 105.16 51.00C106.67 47.98 108.7 44.07 109.67 42.33"
    "C110.64 40.59 111.76 38.57 112.16 37.83C124.54 15.06 134.03 4.76 145.67 1.48"
    "C147.41 0.99 148.98 0.45 149.15 0.29C149.57 -0.1 163.44 -0.09 163.85 0.30"
    "C164.02 0.47 165.37 0.93 166.83 1.34C172.73 2.97 178.18 5.9 183.34 10.19"
    "C187.9 13.99 188.59 15.22 186.58 16.01C168.84 22.99 160.21 33.68 141.1 72.33"
    "C126.1 102.7 121.99 109.76 114.38 118.30C111.87 121.12 105.94 126.16 102.5 128.40"
    "C96.97 132 93.01 133.59 84.58 135.62C82.69 136.07 57.21 136.12 56.17 135.67Z"
    "M118.33 135.67C117.88 135.52 116.95 135.38 116.27 135.37"
    "C114.12 135.31 114.42 134.74 118.79 130.60"
    "C127.09 122.73 131.61 116.52 140.64 100.54C143.36 95.73 145.19 92.21 151.85 79.00"
    "C154.4 73.96 157.06 68.78 157.77 67.50C158.49 66.22 159.68 64.04 160.43 62.67"
    "C174.9 35.96 186.2 26.4 203.5 26.21C217.2 26.07 230.1 33.44 237.97 45.92"
    "C239.41 48.21 239.22 48.66 236.76 48.68C224.06 48.75 213.12 55.48 204.53 68.50"
    "C201.03 73.81 200.31 75.12 191.91 91.33C186.16 102.44 182.57 108.73 180.03 112.17"
    "C175.97 117.67 174.78 119.1 172.28 121.56C164.65 129.04 156.8 133.38 147.25 135.41"
    "C145.18 135.85 119.6 136.08 118.33 135.67Z"
    "M178 135.70C175.57 135.43 175.63 135.28 179.49 131.65C184.36 127.05 187.8 123.09 190.89 118.50"
    "C192.95 115.44 198.41 105.83 199.98 102.50C209.73 81.84 212.89 76.12 217.75 70.36"
    "C224.15 62.75 233.89 59.17 242.35 61.29C248.37 62.81 251.42 64.96 261.85 75.05"
    "C272.61 85.46 279.84 89.75 288.78 91.02C294.32 91.8 296.34 93.17 297.47 96.89"
    "C298.88 101.56 296.33 105.25 286.27 113.09C274.91 121.93 258.42 130.19 247.67 132.44"
    "C247.21 132.54 246.23 132.77 245.5 132.95C241.13 134.03 235.58 135.03 231.83 135.42"
    "C228.48 135.77 180.87 136.02 178 135.70Z"
    "M253.86 100.17C258.46 97.47 259.45 90.83 255.8 87.22C250 81.48 240.48 86.25 241.45 94.40"
    'C242.11 99.99 248.83 103.11 253.86 100.17Z"/>'
    "</g>"
    "</svg>"
)

TRAY_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<g transform="translate(2.0 7.43) scale(0.06692)">'
    '<path fill="#000000" fill-rule="evenodd" d="'
    "M3.62 135.23C0.58 133.8 -0 133.03 0 130.44C0.01 128.17 0.01 128.17 3.33 124.75"
    "C10.14 117.73 15.23 109.43 23.27 92.17C24.73 89.05 27.33 83.58 29.07 80.00"
    "C30.8 76.42 32.49 72.9 32.83 72.17C41.98 51.94 48.82 42.42 58.22 36.80"
    "C68.72 30.53 84.8 29.97 97.08 35.44C99.22 36.4 99.33 36.66 98.23 38.14"
    "C95.02 42.41 91.5 48.78 85.22 61.67C66.9 99.27 65.95 101.1 60.7 108.95"
    "C50.7 123.91 41.62 130.86 25.81 135.69C23.46 136.4 5.31 136.03 3.62 135.23Z"
    "M56.17 135.67C55.8 135.51 55.11 135.37 54.62 135.36C52.82 135.31 52.85 134.54 54.73 132.79"
    "C55.68 131.9 57.43 130.27 58.61 129.17C67.34 121.03 74.93 110.27 83.18 94.35"
    "C87.25 86.49 100 61.34 105.16 51.00C106.67 47.98 108.7 44.07 109.67 42.33"
    "C110.64 40.59 111.76 38.57 112.16 37.83C124.54 15.06 134.03 4.76 145.67 1.48"
    "C147.41 0.99 148.98 0.45 149.15 0.29C149.57 -0.1 163.44 -0.09 163.85 0.30"
    "C164.02 0.47 165.37 0.93 166.83 1.34C172.73 2.97 178.18 5.9 183.34 10.19"
    "C187.9 13.99 188.59 15.22 186.58 16.01C168.84 22.99 160.21 33.68 141.1 72.33"
    "C126.1 102.7 121.99 109.76 114.38 118.30C111.87 121.12 105.94 126.16 102.5 128.40"
    "C96.97 132 93.01 133.59 84.58 135.62C82.69 136.07 57.21 136.12 56.17 135.67Z"
    "M118.33 135.67C117.88 135.52 116.95 135.38 116.27 135.37"
    "C114.12 135.31 114.42 134.74 118.79 130.60"
    "C127.09 122.73 131.61 116.52 140.64 100.54C143.36 95.73 145.19 92.21 151.85 79.00"
    "C154.4 73.96 157.06 68.78 157.77 67.50C158.49 66.22 159.68 64.04 160.43 62.67"
    "C174.9 35.96 186.2 26.4 203.5 26.21C217.2 26.07 230.1 33.44 237.97 45.92"
    "C239.41 48.21 239.22 48.66 236.76 48.68C224.06 48.75 213.12 55.48 204.53 68.50"
    "C201.03 73.81 200.31 75.12 191.91 91.33C186.16 102.44 182.57 108.73 180.03 112.17"
    "C175.97 117.67 174.78 119.1 172.28 121.56C164.65 129.04 156.8 133.38 147.25 135.41"
    "C145.18 135.85 119.6 136.08 118.33 135.67Z"
    "M178 135.70C175.57 135.43 175.63 135.28 179.49 131.65C184.36 127.05 187.8 123.09 190.89 118.50"
    "C192.95 115.44 198.41 105.83 199.98 102.50C209.73 81.84 212.89 76.12 217.75 70.36"
    "C224.15 62.75 233.89 59.17 242.35 61.29C248.37 62.81 251.42 64.96 261.85 75.05"
    "C272.61 85.46 279.84 89.75 288.78 91.02C294.32 91.8 296.34 93.17 297.47 96.89"
    "C298.88 101.56 296.33 105.25 286.27 113.09C274.91 121.93 258.42 130.19 247.67 132.44"
    "C247.21 132.54 246.23 132.77 245.5 132.95C241.13 134.03 235.58 135.03 231.83 135.42"
    "C228.48 135.77 180.87 136.02 178 135.70Z"
    "M253.86 100.17C258.46 97.47 259.45 90.83 255.8 87.22C250 81.48 240.48 86.25 241.45 94.40"
    'C242.11 99.99 248.83 103.11 253.86 100.17Z"/>'
    "</g>"
    "</svg>"
)


SVG_SHAPES: dict[str, str] = {
    "plug": (
        '<path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/>'
        '<path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z"/>'
    ),
    "plugOff": (
        '<path d="M9 8V2"/><path d="M15 8V2"/><path d="M6 8h2.5"/>'
        '<path d="M13 8h5v5a4 4 0 0 1-.8 2.4"/><path d="M14.5 17H10a4 4 0 0 1-4-4V8"/>'
        '<path d="M12 22v-5"/><path d="M3 3l18 18"/>'
    ),
    "streamPlay": '<polygon points="7,4.5 20,12 7,19.5" fill="currentColor" stroke="none"/>',
    "streamStop": (
        '<rect x="6" y="6" width="12" height="12" rx="1.8" fill="currentColor" stroke="none"/>'
    ),
    "rec": '<circle cx="12" cy="12" r="5.2" fill="currentColor" stroke="none"/>',
    "mark": '<path d="M6 3h12v18l-6-4.5L6 21V3z"/>',
    "replay": (
        '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/>'
        '<path d="M14 3v6h6"/>'
        '<polygon points="10,11.5 16,15 10,18.5" fill="currentColor" stroke="none"/>'
    ),
    "gear": (
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
        "a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09"
        "a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83"
        "l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09"
        "a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83"
        "l.06.06a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09"
        "a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83"
        "l-.06.06a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4"
        'h-.09a1.65 1.65 0 0 0-1.51 1z"/>'
    ),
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
    "ellipsis": (
        '<circle cx="6" cy="12" r="1.4" fill="currentColor" stroke="none"/>'
        '<circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/>'
        '<circle cx="18" cy="12" r="1.4" fill="currentColor" stroke="none"/>'
    ),
    "play": '<polygon points="7.5,4.5 19.5,12 7.5,19.5" fill="currentColor" stroke="none"/>',
    "pause": (
        '<rect x="6.5" y="4.5" width="3.8" height="15" rx="0.8"'
        ' fill="currentColor" stroke="none"/>'
        '<rect x="13.7" y="4.5" width="3.8" height="15" rx="0.8"'
        ' fill="currentColor" stroke="none"/>'
    ),
    "loop": (
        '<path d="M17 2l4 4-4 4"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/>'
        '<path d="M7 22l-4-4 4-4"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>'
    ),
    "events": (
        '<path d="M9 6h11"/><path d="M9 12h11"/><path d="M9 18h11"/>'
        '<circle cx="4.5" cy="6" r="1.15" fill="currentColor" stroke="none"/>'
        '<circle cx="4.5" cy="12" r="1.15" fill="currentColor" stroke="none"/>'
        '<circle cx="4.5" cy="18" r="1.15" fill="currentColor" stroke="none"/>'
    ),
    "save": (
        '<path d="M5 3h11l3 3v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/>'
        '<path d="M8 3v6h7V3"/><path d="M8 21v-7h8v7"/>'
    ),
    "export": (
        '<path d="M12 3v12"/><path d="M7 10l5 5 5-5"/>'
        '<path d="M4 17v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/>'
    ),
    "exportUp": (
        '<path d="M12 15V3"/><path d="M7 8l5-5 5 5"/>'
        '<path d="M4 17v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/>'
    ),
    "folderOpen": (
        '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v1H3z"/>'
        '<path d="M3 10h18l-1.4 8.5a1.5 1.5 0 0 1-1.5 1.5H5.9a1.5 1.5 0 0 1-1.5-1.5z"/>'
    ),
    "health": '<path d="M3 19v-4m5 4v-8m5 8V7m5 12V3"/>',
    "chip": ('<path d="M5 5h14v14H5z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/>'),
    "compare": (
        '<path d="M16 3l4 4-4 4"/><path d="M20 7H9"/><path d="M8 21l-4-4 4-4"/><path d="M4 17h11"/>'
    ),
    "diff": '<path d="M12 4v8"/><path d="M8 8h8"/><path d="M8 18h8"/>',
    "defs": (
        '<path d="M4 4h11l5 5v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1z"/>'
        '<path d="M14 4v5h5"/><path d="M8 13h8"/><path d="M8 17h5"/>'
    ),
    "info": (
        '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4"/>'
        '<circle cx="12" cy="8" r="0.8" fill="currentColor" stroke="none"/>'
    ),
    "grid3d": (
        '<rect x="3" y="4" width="18" height="16" rx="1.5"/>'
        '<path d="M3 9.5h18"/><path d="M3 14.5h18"/>'
        '<path d="M9 4v16"/><path d="M15 4v16"/>'
    ),
    "curve2d": '<path d="M4 19V5"/><path d="M4 19h16"/><path d="M6 16c3-1 4-8 7-8s4 4 7 2"/>',
    "param": (
        '<path d="M4 7h16"/><circle cx="9" cy="7" r="2.2" fill="currentColor"/>'
        '<path d="M4 17h16"/><circle cx="15" cy="17" r="2.2" fill="currentColor"/>'
    ),
    "fx": (
        '<path d="M5 18l2-11a3 3 0 0 1 3-2h1.5"/><path d="M4 11h6"/>'
        '<path d="M13 11l6 7"/><path d="M19 11l-6 7"/>'
    ),
    "revert": '<path d="M3 10a9 9 0 1 0 3-6.7L3 6"/><path d="M3 2v4h4"/>',
    "sparkle": '<path d="M12 3.5l2.2 6.3L20.5 12l-6.3 2.2L12 20.5l-2.2-6.3L3.5 12l6.3-2.2z"/>',
    "crosshair": (
        '<circle cx="12" cy="12" r="6"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/>'
        '<circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/>'
    ),
    "camera": (
        '<path d="M4 7h3l1.6-2h6.8L17 7h3a1.5 1.5 0 0 1 1.5 1.5v10'
        'A1.5 1.5 0 0 1 20 20H4a1.5 1.5 0 0 1-1.5-1.5v-10A1.5 1.5 0 0 1 4 7z"/>'
        '<circle cx="12" cy="13.2" r="3.4"/>'
    ),
    "paperclip": (
        '<path d="M21.4 11.1l-8.5 8.5a5 5 0 0 1-7.1-7.1l9.2-9.2'
        'a3.3 3.3 0 0 1 4.7 4.7l-9.2 9.2a1.7 1.7 0 0 1-2.4-2.4l8.5-8.5"/>'
    ),
    "compact": (
        '<path d="M4 12h16"/><path d="M12 3v6M9.5 6.5L12 9l2.5-2.5"/>'
        '<path d="M12 21v-6M9.5 17.5L12 15l2.5 2.5"/>'
    ),
    "send": '<path d="M21 3L10 14"/><path d="M21 3l-7 18-4-7-7-4z"/>',
    "arrowDown": '<path d="M12 5v14"/><path d="M6.5 13.5L12 19l5.5-5.5"/>',
    "chevronRight": '<path d="M9 6l6 6-6 6"/>',
    "chevronDown": '<path d="M6 9l6 6 6-6"/>',
    "notes": '<path d="M5 6h14"/><path d="M5 12h14"/><path d="M5 18h9"/>',
    "pencil": '<path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/>',
    "image": (
        '<rect x="3" y="4" width="18" height="16" rx="2"/>'
        '<circle cx="8.5" cy="9.5" r="1.5" fill="currentColor" stroke="none"/>'
        '<path d="M21 15l-5-5L5 20"/>'
    ),
    "wrench": (
        '<path d="M14.7 6.3a4.5 4.5 0 0 0-5.8 5.8L4 17a2 2 0 1 0 2.8 2.8'
        'l4.9-4.9a4.5 4.5 0 0 0 5.8-5.8l-2.6 2.6-2.8-2.8z"/>'
    ),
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
def _render_pixmap_cached(
    name: str, color: str, size: int, scale: int, opacity: float = 1.0
) -> QPixmap:
    pixel_size = max(1, int(size) * max(1, int(scale)))
    pixmap = QPixmap(pixel_size, pixel_size)
    pixmap.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(svg_document(name, color)))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
    if opacity < 1.0:
        painter.setOpacity(opacity)
    renderer.render(painter, QRectF(0.0, 0.0, float(pixel_size), float(pixel_size)))
    painter.end()
    pixmap.setDevicePixelRatio(float(max(1, int(scale))))
    return pixmap


def render_pixmap(name: str, color: str, size: int = 16, dpr: float = 2.0) -> QPixmap:
    """Render an SVG icon into a cached HiDPI QPixmap."""
    scale = max(1, round(dpr))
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
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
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
    """Return a monochrome template tray icon on macOS, or the full-color app icon elsewhere."""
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
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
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
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
    renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
    painter.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    QImageWriter(buf, QByteArray(b"PNG")).write(image)
    buf.close()
    return bytes(buf.data().data())


def build_icns_bytes(png_by_size: dict[int, bytes]) -> bytes:
    """Pack PNG images into a macOS ICNS container using PNG-native OSTypes only (stdlib-only).

    Avoids legacy ``icp4``/``icp5``/``icp6`` chunks that macOS IconServices can misinterpret as raw
    ARGB pixels at 16pt/32pt in Activity Monitor and Finder list views.
    """
    # (tag, pixel_size) in standard macOS iconutil order
    slots: tuple[tuple[bytes, int], ...] = (
        (b"ic11", 32),  # 16pt @2x
        (b"ic12", 64),  # 32pt @2x
        (b"ic07", 128),  # 128pt @1x
        (b"ic13", 256),  # 128pt @2x
        (b"ic08", 256),  # 256pt @1x
        (b"ic14", 512),  # 256pt @2x
        (b"ic09", 512),  # 512pt @1x
        (b"ic10", 1024),  # 512pt @2x
    )
    chunks = bytearray()
    for tag, sz in slots:
        data = png_by_size.get(sz)
        if data is None or len(data) == 0:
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
    pngs = {
        sz: render_app_icon_png(sz) for sz in (16, 20, 24, 32, 40, 48, 64, 96, 128, 256, 512, 1024)
    }
    icns_path = dest_dir / f"{basename}.icns"
    ico_path = dest_dir / f"{basename}.ico"
    icns_path.write_bytes(build_icns_bytes(pngs))
    ico_path.write_bytes(build_ico_bytes(pngs))
    return icns_path, ico_path


if __name__ == "__main__":
    from PySide6.QtGui import QGuiApplication

    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path()
    _app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])
    icns, ico = export_app_icon_files(out_dir)
    sys.stdout.write(f"{icns}\n{ico}\n")
