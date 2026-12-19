"""Renesas SH7058 / SH7059 flash size and hardware erase-block geometry constants."""

from __future__ import annotations

SH7058_ROM_SIZE = 0x100000  # 1 MB (16 non-uniform hardware erase blocks EB0..EB15)
SH7059_ROM_SIZE = 0x180000  # 1.5 MB (16 non-uniform hardware erase blocks EB0..EB15)
SH705X_BLOCK_SIZE = 0x10000

# Renesas SH7058 / SH7059 hardware erase-block boundaries:
# EB0..EB7: 8 x 4 KB (0x00000..0x07FFF, primary low-ROM bootloader)
# EB8:      96 KB    (0x08000..0x1FFFF, calibration block)
# SH7058 EB9..EB15: 7 x 128 KB (0x20000..0xFFFFF)
# SH7059 EB9..EB11: 3 x 128 KB (0x20000..0x7FFFF), EB12..EB15: 4 x 256 KB (0x80000..0x17FFFF)
SH7058_ERASE_BLOCKS: tuple[tuple[int, int], ...] = (
    (0x000000, 0x001000),
    (0x001000, 0x002000),
    (0x002000, 0x003000),
    (0x003000, 0x004000),
    (0x004000, 0x005000),
    (0x005000, 0x006000),
    (0x006000, 0x007000),
    (0x007000, 0x008000),
    (0x008000, 0x020000),
    (0x020000, 0x040000),
    (0x040000, 0x060000),
    (0x060000, 0x080000),
    (0x080000, 0x0A0000),
    (0x0A0000, 0x0C0000),
    (0x0C0000, 0x0E0000),
    (0x0E0000, 0x100000),
)
SH7059_ERASE_BLOCKS: tuple[tuple[int, int], ...] = (
    (0x000000, 0x001000),
    (0x001000, 0x002000),
    (0x002000, 0x003000),
    (0x003000, 0x004000),
    (0x004000, 0x005000),
    (0x005000, 0x006000),
    (0x006000, 0x007000),
    (0x007000, 0x008000),
    (0x008000, 0x020000),
    (0x020000, 0x040000),
    (0x040000, 0x060000),
    (0x060000, 0x080000),
    (0x080000, 0x0C0000),
    (0x0C0000, 0x100000),
    (0x100000, 0x140000),
    (0x140000, 0x180000),
)

__all__ = [
    "SH7058_ERASE_BLOCKS",
    "SH7058_ROM_SIZE",
    "SH7059_ERASE_BLOCKS",
    "SH7059_ROM_SIZE",
    "SH705X_BLOCK_SIZE",
]
