#!/usr/bin/env python3
"""Cross-platform live dashboard for VQ custom CAN telemetry."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
import signal
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if __name__ == "__main__":
    from tools.can_dashboard import cli as dashboard_cli

    def _launch_from_main(plan):
        from tools.can_dashboard import app as dashboard_app

        return dashboard_app._launch_tk(plan)

    raise SystemExit(
        dashboard_cli.main(
            launch=_launch_from_main,
            platform=sys.platform,
            description=__doc__,
        )
    )

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

from tools.can_dashboard import (
    PRODUCT_NAME,
    PRODUCT_SHORT_NAME,
    PRODUCT_SLUG,
    __version__,
)
from tools.can_dashboard import cli as dashboard_cli
from tools.can_dashboard.controller import (
    CONTROL_QUEUE_SIZE,
    PAGE_ECHO_TIMEOUT,
    PAGE_FINAL_COMMANDS,
    PAGE_FRAME_SPACING,
    PAGE_METRICS,
    RUN_METRICS,
    TELEMETRY_MAP_SOURCE,
    DashboardController,
    PageRequest,
    ViewSnapshot,
    default_recording_name,
    format_metric,
    format_replay_time,
    hero_catalog,
    identified_rom,
    load_configuration_frames,
    offered_configurations,
    schema_status,
)
from tools.can_dashboard import excerpt as replay_excerpt
from tools.can_dashboard import logfile as dashboard_log
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.feed_dialog import FeedDialog
from tools.can_dashboard.hero_picker import HeroPicker
from tools.can_dashboard.inbox import Inbox, Origin
from tools.can_dashboard.model import (
    FrameClock,
    FrameRecord,
)
from tools.can_dashboard.presentation import Metric
from tools.can_dashboard.sources import run_demo
from tools.can_dashboard.widgets import (
    Cluster,
    FlowBar,
    HeroRow,
    ResponsiveGrid,
    ScrollableFrame,
    StatusField,
    ToolButton,
    Tooltip,
    elide,
    elide_middle,
    hero_value_size,
    split_label_value,
)
from tools.logs import can_telemetry
from tools.logs import can_telemetry_schema


@dataclass(frozen=True)
class Palette:
    """Colors of one theme; `traces` colors the hero cards by position."""

    name: str
    bg: str
    panel: str
    panel_alt: str
    border: str
    text: str
    muted: str
    heading: str
    green: str
    amber: str
    red: str
    blue: str
    cyan: str
    traces: tuple
    button_face: str
    button_hover: str
    lit_text: str

    def button_colors(self):
        return {
            "face": self.button_face,
            "hover": self.button_hover,
            "text": self.text,
            "border": self.border,
            "focus": self.blue,
            "lit": self.green,
            "record": self.red,
            "lit_text": self.lit_text,
        }

    def tooltip_options(self):
        return {
            "background": self.panel_alt,
            "foreground": self.text,
            "border": self.border,
            "font": ui_font(9),
        }


DARK = Palette(
    name="dark",
    bg="#000000",
    panel="#0b0b0b",
    panel_alt="#161616",
    border="#363636",
    text="#f5f5f5",
    muted="#a3a3a3",
    heading="#ffb000",
    green="#2fd35a",
    amber="#ffb000",
    red="#ff453a",
    blue="#4da3ff",
    cyan="#00d0d8",
    traces=(
        "#ffd400",
        "#00d8ff",
        "#ff4fd8",
        "#35e06f",
        "#ff8a1f",
        "#5c9dff",
        "#ff5a4f",
        "#f5f5f5",
    ),
    button_face="#161616",
    button_hover="#2a2a2a",
    lit_text="#000000",
)
LIGHT = Palette(
    name="light",
    bg="#ffffff",
    panel="#f2f2f2",
    panel_alt="#e4e4e4",
    border="#8c8c8c",
    text="#000000",
    muted="#404040",
    heading="#0b3d91",
    green="#087a2c",
    amber="#8a5200",
    red="#c4141b",
    blue="#0b57d0",
    cyan="#006d77",
    traces=(
        "#8a6500",
        "#00708c",
        "#a3158c",
        "#087a2c",
        "#b84a00",
        "#0b57d0",
        "#c4141b",
        "#000000",
    ),
    button_face="#e4e4e4",
    button_hover="#d0d0d0",
    lit_text="#ffffff",
)
PALETTES = {palette.name: palette for palette in (DARK, LIGHT)}

if sys.platform == "darwin":
    FONT_UI, FONT_UI_BOLD, FONT_MONO = "Helvetica Neue", None, "Menlo"
elif sys.platform.startswith("win"):
    FONT_UI, FONT_UI_BOLD, FONT_MONO = "Segoe UI", "Segoe UI Semibold", "Consolas"
else:
    FONT_UI, FONT_UI_BOLD, FONT_MONO = "DejaVu Sans", None, "DejaVu Sans Mono"


def ui_font(size, bold=False):
    if not bold:
        return (FONT_UI, size)
    if FONT_UI_BOLD is not None:
        return (FONT_UI_BOLD, size)
    return (FONT_UI, size, "bold")


def mono_font(size, bold=False):
    return (FONT_MONO, size, "bold") if bold else (FONT_MONO, size)


LOG = dashboard_log.logger()
POLL_INTERVAL_MS = 25
REFRESH_INTERVAL_MS = 50
SPARKLINE_REDRAW_INTERVAL = 0.1
PREFERRED_WINDOW_WIDTH = 1520
PREFERRED_WINDOW_HEIGHT = 920
MIN_WINDOW_WIDTH = 560
MIN_WINDOW_HEIGHT = 460
HERO_PAD = 8
HERO_SPARKLINE_HEIGHT = 34
HERO_UNIT_GAP = 5
HERO_UNIT_TOP = 6
PANEL_MIN_WIDTH = 250
PANEL_VALUE_WIDTH = 150
PANEL_VALUE_MIN_WIDTH = 104
PANEL_PAD = 10
PANEL_GAP = 6
PANEL_ROW_PAD = 4
PANEL_COLUMN_GAP = 16
DYNAMIC_COLUMN_MIN_WIDTH = 300
DYNAMIC_MAX_COLUMNS = 3
# The uniform panel grid shares the width evenly and hands the remaining
# pixels to some of its columns. A panel that fits itself to such a pixel
# requests more than the even share, the grid takes the pixel back, and the
# next fit asks for it again, so the layout never settles. A fit therefore
# keeps the request of a panel this many pixels inside the width it receives.
PANEL_FIT_SLACK = 1
FOOTNOTE = (
    "* Candidate transform. Timing is a software "
    "command; injection is a compensated command, not a measured electrical "
    "duration."
)
HEALTH_FIELDS = (
    ("tick", "Producer tick counter", "tick=65535"),
    ("groups", "Completed telemetry groups", "groups=9999999"),
    ("mismatch", "Schema mismatches", "mismatch=9999"),
    ("errors", "CAN error frames", "errors=9999"),
    ("overrun", "Producer snapshot overruns", "overrun=9999"),
    ("tx_abort", "Producer transmit aborts", "tx_abort=9999"),
    ("flags", "Telemetry status flags", "flags=overrun_latched,abort_latched"),
)


_parse_standard_can_id = dashboard_cli.parse_standard_can_id


class Sparkline(tk.Canvas):
    """Lightweight rolling trace updated in-place without recreating items."""

    def __init__(self, master, color, palette, history=None):
        super().__init__(
            master,
            width=1,
            height=HERO_SPARKLINE_HEIGHT,
            background=palette.panel,
            highlightthickness=0,
        )
        self.color = color
        self.baseline = palette.border
        self.values = history if history is not None else deque(maxlen=180)
        self._baseline_id = self.create_line(
            0, HERO_SPARKLINE_HEIGHT - 1, 1, HERO_SPARKLINE_HEIGHT - 1,
            fill=self.baseline,
        )
        self._trace_id = self.create_line(
            0, 0, 0, 0, fill=self.color, width=2, state="hidden",
        )
        self._dirty = False
        self._last_draw = 0.0
        self._size = (0, 0)
        self.bind("<Configure>", self._on_configure)

    def _on_configure(self, event):
        size = (event.width, event.height)
        if size != self._size:
            self._size = size
            self.redraw(force=True)

    def push(self, value, now=None):
        if isinstance(value, (int, float)):
            self.values.append(float(value))
            self._dirty = True
            current = time.monotonic() if now is None else now
            if current - self._last_draw >= SPARKLINE_REDRAW_INTERVAL:
                self.redraw(now=current, force=True)

    def set_series(self, values, now=None):
        if tuple(self.values) == values:
            return
        self.values = deque(values, maxlen=180)
        self._dirty = True
        current = time.monotonic() if now is None else now
        if current - self._last_draw >= SPARKLINE_REDRAW_INTERVAL:
            self.redraw(now=current, force=True)

    def redraw(self, *, now=None, force=False):
        if not force and not self._dirty:
            return
        self._dirty = False
        self._last_draw = time.monotonic() if now is None else now
        width = max(1, self.winfo_width())
        height = max(1, self.winfo_height())
        self.coords(self._baseline_id, 0, height - 1, width, height - 1)
        count = len(self.values)
        if count < 2:
            self.itemconfigure(self._trace_id, state="hidden")
            return
        samples = self.values
        if count > width and width >= 2:
            step = (count - 1) / (width - 1)
            source = tuple(samples)
            samples = [source[round(i * step)] for i in range(width)]
            count = width
        low = min(samples)
        high = max(samples)
        span = high - low
        if span < 1e-9:
            span = 1.0
        denominator = max(1, count - 1)
        scale_x = (width - 1) / denominator
        scale_y = (height - 7) / span
        base_y = height - 3
        points = []
        for index, value in enumerate(samples):
            points.append(index * scale_x)
            points.append(base_y - (value - low) * scale_y)
        self.coords(self._trace_id, *points)
        self.itemconfigure(self._trace_id, state="normal")


class HeroCard(tk.Frame):
    """Headline value with a trace; it shrinks with the width it is given.

    The value font follows the card width, the title and the value elide, and
    the unit hides when a full-width sample of the value leaves no room.

    The card asks for a width of its own that the shown text cannot change:
    the title takes one character and the value row holds its size against
    its labels. A row of cards is therefore laid out from the width of the
    row alone, and a long value elides instead of widening every card,
    which would resize the cards and re-elide their values without end.
    """

    def __init__(
        self,
        master,
        metric,
        color,
        palette,
        history=None,
        description=None,
        fonts=None,
    ):
        super().__init__(
            master,
            bg=palette.panel,
            highlightbackground=palette.border,
            highlightthickness=1,
        )
        self.metric = metric
        self._description = description
        self._title = metric.label.upper()
        self._shown_title = self._title
        self._value = "--"
        self._shown_value = "--"
        self._width = 0
        self._unit_shown = bool(metric.unit)
        self._fonts = fonts
        self._title_font = (
            fonts["hero_title"]
            if fonts is not None
            else tkfont.Font(root=master, font=ui_font(8, bold=True))
        )
        self._unit_font = (
            fonts["hero_unit"]
            if fonts is not None
            else tkfont.Font(root=master, font=ui_font(8))
        )
        self._value_size = 22
        self._value_font = self._get_value_font(self._value_size)
        self.title_label = tk.Label(
            self,
            text=self._title,
            bg=palette.panel,
            fg=palette.muted,
            font=self._title_font,
            anchor="w",
            width=1,
        )
        self.title_label.pack(fill="x", padx=HERO_PAD, pady=(6, 0))
        self.value_row = tk.Frame(self, bg=palette.panel, width=1, height=1)
        self.value_row.pack_propagate(False)
        self.value_row.pack(fill="x", padx=HERO_PAD)
        self.value_label = tk.Label(
            self.value_row,
            text=self._value,
            bg=palette.panel,
            fg=color,
            font=self._value_font,
            anchor="w",
        )
        self.value_label.pack(side="left")
        self.unit_label = tk.Label(
            self.value_row,
            text=metric.unit,
            bg=palette.panel,
            fg=palette.muted,
            font=self._unit_font,
        )
        if self._unit_shown:
            self.unit_label.pack(
                side="left",
                padx=(HERO_UNIT_GAP, 0),
                pady=(HERO_UNIT_TOP, 0),
            )
        self._row_height = None
        self._label_chrome = (
            self.value_label.winfo_reqheight()
            - self._value_font.metrics("linespace")
        )
        self._fit_value_row()
        self.sparkline = Sparkline(self, color, palette, history)
        self.sparkline.pack(fill="x", padx=6, pady=(0, 6))
        self.tooltip = Tooltip(
            self.title_label,
            self.tooltip_text,
            **palette.tooltip_options(),
        )
        self.bind("<Configure>", self._on_configure, add="+")

    def _get_value_font(self, size):
        if self._fonts is not None:
            cache = self._fonts["hero_values"]
            font = cache.get(size)
            if font is None:
                font = tkfont.Font(root=self.winfo_toplevel(), font=mono_font(size, bold=True))
                cache[size] = font
            return font
        return tkfont.Font(root=self.master, font=mono_font(size, bold=True))

    @property
    def value_size(self):
        return self._value_size

    def tooltip_text(self):
        unit = f" [{self.metric.unit}]" if self.metric.unit else ""
        text = f"{self._title}{unit}\n{self._value}"
        description = self._description() if self._description else ""
        return f"{text}\n\n{description}" if description else text

    @property
    def unit_shown(self):
        return self._unit_shown

    def _sample(self):
        metric = self.metric
        if metric.hexadecimal:
            return "0xFFFF"
        return "8888" + ("." + "8" * metric.digits if metric.digits else "")

    def _on_configure(self, event):
        if event.widget is self and event.width != self._width:
            self.fit(event.width)

    def fit(self, width):
        self._width = width
        inner = max(1, width - 2 * HERO_PAD - 2)
        size = hero_value_size(width)
        if size != self._value_size:
            self._value_size = size
            self._value_font = self._get_value_font(size)
            self.value_label.configure(font=self._value_font)
        shown_title = elide(self._title, self._title_font.measure, inner)
        if shown_title != self._shown_title:
            self._shown_title = shown_title
            self.title_label.configure(text=shown_title)
        needed = (
            self._value_font.measure(self._sample())
            + HERO_UNIT_GAP
            + self._unit_font.measure(self.metric.unit)
        )
        unit_shown = bool(self.metric.unit) and needed <= inner
        if unit_shown != self._unit_shown:
            self._unit_shown = unit_shown
            if unit_shown:
                self.unit_label.pack(
                    side="left",
                    padx=(HERO_UNIT_GAP, 0),
                    pady=(HERO_UNIT_TOP, 0),
                )
            else:
                self.unit_label.pack_forget()
        self._fit_value_row()
        self._show_value()

    def _fit_value_row(self):
        """Hold the value row at the height its own fonts ask for.

        The height comes from the fonts, because a label reports the size
        it asks for one idle pass after the font it draws with changes.
        """
        height = self._value_font.metrics("linespace") + self._label_chrome
        if self._unit_shown:
            height = max(
                height,
                self._unit_font.metrics("linespace")
                + self._label_chrome
                + HERO_UNIT_TOP,
            )
        if height != self._row_height:
            self._row_height = height
            self.value_row.configure(height=height)

    def _show_value(self):
        available = 0
        if self._width:
            available = max(1, self._width - 2 * HERO_PAD - 2)
            if self._unit_shown:
                available -= HERO_UNIT_GAP + self._unit_font.measure(
                    self.metric.unit
                )
        shown = elide(self._value, self._value_font.measure, available)
        if shown != self._shown_value:
            self._shown_value = shown
            self.value_label.configure(text=shown)

    def update_value(self, text, numeric=None, now=None, *, series=None):
        if text != self._value:
            self._value = text
            self._show_value()
        if series is not None:
            self.sparkline.set_series(series, now=now)
        elif numeric is not None:
            self.sparkline.push(numeric, now=now)


class _CellVar:
    """Lightweight value proxy matching StringVar.get()/set() without Tcl overhead."""

    __slots__ = ("_panel", "_key")

    def __init__(self, panel, key):
        self._panel = panel
        self._key = key

    def get(self):
        return self._panel.get_value(self._key)

    def set(self, value):
        self._panel.set_value(self._key, value)


class DataPanel(tk.Frame):
    """Canvas-backed titled table of metric rows with one child widget per panel.

    Replacing per-row Label and StatusField widgets with canvas text items
    keeps Win32 HWND count minimal, eliminates per-cell tkfont.Font instances,
    and avoids cascading layout/repaint stalls when switching tabs on Windows.
    Hover descriptions and click-to-copy work across every row.
    """

    def __init__(
        self,
        master,
        title,
        metrics,
        palette,
        describe=None,
        *,
        fonts=None,
        multi_column=False,
    ):
        super().__init__(
            master,
            bg=palette.panel,
            highlightbackground=palette.border,
            highlightthickness=1,
        )
        self.title = title
        self.metrics = tuple(metrics)
        self.palette = palette
        self._describe = describe
        self._multi_column = bool(multi_column)
        self._fitted = None
        self._columns = 1
        self._rows_per_col = max(1, len(self.metrics))
        self._col_width = PANEL_MIN_WIDTH
        self._value_limit = PANEL_VALUE_WIDTH
        self._label_limit = PANEL_MIN_WIDTH
        self._hover = None
        self._flash_after = {}
        root = self.winfo_toplevel()
        self._title_font = (
            fonts["panel_title"]
            if fonts is not None
            else tkfont.Font(root=root, font=ui_font(9, bold=True))
        )
        self._label_font = (
            fonts["panel_label"]
            if fonts is not None
            else tkfont.Font(root=root, font=ui_font(9))
        )
        self._value_font = (
            fonts["panel_value"]
            if fonts is not None
            else tkfont.Font(root=root, font=mono_font(10))
        )
        self._title_height = self._title_font.metrics("linespace")
        self._row_height = (
            max(
                self._label_font.metrics("linespace"),
                self._value_font.metrics("linespace"),
            )
            + PANEL_ROW_PAD
        )
        self._top_y = 8 + self._title_height + 6
        self._widest_label = max(
            (self._label_font.measure(metric.label) for metric in self.metrics),
            default=0,
        )
        self._values = {metric.key: "--" for metric in self.metrics}
        self._shown_labels = {metric.key: metric.label for metric in self.metrics}
        self._shown_values = {metric.key: "--" for metric in self.metrics}
        self._value_colors = {metric.key: palette.muted for metric in self.metrics}
        self.variables = {
            metric.key: _CellVar(self, metric.key) for metric in self.metrics
        }
        self._metrics_by_key = {metric.key: metric for metric in self.metrics}

        self._canvas_height = self._top_y + len(self.metrics) * self._row_height + 6
        self.canvas = tk.Canvas(
            self,
            bg=palette.panel,
            highlightthickness=0,
            bd=0,
            takefocus=0,
            width=1,
            height=self._canvas_height,
        )
        self.canvas.pack(fill="both", expand=True)

        self._title_id = self.canvas.create_text(
            PANEL_PAD,
            8,
            text=title.upper(),
            fill=palette.heading,
            font=self._title_font,
            anchor="nw",
        )
        self._label_ids = {}
        self._value_ids = {}
        self._col_separators = []
        for index, metric in enumerate(self.metrics):
            y = self._top_y + index * self._row_height + self._row_height // 2
            self._label_ids[metric.key] = self.canvas.create_text(
                PANEL_PAD,
                y,
                text=metric.label,
                fill=palette.muted,
                font=self._label_font,
                anchor="w",
            )
            self._value_ids[metric.key] = self.canvas.create_text(
                PANEL_MIN_WIDTH - PANEL_PAD,
                y,
                text="--",
                fill=palette.muted,
                font=self._value_font,
                anchor="e",
            )

        self.tooltip = Tooltip(
            self.canvas,
            self._hover_tooltip,
            **palette.tooltip_options(),
        )
        self.canvas.bind("<Motion>", self._on_motion, add="+")
        self.canvas.bind("<Leave>", self._on_leave, add="+")
        self.canvas.bind("<Button-1>", self._on_click, add="+")
        self.bind("<Configure>", self._on_configure, add="+")
        self.bind("<Destroy>", self._on_destroy, add="+")

    def label_tooltip(self, metric):
        description = self._describe(metric.key) if self._describe else ""
        return f"{metric.label}\n\n{description}" if description else metric.label

    def value_tooltip(self, metric):
        return f"{metric.label}\n{self._values[metric.key]}\nClick to copy"

    def get_value(self, key):
        return self._values[key]

    def shown_label(self, key):
        return self._shown_labels[key]

    def shown_value(self, key):
        return self._shown_values[key]

    def _hover_tooltip(self):
        if self._hover is None:
            return ""
        metric, side = self._hover
        return self.value_tooltip(metric) if side == "value" else self.label_tooltip(metric)

    def _hit_test(self, x, y):
        if y < self._top_y or not self.metrics:
            return None
        row = int((y - self._top_y) // self._row_height)
        if not 0 <= row < self._rows_per_col:
            return None
        col = 0
        if self._columns > 1:
            inner_x = x - PANEL_PAD
            if inner_x < 0:
                return None
            stride = self._col_width + PANEL_COLUMN_GAP
            col = int(inner_x // stride)
            if not 0 <= col < self._columns:
                return None
            local_x = inner_x - col * stride
            if local_x > self._col_width:
                return None
        else:
            local_x = x - PANEL_PAD
        index = col * self._rows_per_col + row
        if not 0 <= index < len(self.metrics):
            return None
        metric = self.metrics[index]
        value_start = self._col_width - self._value_limit
        side = "value" if local_x >= value_start else "label"
        return metric, side

    def _on_motion(self, event):
        hit = self._hit_test(event.x, event.y)
        if hit == self._hover:
            return
        self._hover = hit
        cursor = "hand2" if (hit is not None and hit[1] == "value") else ""
        if self.canvas.cget("cursor") != cursor:
            self.canvas.configure(cursor=cursor)
        self.tooltip.hide()
        if hit is not None:
            self.tooltip._schedule()

    def _on_leave(self, _event=None):
        self._hover = None
        if self.canvas.cget("cursor"):
            self.canvas.configure(cursor="")
        self.tooltip.hide()

    def _on_click(self, event):
        hit = self._hit_test(event.x, event.y)
        if hit is None or hit[1] != "value":
            return None
        metric, _side = hit
        key = metric.key
        self.clipboard_clear()
        self.clipboard_append(self._values[key])
        self.canvas.itemconfigure(self._value_ids[key], fill=self.palette.green)
        previous = self._flash_after.pop(key, None)
        if previous is not None:
            try:
                self.after_cancel(previous)
            except tk.TclError:
                pass
        self._flash_after[key] = self.after(
            600, lambda key=key: self._restore_value_color(key)
        )
        return "break"

    def _restore_value_color(self, key):
        self._flash_after.pop(key, None)
        if not self.winfo_exists():
            return
        self.canvas.itemconfigure(
            self._value_ids[key], fill=self._value_colors[key]
        )

    def _on_destroy(self, event):
        if event.widget is not self:
            return
        for handle in self._flash_after.values():
            try:
                self.after_cancel(handle)
            except tk.TclError:
                pass
        self._flash_after.clear()

    def _on_configure(self, event):
        if event.widget is self:
            self.fit(event.width)

    def fit(self, width):
        """Lay out columns, elided labels, and values for this pixel width."""
        if width <= 1 or width == self._fitted or not self.metrics:
            return
        self._fitted = width
        border = int(self.cget("highlightthickness"))
        inner_width = max(1, width - 2 * border - PANEL_FIT_SLACK)
        usable = max(1, inner_width - 2 * PANEL_PAD)
        if self._multi_column and len(self.metrics) > 4:
            columns = max(
                1,
                min(
                    DYNAMIC_MAX_COLUMNS,
                    (usable + PANEL_COLUMN_GAP)
                    // (DYNAMIC_COLUMN_MIN_WIDTH + PANEL_COLUMN_GAP),
                ),
            )
        else:
            columns = 1
        self._columns = columns
        self._rows_per_col = (len(self.metrics) + columns - 1) // columns
        col_width = max(
            1,
            (usable - (columns - 1) * PANEL_COLUMN_GAP) // columns,
        )
        self._col_width = col_width
        available = max(1, col_width - PANEL_GAP)
        label_width, value_width = split_label_value(
            available,
            self._widest_label,
            PANEL_VALUE_WIDTH,
            PANEL_VALUE_MIN_WIDTH,
        )
        self._label_limit = max(1, label_width)
        self._value_limit = max(1, value_width)

        total_height = self._top_y + self._rows_per_col * self._row_height + 6
        if total_height != self._canvas_height:
            self._canvas_height = total_height
            self.canvas.configure(height=total_height)

        for sep_id in self._col_separators:
            self.canvas.delete(sep_id)
        self._col_separators.clear()
        if columns > 1:
            for col in range(1, columns):
                sep_x = (
                    PANEL_PAD
                    + col * col_width
                    + (col - 1) * PANEL_COLUMN_GAP
                    + PANEL_COLUMN_GAP // 2
                )
                self._col_separators.append(
                    self.canvas.create_line(
                        sep_x,
                        self._top_y,
                        sep_x,
                        total_height - 6,
                        fill=self.palette.border,
                    )
                )

        measure_label = self._label_font.measure
        measure_value = self._value_font.measure
        for index, metric in enumerate(self.metrics):
            col, row = divmod(index, self._rows_per_col)
            col_left = PANEL_PAD + col * (col_width + PANEL_COLUMN_GAP)
            col_right = col_left + col_width
            y = self._top_y + row * self._row_height + self._row_height // 2
            lid = self._label_ids[metric.key]
            vid = self._value_ids[metric.key]
            self.canvas.coords(lid, col_left, y)
            self.canvas.coords(vid, col_right, y)
            shown_lbl = elide_middle(
                metric.label, measure_label, self._label_limit
            )
            if shown_lbl != self._shown_labels[metric.key]:
                self._shown_labels[metric.key] = shown_lbl
                self.canvas.itemconfigure(lid, text=shown_lbl)
            shown_val = elide(
                self._values[metric.key], measure_value, self._value_limit
            )
            if shown_val != self._shown_values[metric.key]:
                self._shown_values[metric.key] = shown_val
                self.canvas.itemconfigure(vid, text=shown_val)

    def set_value(self, key, value):
        if value == self._values[key]:
            return
        self._values[key] = value
        shown = elide(value, self._value_font.measure, self._value_limit)
        color = self.palette.muted if value == "--" else self.palette.text
        self._value_colors[key] = color
        options = {}
        if shown != self._shown_values[key]:
            self._shown_values[key] = shown
            options["text"] = shown
        if key not in self._flash_after:
            options["fill"] = color
        if options:
            self.canvas.itemconfigure(self._value_ids[key], **options)


class PageConfigStrip(tk.Frame):
    """Compact horizontal bar showing the dynamic page configuration status."""

    def __init__(self, master, metrics, palette, describe=None):
        super().__init__(
            master,
            bg=palette.panel_alt,
            highlightbackground=palette.border,
            highlightthickness=1,
        )
        self.metrics = tuple(metrics)
        self.palette = palette
        self._describe = describe
        self._values = {metric.key: "--" for metric in self.metrics}
        self._vars = {}
        self.variables = {
            metric.key: _CellVar(self, metric.key) for metric in self.metrics
        }
        self.bar = FlowBar(
            self,
            bg=palette.panel_alt,
            spacing_x=14,
            spacing_y=3,
            pad_x=10,
            pad_y=5,
        )
        self.bar.pack(fill="x", expand=True)
        for metric in self.metrics:
            cluster = Cluster(self.bar, bg=palette.panel_alt)
            label = tk.Label(
                cluster,
                text=f"{metric.label}:",
                bg=palette.panel_alt,
                fg=palette.muted,
                font=ui_font(9),
            )
            label.pack(side="left", padx=(0, 4))
            Tooltip(
                label,
                lambda metric=metric: self.label_tooltip(metric),
                **palette.tooltip_options(),
            )
            var = tk.StringVar(self, value="--")
            self._vars[metric.key] = var
            field = StatusField(
                cluster,
                var,
                title=metric.label,
                background=palette.panel_alt,
                foreground=palette.text,
                font=mono_font(9, bold=metric.key == "page_configuration"),
                copy_feedback=palette.green,
                tooltip_options=palette.tooltip_options(),
            )
            field.pack(side="left")
            self.bar.add(cluster)

    def label_tooltip(self, metric):
        description = self._describe(metric.key) if self._describe else ""
        return f"{metric.label}\n\n{description}" if description else metric.label

    def get_value(self, key):
        return self._values[key]

    def set_value(self, key, value):
        if value == self._values[key]:
            return
        self._values[key] = value
        self._vars[key].set(value)

    def layout(self, width):
        self.bar.layout(width)


class DynamicTabView(tk.Frame):
    """Dynamic tab container: compact Page configuration strip over full-width Dynamic page."""

    def __init__(self, master, strip_metrics, page_metrics, palette, describe, fonts):
        super().__init__(master, bg=palette.bg)
        self.strip = PageConfigStrip(self, strip_metrics, palette, describe)
        self.panel = DataPanel(
            self,
            "Dynamic page",
            page_metrics,
            palette,
            describe,
            fonts=fonts,
            multi_column=True,
        )
        self.columns = 1
        self.strip.pack(side="top", fill="x", pady=(0, 6))
        self.panel.pack(side="top", fill="both", expand=True)

    def minimum_column_width(self):
        return PANEL_MIN_WIDTH

    def layout(self, width):
        if width <= 1:
            return
        self.strip.layout(width)
        self.panel.fit(width)
        self.columns = self.panel._columns


STATUS_FIELDS = (
    ("source_var", "Telemetry source", "text", "left",
     "Source: PCAN_USBBUS1, 500000 bit/s"),
    ("schema_var", "Wire schema state", "amber", "left",
     "Schema: MISMATCH, received v255/profile 255/CRC FFFF; expected v255/profile 255/CRC FFFF"),
    ("rate_var", "Group and frame rates", "cyan", "left",
     "Groups: 100.0 Hz | Frames: 1000.0 Hz"),
    ("loss_var", "Loss and integrity counters", "muted", "left",
     "Loss: 0 | Incomplete: 0 | Malformed: 0 | Source drops: 0"),
    ("control_var", "Last stream command", "cyan", "right",
     "Control: START queued"),
    ("record_var", "MLG recording", "amber", "right", "MLG: recording"),
    ("raw_record_var", "Raw bus recording", "amber", "right", "TRC: recording"),
    ("feed_var", "Live value feed", "muted", "right",
     "Feed: udp 127.0.0.1:47809, 999999 sent"),
    ("error_var", "Last application exception", "red", "left",
     "Application error: event processing"),
)
# A transport button shows the icon of the action it takes next.
STREAM_ICONS = {"start": "broadcast", "stop": "stop"}
RECORD_ICONS = {False: "dot", True: "stop"}
THEME_CAPTIONS = {"dark": "LIGHT", "light": "DARK"}
THEME_ICONS = {"dark": "sun", "light": "moon"}
PLAY_CAPTIONS = {False: "PLAY", True: "PAUSE"}
PLAY_ICONS = {False: "play", True: "pause"}
TAB_ICONS = {"Primary": "gauge", "Extended": "list", "Dynamic": "broadcast"}
REPLAY_STEP_SECONDS = 5.0
REPLAY_NOTE_CHARACTERS = 28
REPLAY_FILETYPES = (
    ("Replay files", "*.trc *.mlg *.log *.txt"),
    ("PEAK trace", "*.trc"),
    ("Dashboard MLG recording", "*.mlg"),
    ("candump log", "*.log *.txt"),
    ("All files", "*.*"),
)
RUN_TOOLTIPS = {
    "0-100": (
        "0-100 km/h: armed at standstill, started by the first ABS speed "
        "above zero (about 1.5 km/h), stopped where the speed crosses "
        "100 km/h. Last run and best run of this source."
    ),
    "100-200": (
        "100-200 km/h: armed below 97 km/h, timed between the crossings of "
        "100 and 200 km/h. Last run and best run of this source."
    ),
}


class DashboardApp:
    def __init__(self, root, args, *, controller=None):
        self.root = root
        self.args = args
        self.closed = False
        self.controller = (
            DashboardController(
                profile=args.profile,
                can_id=args.can_id,
                tick_divisor=args.tick_divisor,
                schema=args.schema,
                configurations=getattr(
                    args,
                    "configurations",
                    can_telemetry.DEFAULT_CONFIGURATION_FRAMES,
                ),
                bitrate=args.bitrate,
                reset_channel=args.reset_channel,
                replay_speed=getattr(args, "replay_speed", 1.0),
                replay_loop=getattr(args, "replay_loop", False),
                publish_udp=getattr(args, "publish_udp", None),
                settings_path=getattr(args, "settings", None),
                inbox=Inbox(),
                log=LOG,
                on_source_status=self._on_source_status_changed,
                on_control_status=self._on_control_status_changed,
                on_stream_command=self._on_stream_command_changed,
                on_autostart_reset=self._on_autostart_reset,
                on_record_status=self._on_record_status_changed,
                on_raw_record_status=self._on_raw_record_status_changed,
                on_record_state=self._on_record_state_changed,
                on_feed_status=self._on_feed_status_changed,
                on_replay_bar=self._sync_replay_bar,
                on_replay_controls=self._sync_replay_controls,
                on_replay_note=self._on_replay_note_changed,
                on_settings_error=self._on_settings_error,
            )
            if controller is None
            else controller
        )
        self.source_button_active = None
        self.palette = PALETTES[self.settings.theme]
        self.hero_cards = {}
        self.data_panels = []
        self.tab_panels = []
        self.panel_grids = []
        self.tab_buttons = []
        self.active_tab = 0
        self.picker = None
        self.feed_dialog = None
        self.status_dot_color = None
        self.run_colors = {}
        self.scrub_position = None
        self.fonts = None
        self._var_cache = {}
        self._create_variables()
        self._restart_feed()
        self.root.title(f"{PRODUCT_NAME} v{__version__}")
        self._apply_initial_geometry()
        self._build_window()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        for sequence, handler in (
            ("<space>", self._on_replay_key_play),
            ("<Left>", lambda event: self._on_replay_key_step(event, -1)),
            ("<Right>", lambda event: self._on_replay_key_step(event, 1)),
            ("<Home>", self._on_replay_key_home),
        ):
            self.root.bind(sequence, handler, add="+")
        if sys.platform == "darwin":
            self.root.tk.createcommand("::tk::mac::Quit", self.close)
        self.root.after(POLL_INTERVAL_MS, self._poll)
        self.root.after(REFRESH_INTERVAL_MS, self._refresh_tick)
        if args.demo:
            self.root.after(200, self.start_demo)
        elif args.replay:
            self.root.after(200, lambda: self.start_replay(args.replay))
        elif not args.no_auto_connect:
            self.root.after(300, self.start_pcan)
        if args.record is not None:
            self.root.after(500, lambda: self.start_recording(args.record))

    def _create_variables(self):
        """Own every displayed value outside the widgets.

        A theme change rebuilds the widgets; the values survive it here.
        """
        self.status_var = tk.StringVar(self.root, value="DISCONNECTED")
        self.channel_var = tk.StringVar(self.root, value=self.args.channel)
        self.can_id_var = tk.StringVar(self.root, value=f"0x{self.args.can_id:03X}")
        self.active_var = tk.BooleanVar(self.root, value=not self.args.listen_only)
        self.source_var = tk.StringVar(self.root, value="Source: not connected")
        self.schema_var = tk.StringVar(self.root, value="Schema: waiting")
        self.rate_var = tk.StringVar(self.root, value="Groups: 0.0 Hz | Frames: 0.0 Hz")
        self.loss_var = tk.StringVar(self.root, value="Loss: 0 | Incomplete: 0 | Malformed: 0")
        self.control_var = tk.StringVar(self.root, value="Control: idle")
        self.record_var = tk.StringVar(self.root, value="MLG: idle")
        self.raw_record_var = tk.StringVar(
            self.root,
            value="TRC: idle" if self.settings.record_trc else "TRC: off",
        )
        self.feed_var = tk.StringVar(self.root, value="Feed: off")
        self.error_var = tk.StringVar(self.root, value="")
        self.run_value_vars = {
            name: tk.StringVar(self.root, value="--")
            for name in RUN_TOOLTIPS
        }
        self.run_best_vars = {
            name: tk.StringVar(self.root, value="best --")
            for name in RUN_TOOLTIPS
        }
        self.replay_time_var = tk.StringVar(self.root, value="0:00.0 / 0:00.0")
        self.replay_note_var = tk.StringVar(self.root, value="")
        self.health_vars = {
            key: tk.StringVar(self.root, value=f"{key}=--")
            for key, _title, _sample in HEALTH_FIELDS
        }

    def _create_fonts(self):
        return {
            "panel_title": tkfont.Font(root=self.root, font=ui_font(9, bold=True)),
            "panel_label": tkfont.Font(root=self.root, font=ui_font(9)),
            "panel_value": tkfont.Font(root=self.root, font=mono_font(10)),
            "hero_title": tkfont.Font(root=self.root, font=ui_font(8, bold=True)),
            "hero_unit": tkfont.Font(root=self.root, font=ui_font(8)),
            "hero_values": {},
        }

    def _build_window(self):
        """Build every widget in the current palette, replacing older ones."""
        for child in self.root.winfo_children():
            child.destroy()
        self.fonts = self._create_fonts()
        self._var_cache = {}
        self.hero_cards = {}
        self.data_panels = []
        self.tab_panels = []
        self.panel_grids = []
        self.tab_buttons = []
        self.picker = None
        self.feed_dialog = None
        self.source_button_active = None
        self.status_dot_color = None
        self.run_colors = {}
        self.root.configure(bg=self.palette.bg)
        self._configure_styles()
        self._build_header()
        self._build_status_bar()
        self._build_timer_bar()
        self._build_replay_bar()
        self._build_health_bar()
        self._build_content()
        self._sync_source_button()
        self._sync_record_button()
        self._sync_timer_bar()
        self._sync_replay_bar()

    def _apply_initial_geometry(self):
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        width = max(
            MIN_WINDOW_WIDTH,
            min(PREFERRED_WINDOW_WIDTH, screen_width - 80),
        )
        height = max(
            MIN_WINDOW_HEIGHT,
            min(PREFERRED_WINDOW_HEIGHT, screen_height - 120),
        )
        left = max(0, (screen_width - width) // 2)
        top = max(0, (screen_height - height) // 3)
        self.root.geometry(f"{width}x{height}+{left}+{top}")
        self.root.minsize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)

    def _configure_styles(self):
        palette = self.palette
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "Dashboard.Vertical.TScrollbar",
            background=palette.panel_alt,
            troughcolor=palette.bg,
            bordercolor=palette.border,
            arrowcolor=palette.muted,
            darkcolor=palette.panel_alt,
            lightcolor=palette.panel_alt,
        )
        style.map(
            "Dashboard.Vertical.TScrollbar",
            background=[("active", palette.border)],
        )

    def _tool_button(self, master, text, command, tooltip, **options):
        return ToolButton(
            master,
            text=text,
            command=command,
            colors=self.palette.button_colors(),
            tooltip=tooltip,
            tooltip_options=self.palette.tooltip_options(),
            font=ui_font(9, bold=True),
            **options,
        )

    def _build_header(self):
        palette = self.palette
        header = FlowBar(self.root, bg=palette.bg, spacing_x=5, spacing_y=5)
        header.pack(side="top", fill="x", padx=12, pady=(7, 5))
        self.title_label = header.add(tk.Label(
            header,
            text=f"{PRODUCT_SHORT_NAME} v{__version__}",
            bg=palette.bg,
            fg=palette.muted,
            font=ui_font(10, bold=True),
        ))

        link = Cluster(header, bg=palette.bg)
        self.status_dot = tk.Label(
            link,
            text="\u25cf",
            bg=palette.bg,
            fg=palette.muted,
            font=ui_font(11),
        )
        self.status_dot.pack(side="left", padx=(6, 4))
        self.status_field = StatusField(
            link,
            self.status_var,
            title="Link state",
            background=palette.bg,
            foreground=palette.muted,
            font=ui_font(10, bold=True),
            copy_feedback=palette.green,
            tooltip_options=palette.tooltip_options(),
        )
        self.status_field.pack(side="left")
        header.add(link)

        header.add(
            self._control_entry(header, "CH", self.channel_var, 13),
            align="right",
        )
        header.add(
            self._control_entry(header, "ID", self.can_id_var, 6),
            align="right",
        )
        self.active_button = self._tool_button(
            header,
            "ACK",
            self.toggle_active,
            "Active/ACK PCAN state: the adapter acknowledges frames and can "
            "send START and STOP. Off selects listen-only. It applies at the "
            "next connect.",
            icon="exchange",
            lit=self.active_var.get(),
        )
        header.add(self.active_button, align="right")
        self.source_button = self._tool_button(
            header,
            "CONNECT",
            self.toggle_source,
            "Open or close the PCAN channel",
            icon="plug",
        )
        header.add(self.source_button, align="right")
        header.add(
            self._tool_button(
                header,
                "DEMO",
                self.start_demo,
                "Run the deterministic demo source",
                icon="flask",
            ),
            align="right",
        )
        header.add(
            self._tool_button(
                header,
                "REPLAY",
                self.select_replay,
                "Replay a PEAK TRC 1.1 trace, a dashboard MLG recording, or a "
                "compact candump log",
                icon="folder",
            ),
            align="right",
        )
        self.stream_button = self._tool_button(
            header,
            "STREAM",
            self.toggle_stream,
            "Send START or STOP to the ECU telemetry stream",
            icon=STREAM_ICONS[self.controller.stream_command],
            lit=self.controller.stream_command == "stop",
        )
        header.add(self.stream_button, align="right")
        self.autostart_button = self._tool_button(
            header,
            "AUTO",
            self.toggle_autostart,
            "Toggle ECU CAN telemetry stream on startup (persisted in EEPROM "
            "via 0x6F1; lit when enabled, '...' while saving to EEPROM)",
            icon="check",
            lit=False,
        )
        header.add(self.autostart_button, align="right")
        self.record_button = self._tool_button(
            header,
            "REC",
            self.toggle_recording,
            "Record the telemetry to an MLG file",
            icon=RECORD_ICONS[False],
            lit_role="record",
        )
        header.add(self.record_button, align="right")
        self.trc_button = self._tool_button(
            header,
            "TRC",
            self.toggle_record_trc,
            "Also record raw CAN bus traffic to a paired .trc file alongside "
            ".mlg (applies to the next recording)",
            icon="floppy",
            lit=self.settings.record_trc,
        )
        header.add(self.trc_button, align="right")
        self.feed_button = self._tool_button(
            header,
            "FEED",
            self.open_feed_dialog,
            "Send live values to RomRaider Logger for the table overlay",
            icon="share",
            lit=self.feed is not None,
        )
        header.add(self.feed_button, align="right")
        header.add(
            self._tool_button(
                header,
                "CARDS",
                self.open_hero_picker,
                "Choose the cards of the top row",
                icon="grid",
            ),
            align="right",
        )
        self.timer_button = self._tool_button(
            header,
            "0-100",
            self.toggle_timer,
            "Show or hide the 0-100 and 100-200 km/h timers",
            icon="stopwatch",
            lit=self.settings.timer,
        )
        header.add(self.timer_button, align="right")
        self.theme_button = self._tool_button(
            header,
            THEME_CAPTIONS[palette.name],
            self.toggle_theme,
            "Switch between the dark theme and the daylight theme",
            icon=THEME_ICONS[palette.name],
        )
        header.add(self.theme_button, align="right")

    def _build_status_bar(self):
        palette = self.palette
        bar = FlowBar(
            self.root,
            bg=palette.panel_alt,
            highlightbackground=palette.border,
            highlightthickness=1,
            spacing_x=14,
            spacing_y=4,
            pad_x=10,
            pad_y=4,
        )
        bar.pack(side="top", fill="x", padx=12, pady=(0, 7))
        self.status_bar = bar
        for name, title, role, align, sample in STATUS_FIELDS:
            if name == "feed_var" and self.feed is None:
                sample = self.feed_var.get()
            bar.add(
                self._status_field(
                    bar,
                    getattr(self, name),
                    title,
                    getattr(palette, role),
                    sample,
                    anchor="e" if align == "right" else "w",
                ),
                align=align,
            )

    def _build_health_bar(self):
        palette = self.palette
        bar = FlowBar(
            self.root,
            bg=palette.panel_alt,
            spacing_x=14,
            spacing_y=4,
            pad_x=10,
            pad_y=4,
        )
        bar.pack(side="bottom", fill="x", padx=12, pady=(0, 7))
        for key, title, sample in HEALTH_FIELDS:
            bar.add(
                self._status_field(
                    bar,
                    self.health_vars[key],
                    title,
                    palette.muted,
                    sample,
                )
            )

    def _build_timer_bar(self):
        """The acceleration timers; the 0-100 button shows the bar."""
        palette = self.palette
        bar = FlowBar(self.root, bg=palette.bg, spacing_x=18, spacing_y=4)
        self.timer_bar = bar
        self.run_value_labels = {}
        for name, tooltip in RUN_TOOLTIPS.items():
            cluster = Cluster(bar, bg=palette.bg)
            title = tk.Label(
                cluster,
                text=name,
                bg=palette.bg,
                fg=palette.muted,
                font=ui_font(9, bold=True),
            )
            title.pack(side="left", padx=(0, 6))
            value = tk.Label(
                cluster,
                textvariable=self.run_value_vars[name],
                width=8,
                anchor="e",
                bg=palette.bg,
                fg=palette.text,
                font=mono_font(14, bold=True),
            )
            value.pack(side="left")
            best = tk.Label(
                cluster,
                textvariable=self.run_best_vars[name],
                width=14,
                anchor="w",
                bg=palette.bg,
                fg=palette.muted,
                font=mono_font(9),
            )
            best.pack(side="left", padx=(8, 0))
            for widget in (title, value, best):
                Tooltip(widget, tooltip, **palette.tooltip_options())
            self.run_value_labels[name] = value
            bar.add(cluster)
        bar.add(
            self._tool_button(
                bar,
                "RESET TIMES",
                self.reset_acceleration,
                "Clear the last and best 0-100 and 100-200 km/h times",
                icon="circular-arrow",
            ),
            align="right",
        )

    def _build_replay_bar(self):
        """Transport controls and the scrub line of a loaded replay."""
        palette = self.palette
        bar = tk.Frame(
            self.root,
            bg=palette.panel_alt,
            highlightbackground=palette.border,
            highlightthickness=1,
        )
        self.replay_bar = bar
        controls = tk.Frame(bar, bg=palette.panel_alt)
        controls.pack(side="left", padx=(6, 0), pady=4)
        self.play_button = self._tool_button(
            controls,
            PLAY_CAPTIONS[False],
            self.toggle_play,
            "Play or pause the replay (Space)",
            icon=PLAY_ICONS[False],
            pady=1,
        )
        self.loop_button = self._tool_button(
            controls,
            "LOOP",
            self.toggle_loop,
            "Repeat the replay, or the region between IN and OUT",
            icon="repeat",
            pady=1,
        )
        self.loop_in_button = self._tool_button(
            controls,
            "IN",
            self.toggle_loop_in,
            "Start the loop region at the current position; click again "
            "to clear it",
            icon="mark-in",
            pady=1,
        )
        self.loop_out_button = self._tool_button(
            controls,
            "OUT",
            self.toggle_loop_out,
            "End the loop region at the current position; click again "
            "to clear it",
            icon="mark-out",
            pady=1,
        )
        self.save_loop_button = self._tool_button(
            controls,
            "SAVE LOOP",
            self.save_loop,
            "Save the region between IN and OUT, or the whole replay, to a "
            "new file in the format of the replay",
            icon="floppy",
            pady=1,
        )
        self.speed_button = self._tool_button(
            controls,
            "1x",
            self.cycle_speed,
            "Replay speed; click for the next of 0.25x to 8x",
            icon="fast-forward",
            pady=1,
        )
        for button in (
            self.play_button,
            self.loop_button,
            self.loop_in_button,
            self.loop_out_button,
            self.save_loop_button,
            self.speed_button,
        ):
            button.pack(side="left", padx=(0, 4))
        self.replay_time_label = tk.Label(
            bar,
            textvariable=self.replay_time_var,
            width=17,
            anchor="e",
            bg=palette.panel_alt,
            fg=palette.cyan,
            font=mono_font(9),
        )
        self.replay_time_label.pack(side="right", padx=(0, 8))
        self.replay_note = StatusField(
            bar,
            self.replay_note_var,
            title="Saved loop",
            background=palette.panel_alt,
            foreground=palette.amber,
            font=mono_font(9),
            copy_feedback=palette.green,
            anchor="e",
            sample="0" * REPLAY_NOTE_CHARACTERS,
            tooltip_options=palette.tooltip_options(),
        )
        self.timeline_canvas = tk.Canvas(
            bar,
            width=160,
            height=24,
            bg=palette.panel_alt,
            highlightthickness=0,
            cursor="hand2",
        )
        self.timeline_canvas.pack(
            side="left", fill="x", expand=True, padx=8, pady=4
        )
        Tooltip(
            self.timeline_canvas,
            "Click or drag to move the replay; Left and Right step 5 s, "
            "Home returns to the loop start",
            **palette.tooltip_options(),
        )
        self.timeline_canvas.bind(
            "<Configure>", lambda _event: self._draw_timeline(), add="+"
        )
        self.timeline_canvas.bind("<Button-1>", self._on_timeline_drag, add="+")
        self.timeline_canvas.bind("<B1-Motion>", self._on_timeline_drag, add="+")
        self.timeline_canvas.bind(
            "<ButtonRelease-1>", self._on_timeline_release, add="+"
        )
        self._sync_replay_note()

    def _sync_timer_bar(self):
        bar = getattr(self, "timer_bar", None)
        if bar is None:
            return
        shown = self.settings.timer
        if shown and not bar.winfo_manager():
            bar.pack(
                side="top",
                fill="x",
                padx=12,
                pady=(0, 6),
                after=self.status_bar,
            )
        elif not shown and bar.winfo_manager():
            bar.pack_forget()
        self.timer_button.configure(lit=shown)

    def _sync_replay_bar(self):
        bar = getattr(self, "replay_bar", None)
        if bar is None:
            return
        if self.player is None:
            if bar.winfo_manager():
                bar.pack_forget()
            return
        if not bar.winfo_manager():
            above = (
                self.timer_bar
                if self.timer_bar.winfo_manager()
                else self.status_bar
            )
            bar.pack(
                side="top",
                fill="x",
                padx=12,
                pady=(0, 7),
                after=above,
            )
        self._sync_replay_controls()

    def _sync_replay_note(self):
        note = getattr(self, "replay_note", None)
        if note is None:
            return
        shown = bool(self.replay_note_var.get())
        if shown and not note.winfo_manager():
            note.pack(side="right", padx=(0, 8), before=self.timeline_canvas)
        elif not shown and note.winfo_manager():
            note.pack_forget()

    def _sync_replay_controls(self):
        player = self.player
        if player is None or getattr(self, "play_button", None) is None:
            return
        self.play_button.configure(
            text=PLAY_CAPTIONS[player.playing],
            icon=PLAY_ICONS[player.playing],
            lit=player.playing,
        )
        self.loop_button.configure(lit=player.loop)
        self.loop_in_button.configure(lit=player.loop_in is not None)
        self.loop_out_button.configure(lit=player.loop_out is not None)
        self.speed_button.configure(text=f"{player.speed:g}x")
        self._refresh_replay()

    def _describe(self, key):
        """What a metric means; the selected map adds its source."""
        return self.controller.describe_metric(key)

    def _timeline_bounds(self):
        width = self.timeline_canvas.winfo_width()
        return 6, max(7, width - 6)

    def _timeline_x(self, seconds):
        left, right = self._timeline_bounds()
        duration = self.player.duration
        share = seconds / duration if duration > 0 else 0.0
        return left + max(0.0, min(1.0, share)) * (right - left)

    def _timeline_seconds(self, x):
        left, right = self._timeline_bounds()
        share = (x - left) / (right - left)
        return max(0.0, min(1.0, share)) * self.player.duration

    def _on_timeline_drag(self, event):
        if self.player is None:
            return
        self.scrub_position = self._timeline_seconds(event.x)
        self._refresh_replay()

    def _on_timeline_release(self, event):
        if self.player is None:
            return
        self.scrub_position = None
        self._replay_seek(self._timeline_seconds(event.x))
        self._refresh_replay()

    def _draw_timeline(self):
        canvas = getattr(self, "timeline_canvas", None)
        player = self.player
        if canvas is None or player is None:
            return
        palette = self.palette
        canvas.delete("all")
        height = max(canvas.winfo_height(), 12)
        middle = height // 2
        left, right = self._timeline_bounds()
        canvas.create_rectangle(
            left, middle - 2, right, middle + 2,
            fill=palette.border, outline="",
        )
        if player.loop_in is not None or player.loop_out is not None:
            start, stop = player.region()
            canvas.create_rectangle(
                self._timeline_x(start), middle - 6,
                self._timeline_x(stop), middle + 6,
                fill="", outline=palette.cyan, width=1,
            )
        position = (
            player.position
            if self.scrub_position is None
            else self.scrub_position
        )
        cursor = self._timeline_x(position)
        canvas.create_rectangle(
            left, middle - 2, cursor, middle + 2,
            fill=palette.heading, outline="",
        )
        canvas.create_line(
            cursor, 2, cursor, height - 2, fill=palette.text, width=2
        )

    def _refresh_replay(self):
        player = self.player
        if player is None:
            return
        position = (
            player.position
            if self.scrub_position is None
            else self.scrub_position
        )
        self.replay_time_var.set(
            f"{format_replay_time(position)} / "
            f"{format_replay_time(player.duration)}"
        )
        self._draw_timeline()

    def _refresh_timers(self, runs=None):
        if not self.settings.timer:
            return
        palette = self.palette
        if runs is None:
            runs = tuple(
                (run.name, run.elapsed(), None if run.last is None else run.last.seconds, None if run.best is None else run.best.seconds)
                for run in self.model.drive.acceleration.runs
            )
        else:
            runs = tuple((run.name, run.elapsed, run.last, run.best) for run in runs)
        for name, elapsed, last_s, best_s in runs:
            if elapsed is not None:
                text, color = f"{elapsed:.2f} s", palette.amber
            elif last_s is not None:
                text, color = f"{last_s:.2f} s", palette.text
            else:
                text, color = "--", palette.muted
            self.run_value_vars[name].set(text)
            if color != self.run_colors.get(name):
                self.run_colors[name] = color
                self.run_value_labels[name].configure(fg=color)
            best = "--" if best_s is None else f"{best_s:.2f} s"
            self.run_best_vars[name].set(f"best {best}")

    def _build_content(self):
        palette = self.palette
        content = ScrollableFrame(self.root, background=palette.bg)
        content.pack(side="top", fill="both", expand=True)
        body = content.content

        self.hero_row = HeroRow(body, spacing=6, bg=palette.bg)
        self.hero_row.pack(fill="x", padx=12 - self.hero_row.margin)
        self._build_hero_cards()

        tabs = tk.Frame(body, bg=palette.bg)
        tabs.pack(fill="x", padx=12, pady=(7, 0))
        host = tk.Frame(body, bg=palette.bg)
        host.pack(fill="both", expand=True, padx=12, pady=(4, 7))
        self.panel_host = host
        host.bind("<Configure>", self._layout_panel_grids, add="+")
        for index, (tab_name, definitions) in enumerate(self.presentation.tabs):
            button = self._tool_button(
                tabs,
                tab_name.upper(),
                lambda index=index: self.select_tab(index),
                f"Show the {tab_name.lower()} panels",
                icon=TAB_ICONS[tab_name],
                pady=2,
            )
            button.pack(side="left", padx=(0, 4))
            self.tab_buttons.append(button)
            if tab_name == "Dynamic":
                self.page_button = self._tool_button(
                    tabs,
                    "PAGE",
                    self.open_page_menu,
                    "Install a configuration of the dynamic page: the SET "
                    "and COMMIT frames go out 20 ms apart, and the page "
                    "echoes the configuration it carries",
                    icon="download",
                    pady=2,
                )
                self.page_button.pack(side="right")
                by_title = dict(definitions)
                strip_metrics = by_title.get("Page configuration", ())
                page_metrics = by_title.get("Dynamic page", ())
                tab_panels = []
                if strip_metrics and page_metrics and len(definitions) == 2:
                    view = DynamicTabView(
                        host,
                        strip_metrics,
                        page_metrics,
                        palette,
                        self._describe,
                        self.fonts,
                    )
                    self.panel_grids.append(view)
                    for item in ((view.strip, strip_metrics), (view.panel, page_metrics)):
                        tab_panels.append(item)
                        self.data_panels.append(item)
                    self.tab_panels.append(tuple(tab_panels))
                    continue
            panels = ResponsiveGrid(
                host,
                min_column_width=PANEL_MIN_WIDTH,
                spacing=6,
                uniform="panel",
                row_weight=1,
                min_from_children=False,
                balanced=True,
                bg=palette.bg,
            )
            self.panel_grids.append(panels)
            tab_panels = []
            for title, metrics in definitions:
                panel = panels.add(
                    DataPanel(
                        panels,
                        title,
                        metrics,
                        palette,
                        self._describe,
                        fonts=self.fonts,
                    )
                )
                tab_panels.append((panel, metrics))
                self.data_panels.append((panel, metrics))
            self.tab_panels.append(tuple(tab_panels))
        self.select_tab(self.active_tab)

        self.footnote = tk.Label(
            body,
            text=FOOTNOTE,
            bg=palette.bg,
            fg=palette.muted,
            font=ui_font(8),
            anchor="w",
            justify="left",
        )
        self.footnote.pack(fill="x", padx=13, pady=(0, 6))
        self.footnote.bind("<Configure>", self._wrap_footnote, add="+")

    def _build_hero_cards(self):
        """Fill the hero row with the configured cards, in their order."""
        for card in self.hero_cards.values():
            card.destroy()
        keys = self.settings.hero
        traces = self.palette.traces
        self.hero_cards = {
            key: HeroCard(
                self.hero_row,
                self.hero_catalog[key],
                traces[index % len(traces)],
                self.palette,
                deque(self.controller.hero_history.get(key, ()), maxlen=180),
                lambda key=key: self._describe(key),
                fonts=self.fonts,
            )
            for index, key in enumerate(keys)
        }
        self.hero_row.set_cards(tuple(self.hero_cards.values()))
        if not keys:
            self.hero_row.configure(height=1)

    def select_tab(self, index):
        """Show one tab of panels; only a shown panel follows live values."""
        self.active_tab = index
        for position, panels in enumerate(self.panel_grids):
            if position == index:
                panels.pack(fill="both", expand=True)
            else:
                panels.pack_forget()
        for position, button in enumerate(self.tab_buttons):
            button.configure(lit=position == index)
        if 0 <= index < len(self.panel_grids):
            host = getattr(self, "panel_host", None)
            if host is not None:
                width = host.winfo_width()
                if width > 1:
                    self.panel_grids[index].layout(width)
        if index < len(self.tab_panels):
            self._refresh_panels(index)

    @property
    def inbox(self):
        return self.controller.inbox

    @property
    def model(self):
        return self.controller.model

    @model.setter
    def model(self, value):
        self.controller.model = value

    @property
    def presentation(self):
        return self.controller.presentation

    @property
    def hero_catalog(self):
        return self.controller.hero_catalog

    @property
    def hero_choices(self):
        return self.controller.hero_choices

    @property
    def feed_channels(self):
        return self.controller.feed_channels

    @property
    def settings(self):
        return self.controller.settings

    @settings.setter
    def settings(self, value):
        self.controller.settings = value

    @property
    def settings_path(self):
        return self.controller.settings_path

    @property
    def source_state(self):
        return self.controller.source_state

    @source_state.setter
    def source_state(self, value):
        self.controller.source_state = value

    @property
    def source_detail(self):
        return self.controller.source_detail

    @source_detail.setter
    def source_detail(self, value):
        self.controller.source_detail = value

    @property
    def player(self):
        return self.controller.player

    @player.setter
    def player(self, value):
        self.controller.player = value

    @property
    def recorder(self):
        return self.controller.recorder

    @recorder.setter
    def recorder(self, value):
        self.controller.recorder = value

    @property
    def recording_clock(self):
        return self.controller.recording_clock

    @recording_clock.setter
    def recording_clock(self, value):
        self.controller.recording_clock = value

    @property
    def bus_recording(self):
        return self.controller.bus_recording

    @property
    def feed(self):
        return self.controller.feed

    @feed.setter
    def feed(self, value):
        self.controller.feed = value

    @property
    def feed_settings(self):
        return self.controller.feed_settings

    def _warn_settings_error(self, error):
        if error is not None:
            messagebox.showwarning(
                "Settings were not saved",
                f"{self.controller.settings_path}\n{error}",
            )

    def _on_settings_error(self, path, detail):
        messagebox.showwarning(
            "Settings were not saved",
            f"{path or self.controller.settings_path}\n{detail}",
        )

    def _on_source_status_changed(self, _state, detail):
        source_var = getattr(self, "source_var", None)
        if source_var is not None:
            source_var.set(f"Source: {detail}")

    def _on_control_status_changed(self, text):
        control_var = getattr(self, "control_var", None)
        if control_var is not None:
            control_var.set(text)

    def _on_stream_command_changed(self, command):
        button = getattr(self, "stream_button", None)
        if button is not None:
            button.configure(
                icon=STREAM_ICONS[command],
                lit=command == "stop",
            )

    def _on_autostart_reset(self):
        self._autostart_face = None
        self._sync_autostart_button()

    def _on_record_status_changed(self, text):
        record_var = getattr(self, "record_var", None)
        if record_var is not None:
            record_var.set(text)

    def _on_raw_record_status_changed(self, text):
        raw_var = getattr(self, "raw_record_var", None)
        if raw_var is not None:
            self._set_var(raw_var, text)

    def _on_record_state_changed(self, _active):
        if getattr(self, "record_button", None) is not None:
            self._sync_record_button()

    def _on_feed_status_changed(self, text):
        feed_var = getattr(self, "feed_var", None)
        if feed_var is not None:
            feed_var.set(text)

    def _on_replay_note_changed(self, text):
        note_var = getattr(self, "replay_note_var", None)
        if note_var is not None:
            note_var.set(text)
            self._sync_replay_note()

    def _store_settings(self, **changes):
        """Adopt changed settings and write them when a file is configured."""
        self._warn_settings_error(self.controller.store_settings(**changes))

    def toggle_record_trc(self):
        enabled, error = self.controller.toggle_record_trc()
        self._warn_settings_error(error)
        self.trc_button.configure(lit=enabled)

    def toggle_theme(self):
        name, error = self.controller.toggle_theme()
        self._warn_settings_error(error)
        self.palette = PALETTES[name]
        self._build_window()

    def toggle_active(self):
        self.active_var.set(not self.active_var.get())
        self.active_button.configure(lit=self.active_var.get())

    def toggle_timer(self):
        self._warn_settings_error(self.controller.toggle_timer())
        self._sync_timer_bar()
        self._sync_replay_bar()

    def open_hero_picker(self):
        if self.picker is not None and self.picker.winfo_exists():
            self.picker.lift()
            return
        palette = self.palette
        self.picker = HeroPicker(
            self.root,
            choices=self.hero_choices,
            selected=self.settings.hero,
            defaults=self.presentation.default_hero,
            limit=dashboard_settings.HERO_LIMIT,
            colors={
                "bg": palette.bg,
                "panel": palette.panel,
                "border": palette.border,
                "text": palette.text,
                "muted": palette.muted,
                "heading": palette.heading,
                "select": palette.blue,
                "select_text": palette.lit_text,
            },
            button_colors=palette.button_colors(),
            fonts={
                "label": ui_font(9),
                "heading": ui_font(9, bold=True),
                "list": ui_font(10),
                "button": ui_font(9, bold=True),
            },
            on_apply=self.apply_hero_keys,
            tooltip_options=palette.tooltip_options(),
        )

    def _restart_feed(self):
        self.controller.restart_feed()

    def open_feed_dialog(self):
        if self.feed_dialog is not None and self.feed_dialog.winfo_exists():
            self.feed_dialog.lift()
            return
        palette = self.palette
        self.feed_dialog = FeedDialog(
            self.root,
            feed=self.feed_settings,
            colors={
                "bg": palette.bg,
                "panel": palette.panel,
                "border": palette.border,
                "text": palette.text,
                "muted": palette.muted,
                "heading": palette.heading,
                "select": palette.blue,
                "ok": palette.green,
                "error": palette.red,
            },
            button_colors=palette.button_colors(),
            fonts={
                "label": ui_font(9),
                "heading": ui_font(9, bold=True),
                "entry": mono_font(10),
                "button": ui_font(9, bold=True),
            },
            on_apply=self.apply_feed,
            tooltip_options=palette.tooltip_options(),
            channels=self.feed_channels,
        )

    def apply_feed(self, feed):
        """Run the feed as the dialog set it and remember the choice."""
        self._warn_settings_error(self.controller.apply_feed(feed))
        self._build_window()

    def apply_hero_keys(self, keys):
        self._warn_settings_error(self.controller.apply_hero_keys(keys))
        self._build_hero_cards()

    def _layout_panel_grids(self, event):
        if 0 <= self.active_tab < len(self.panel_grids):
            self.panel_grids[self.active_tab].layout(event.width)

    def _wrap_footnote(self, event):
        wrap = max(240, event.width - 4)
        if wrap != self.footnote.cget("wraplength"):
            self.footnote.configure(wraplength=wrap)

    def _status_field(self, master, variable, title, color, sample, anchor="w"):
        return StatusField(
            master,
            variable,
            title=title,
            background=self.palette.panel_alt,
            foreground=color,
            font=mono_font(9),
            copy_feedback=self.palette.green,
            anchor=anchor,
            sample=sample,
            tooltip_options=self.palette.tooltip_options(),
        )

    def _control_entry(self, parent, label, variable, width):
        palette = self.palette
        group = tk.Frame(parent, bg=palette.bg)
        tk.Label(
            group,
            text=label,
            bg=palette.bg,
            fg=palette.muted,
            font=ui_font(8, bold=True),
        ).pack(side="left", padx=(0, 4))
        tk.Entry(
            group,
            textvariable=variable,
            width=width,
            bg=palette.panel_alt,
            fg=palette.text,
            insertbackground=palette.text,
            relief="flat",
            highlightthickness=1,
            highlightbackground=palette.border,
            highlightcolor=palette.blue,
            font=mono_font(9),
        ).pack(side="left", ipady=2)
        return group

    def _source_capture(self):
        return self.controller.source_capture()

    def _new_model(self, can_id):
        self.controller.new_model(can_id)

    def toggle_source(self):
        if self.source_is_active():
            self.stop_source()
        else:
            self.start_pcan()

    def source_is_active(self):
        return self.controller.source_is_active()

    def _sync_source_button(self):
        active = self.source_is_active()
        if active == self.source_button_active:
            return
        self.source_button_active = active
        self.source_button.configure(
            text="DISCONNECT" if active else "CONNECT",
            lit=active,
        )

    def _sync_record_button(self):
        recording = self.recorder is not None
        self.record_button.configure(
            icon=RECORD_ICONS[recording],
            lit=recording,
        )

    def start_pcan(self):
        self.controller.start_pcan(
            self.channel_var.get(),
            self.can_id_var.get(),
            listen_only=not self.active_var.get(),
        )

    def toggle_stream(self):
        self.controller.toggle_stream()

    def toggle_autostart(self):
        self.controller.toggle_autostart()

    def _sync_autostart_button(self, face=None):
        button = getattr(self, "autostart_button", None)
        if button is None:
            return
        resolved = self.controller.autostart_face() if face is None else face
        if resolved != getattr(self, "_autostart_face", None):
            self._autostart_face = resolved
            text, lit = resolved
            button.configure(text=text, lit=lit)

    def open_page_menu(self):
        menu = tk.Menu(self.root, tearoff=False)
        frames = self.controller.matching_page_frames()
        if not self.controller.demo_source:
            label = "Verify ECU ROM"
            if frames is not None:
                label += f" ({frames['rom']})"
            menu.add_command(
                label=label,
                command=self.verify_page_identity,
            )
        for configuration_id, label in sorted(
            offered_configurations(
                self.controller.model.configuration_labels, frames
            ).items()
        ):
            menu.add_command(
                label=f"{configuration_id}: {label}",
                command=lambda value=configuration_id: (
                    self.send_page_configuration(value)
                ),
            )
        menu.add_separator()
        self.page_resend_var = tk.BooleanVar(
            master=self.root, value=self.controller.settings.page_resend
        )
        menu.add_checkbutton(
            label="Resend after ECU restart",
            variable=self.page_resend_var,
            command=lambda: self.set_page_resend(self.page_resend_var.get()),
        )
        button = self.page_button
        try:
            menu.tk_popup(
                button.winfo_rootx(),
                button.winfo_rooty() + button.winfo_height(),
            )
        finally:
            menu.grab_release()

    def set_page_resend(self, enabled):
        """Store whether an ECU restart sends the remembered configuration
        again."""
        self._warn_settings_error(self.controller.set_page_resend(enabled))

    def verify_page_identity(self):
        return self.controller.verify_page_identity()

    def send_page_configuration(self, configuration_id, *, resent=False):
        return self.controller.send_page_configuration(
            configuration_id,
            resent=resent,
        )

    def page_echo(self, now):
        return self.controller.page_echo(now)

    def send_stream_command(self, command):
        return self.controller.send_stream_command(command)

    def start_demo(self):
        self.controller.start_demo(self.can_id_var.get())

    def select_replay(self):
        path = filedialog.askopenfilename(
            title="Select a TRC, MLG, or candump replay",
            filetypes=REPLAY_FILETYPES,
        )
        if path:
            self.start_replay(Path(path))

    def start_replay(self, path):
        """Load a replay file in the background, then play it."""
        self.controller.start_replay(Path(path), self.can_id_var.get())

    def _open_replay(self, timeline):
        self.controller.open_replay(timeline)

    def _replay_seek(self, target, keep_recording=False):
        self.controller.replay_seek(target, keep_recording=keep_recording)

    def _advance_replay(self, now):
        return self.controller.advance_replay(now)

    def toggle_play(self):
        self.controller.toggle_play()

    def toggle_loop(self):
        self.controller.toggle_loop()

    def toggle_loop_in(self):
        self.controller.toggle_loop_in()

    def toggle_loop_out(self):
        self.controller.toggle_loop_out()

    def save_loop(self, path=None):
        """Write the loop region of the replay to a file in its format."""
        player = self.player
        if player is None:
            return
        timeline = player.timeline
        start, stop = player.region()
        interactive = path is None
        if interactive:
            # No filetypes and no defaultextension: either one gives the
            # macOS save panel of Tk 9 an allowed content type, and the panel
            # then shows the offered name with its suffix twice.
            path = filedialog.asksaveasfilename(
                title="Save the loop region",
                initialdir=str(timeline.path.parent),
                initialfile=replay_excerpt.default_name(
                    timeline.path, start, stop
                ),
            )
            if not path:
                return
            path = replay_excerpt.with_source_suffix(path, timeline.path)
        output = Path(path)
        force = False
        if output.exists() and interactive:
            force = messagebox.askyesno(
                "Replace file",
                f"Replace existing file?\n{output}",
            )
            if not force:
                return
        self.controller.save_loop(output, force=force)

    def cycle_speed(self):
        self.controller.cycle_speed()

    def replay_step(self, seconds):
        self.controller.replay_step(seconds)

    def reset_acceleration(self):
        self.controller.reset_acceleration()

    @staticmethod
    def _typing(event):
        return isinstance(event.widget, (tk.Entry, tk.Text, ttk.Entry))

    def _on_replay_key_play(self, event):
        if self.player is None or self._typing(event):
            return None
        self.toggle_play()
        return "break"

    def _on_replay_key_step(self, event, direction):
        if self.player is None or self._typing(event):
            return None
        self.replay_step(direction * REPLAY_STEP_SECONDS)
        return "break"

    def _on_replay_key_home(self, event):
        if self.player is None or self._typing(event):
            return None
        self._replay_seek(self.player.region()[0])
        return "break"

    @staticmethod
    def _default_recording_name():
        return default_recording_name()

    def toggle_recording(self):
        if self.recorder is None:
            self.start_recording()
        else:
            self.stop_recording()

    def start_recording(self, path=None):
        if self.recorder is not None:
            return
        interactive = path is None
        if interactive:
            path = filedialog.asksaveasfilename(
                title="Save MLVLG recording",
                defaultextension=".mlg",
                initialfile=self._default_recording_name(),
                filetypes=(("MegaLogViewer log", "*.mlg"), ("All files", "*.*")),
            )
            if not path:
                return
        output = Path(path)
        preflight = self.controller.preflight_recording(
            output,
            interactive=interactive,
        )
        if preflight == "error":
            return
        force = False
        if preflight == "confirm_overwrite":
            force = messagebox.askyesno(
                "Replace MLVLG recording",
                f"Replace existing file?\n{output}",
            )
            if not force:
                return
        self.controller.start_recording(output, force=force)

    def stop_recording(self):
        self.controller.stop_recording()

    def stop_source(self):
        self.controller.stop_source()

    def _set_source_status(self, state, detail):
        self.controller.set_source_status(state, detail)

    def _poll(self):
        if getattr(self, "closed", False):
            return
        more_work = False
        try:
            more_work = bool(self._poll_events())
        except Exception as error:
            self._report_callback_error("event processing", error)
        finally:
            if not getattr(self, "closed", False):
                delay = 1 if more_work else POLL_INTERVAL_MS
                self.root.after(delay, self._poll)

    def _report_callback_error(self, context, error):
        try:
            self.error_var.set(f"Application error ({context}): {error}")
        finally:
            self.root.report_callback_exception(type(error), error, error.__traceback__)

    def _poll_events(self):
        return self.controller.pump_step(consume_notices=False).more_work

    def _record_snapshot(self, item, now):
        self.controller.record_snapshot(item, now)

    def _refresh_tick(self):
        """Paint the window on a timer of its own.

        The drain of the source queue and the painting of the window keep
        separate timers, because a painting driven from the drain can only
        land on a drain tick: a platform that rounds a timer up to its own
        step then carries the painting to the next tick after the one it
        was asked for, and the window is painted at half the rate the
        interval names.
        """
        if getattr(self, "closed", False):
            return
        try:
            self._refresh(time.monotonic())
        except Exception as error:
            self._report_callback_error("rendering", error)
        finally:
            if not getattr(self, "closed", False):
                self.root.after(REFRESH_INTERVAL_MS, self._refresh_tick)

    def _metric_value(self, key):
        return self.controller.metric_value(key)

    def _page_metric(self, key):
        return self.controller.page_metric(key)

    @staticmethod
    def _format(metric, value):
        return format_metric(metric, value)

    def _refresh_panels(self, index):
        """Write the current values into the panels of one tab."""
        for panel, metrics in self.tab_panels[index]:
            for metric in metrics:
                value = self._metric_value(metric.key)
                text = self._format(metric, value)
                if text != "--" and metric.unit:
                    text = f"{text} {metric.unit}"
                panel.set_value(metric.key, text)

    def _set_var(self, variable, value):
        cache = getattr(self, "_var_cache", None)
        if cache is None:
            variable.set(value)
            return
        key = id(variable)
        if cache.get(key) != value:
            cache[key] = value
            variable.set(value)

    def _refresh(self, now):
        view = self.controller.snapshot(now)
        palette = self.palette
        if view.raw_record_text is not None:
            self._set_var(self.raw_record_var, view.raw_record_text)
        color = getattr(palette, view.status.role)
        self._set_var(self.status_var, view.status.label)
        if color != self.status_dot_color:
            self.status_dot_color = color
            self.status_dot.configure(fg=color)
        self.status_field.set_foreground(color)
        self._sync_source_button()
        self._sync_autostart_button(view.autostart_face)
        self._set_var(self.schema_var, view.schema_text)
        self._set_var(self.rate_var, view.rate_text)
        self._set_var(self.loss_var, view.loss_text)

        for key, card in self.hero_cards.items():
            metric = card.metric
            value = self._metric_value(key)
            card.update_value(
                self._format(metric, value),
                now=now,
                series=view.series_for(key),
            )
        self._refresh_panels(self.active_tab)
        self._refresh_timers(view.runs)
        self._refresh_replay()

        for key, value in view.health.items():
            self._set_var(self.health_vars[key], f"{key}={value}")

    def completed_groups(self):
        return self.controller.completed_groups()

    def close(self):
        """Save the recording, release the source and the feed, end the window.

        Every way out of the window leads here: the close button, the quit
        command of the platform, and the return of the main loop. The first
        one to arrive does the work, because a recording is saved once and a
        destroyed window cannot be destroyed again.
        """
        if self.closed:
            return
        self.closed = True
        LOG.info("window closed")
        self.stop_source()
        self.controller.request_close()
        self.controller.drain_until_idle(timeout=2.0)
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# Tk on macOS ends the process from its own handler of these signals and then
# runs the Python <Destroy> bindings of the windows without a thread state,
# which aborts the interpreter. The Python handlers take the signals instead
# and close the window from the main loop, which saves an open recording as
# the close button does.
CLOSE_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def install_close_signals(root, dashboard):
    """Close the dashboard from the main loop on SIGINT and SIGTERM."""

    def handler(_number, _frame):
        root.after_idle(dashboard.close)

    for number in CLOSE_SIGNALS:
        signal.signal(number, handler)


def build_parser():
    return dashboard_cli.build_parser(
        platform=sys.platform,
        description=__doc__,
    )


def _launch_tk(plan: dashboard_cli.LaunchDashboard) -> int:
    args = plan.to_namespace()
    root = tk.Tk()
    unhandled_errors = dashboard_log.install_hooks(LOG, root)
    LOG.info(
        "start %s %s, python %s on %s, profile %s, CAN ID 0x%03X",
        PRODUCT_NAME,
        __version__,
        sys.version.split()[0],
        sys.platform,
        args.profile,
        args.can_id,
    )
    dashboard = DashboardApp(root, args)
    install_close_signals(root, dashboard)
    if args.smoke_test:
        root.withdraw()
        root.after(1500, root.quit)
        root.mainloop()
        completed_groups = dashboard.completed_groups()
        dashboard.close()
        return dashboard_cli.evaluate_smoke_result(
            unhandled_failed=unhandled_errors.failed,
            completed_groups=completed_groups,
        )
    root.mainloop()
    dashboard.close()
    return 0


def main(argv=None):
    return dashboard_cli.main(
        argv,
        launch=_launch_tk,
        platform=sys.platform,
        description=__doc__,
        log=LOG,
    )
