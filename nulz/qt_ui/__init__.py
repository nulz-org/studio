"""PySide6 (Qt 6 Widgets) workbench presentation layer for the VQ CAN dashboard.

All telemetry decoding, recording, replay, event detection, virtual parameter
evaluation, workspace layout math, and settings persistence live in the
toolkit-free modules of ``tools.can_dashboard``. This subpackage renders that
state using pure CPU-raster Qt Widgets and ``QPainter``.
"""

from __future__ import annotations
