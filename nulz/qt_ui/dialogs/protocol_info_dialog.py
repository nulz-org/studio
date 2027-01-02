"""Protocol & Schema diagnostics dialog."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.model import format_bitrate_label
from nulz.qt_ui.ui_ids import set_ui_id, set_ui_ids

if TYPE_CHECKING:
    from nulz.controller import DashboardController

logger = logging.getLogger(__name__)

ProtocolInfoContributor = Callable[[], tuple[Sequence[tuple[str, str]], str]]


class ProtocolInfoDialog(QDialog):
    """Display generic transport/link diagnostics plus plugin-contributed protocol fields."""

    def __init__(  # noqa: PLR0913
        self,
        controller: DashboardController,
        *,
        channel: str,
        ack: bool,
        hardware_listen_only: bool = True,
        bitrate: int | None = None,
        on_open_settings: Callable[[], object] | None = None,
        plugin_contributors: Sequence[ProtocolInfoContributor] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._channel = channel
        self._ack = ack
        self._hardware_listen_only = bool(hardware_listen_only)
        self._bitrate = int(bitrate) if bitrate is not None and int(bitrate) > 0 else None
        self._on_open_settings = on_open_settings
        self._plugin_contributors = tuple(plugin_contributors)
        self.setWindowTitle("Protocol & Schema Info")
        self.setMinimumSize(620, 460)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        self.table = QTableWidget(0, 2, self)
        self.table.setHorizontalHeaderLabels(["Field", "Value"])
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        root.addWidget(self.table, 1)

        self.note_label = QLabel("")
        self.note_label.setWordWrap(True)
        self.note_label.setProperty("role", "muted")
        root.addWidget(self.note_label)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        if on_open_settings is not None:
            settings_btn = box.addButton(
                "Connection Settings...", QDialogButtonBox.ButtonRole.ActionRole
            )
            set_ui_id(settings_btn, "dialog.protocol_info.settings_btn")
            settings_btn.clicked.connect(self._open_settings)
        box.rejected.connect(self.accept)
        root.addWidget(box)

        set_ui_ids(
            [
                (self, "dialog.protocol_info"),
                (self.table, "dialog.protocol_info.table"),
            ]
        )
        self.refresh()

    def _open_settings(self) -> None:
        self.accept()
        if self._on_open_settings is not None:
            self._on_open_settings()

    def _format_transport_mode(self, conn_mode: str) -> str:
        ctrl = self.controller
        if conn_mode == "replay":
            return "Replay file"
        if conn_mode == "demo":
            return f"Demo ({ctrl.active_demo_source_name or 'Universal Semantic Demo'})"
        if conn_mode == "protocol":
            return "Protocol Polling (Active TX)"
        if self._ack:
            return "Active ACK"
        return "Listen-only" if self._hardware_listen_only else "TX disabled (adapter ACKs)"

    def _format_adapter_summary(self, *, eff_bitrate: int, is_kline: bool) -> str:
        ch_clean = self._channel.strip()
        prov_clean = str(getattr(self.controller, "transport_provider", "") or "").strip()
        if not ch_clean:
            return f"{prov_clean} (not configured)" if prov_clean else "Not configured"
        if is_kline:
            return ch_clean
        return f"{ch_clean} \u00b7 {format_bitrate_label(eff_bitrate, can_unit='kbit/s')}"

    def refresh(self) -> None:
        ctrl = self.controller
        model = ctrl.model
        stats = model.stats(ctrl.clock.monotonic())
        conn_mode = ctrl.connection_mode() if hasattr(ctrl, "connection_mode") else "live"
        proto_meta = (
            ctrl.primary_protocol_meta() if hasattr(ctrl, "primary_protocol_meta") else None
        )
        mode = self._format_transport_mode(conn_mode)
        plugin_rows: list[tuple[str, str]] = []
        notes: list[str] = []
        for contributor in self._plugin_contributors:
            try:
                extra_rows, extra_note = contributor()
            except Exception:
                logger.debug("Protocol info contributor failed", exc_info=True)
                continue
            plugin_rows.extend((str(k), str(v)) for k, v in extra_rows)
            if extra_note:
                notes.append(str(extra_note))

        rows: list[tuple[str, str]] = []
        if plugin_rows:
            rows.extend(plugin_rows)
        elif conn_mode == "protocol" and proto_meta is not None:
            rows.append(("Protocol", f"{proto_meta.display_name} ({proto_meta.protocol_id})"))
        else:
            rows.append(("Protocol", "Neutral (no active protocol plugin)"))

        eff_bitrate = self._bitrate if self._bitrate is not None else ctrl.bitrate
        proto_hint = str(getattr(proto_meta, "transport_hint", "") or "").strip().lower()
        is_kline = getattr(ctrl, "transport_provider", "") == "serial-kline" or (
            conn_mode == "protocol" and proto_hint == "kline"
        )
        adapter_txt = self._format_adapter_summary(eff_bitrate=eff_bitrate, is_kline=is_kline)
        if ctrl.demo_source:
            rows.append(
                (
                    "Demo source",
                    (
                        f"{ctrl.active_demo_source_name or 'Universal Semantic Demo'} "
                        f"[{ctrl.demo_source_selection}]"
                    ),
                )
            )
        rate_label = "Sample rate" if conn_mode == "protocol" else "Live frame rate"
        rate_val = (
            f"{stats.snapshot_hz:.1f} Hz"
            if conn_mode == "protocol"
            else f"{stats.telemetry_frame_hz:.1f} Hz"
        )
        rows.extend(
            [
                ("Transport adapter", adapter_txt),
                ("Transport mode", f"{mode} ({ctrl.source_state}: {ctrl.source_detail})"),
                (rate_label, rate_val),
                (
                    "Link diagnostics",
                    (
                        f"errors {stats.error_frames} \u00b7 "
                        f"malformed {stats.malformed_frames} \u00b7 "
                        f"drops {ctrl.source_drops}"
                    ),
                ),
                ("Last control status", ctrl.control_status),
            ]
        )
        wm = getattr(ctrl, "watch_manager", None)
        if wm is not None:
            wsnap = wm.snapshot()
            if wsnap.active:
                wst = wsnap.status
                hz_part = f" · {wst.effective_hz:.1f} Hz" if wst.effective_hz is not None else ""
                conf = "confirmed" if wsnap.confirmed else "pending"
                rows.append(
                    (
                        "Dynamic Watch",
                        (
                            f"{wsnap.provider_name} · {wsnap.signal_count} ch · "
                            f"{wst.group_count} grp{hz_part} ({conf})"
                        ),
                    )
                )
        self.table.setRowCount(len(rows))
        for idx, (label, value) in enumerate(rows):
            self.table.setItem(idx, 0, QTableWidgetItem(label))
            self.table.setItem(idx, 1, QTableWidgetItem(value))
        self.note_label.setText(
            " ".join(notes)
            if notes
            else (
                "Transport and link diagnostics from the active adapter. "
                "Protocol plugins contribute additional protocol-specific fields when enabled."
            )
        )
