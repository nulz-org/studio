"""UI builders, parameter editors, and signal bridge for ``ServiceFunctionsDialog``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz_studio_sdk.service_actions import (
        ServiceActionEvent,
        ServiceActionParamSpec,
        ServiceActionPreconditionResult,
        ServiceActionResult,
        ServiceActionSpec,
    )

    from nulz.qt_ui.dialogs.service_functions_dialog import ServiceFunctionsDialog


@dataclass(frozen=True)
class AdapterSettings:
    """Immutable snapshot of transport adapter settings passed to worker threads."""

    provider_id: str
    interface: str
    channel: str
    bitrate: int
    reset_channel: bool
    transport_options: Mapping[str, Any]


def populate_target_combo(
    combo: QComboBox,
    specs: Sequence[ServiceActionSpec],
    known_targets: Mapping[str, Any],
) -> None:
    """Populate the target filter dropdown from registered action specs."""
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("All Targets", None)
        seen: set[str] = set()
        for spec in specs:
            tid = spec.target_id.strip().lower()
            if tid in seen:
                continue
            seen.add(tid)
            tgt = known_targets.get(tid)
            combo.addItem(tgt.name if tgt is not None else spec.target_id, spec.target_id)


def format_adapter_label(
    *,
    has_custom_factory: bool,
    provider_id: str,
    interface: str,
    channel: str,
    channel_label: str,
) -> str:
    """Format the top-bar adapter status string for ``ServiceFunctionsDialog``."""
    if has_custom_factory:
        return "Adapter: custom transport session"
    if not provider_id:
        return "Adapter: none configured"
    chan = channel_label or channel or "no channel"
    return f"Adapter: {provider_id}/{interface or 'can'} · {chan}"


def build_start_confirmation_text(spec: ServiceActionSpec) -> str:
    """Build operator confirmation prompt for a confirmed or NVM-writing service action."""
    warn_lines = [f"Run '{spec.name}' on {spec.target_id}?"]
    if spec.commits_nvm:
        warn_lines.append("This procedure commits persistent ECU NVM/EEPROM data.")
    if spec.safety_warning:
        warn_lines.append(spec.safety_warning)
    return "\n\n".join(warn_lines)


def build_update_confirmation_text(spec: ServiceActionSpec) -> str:
    """Build operator confirmation prompt before updating an NVM-writing service action."""
    warn_lines = [
        f"Update '{spec.name}' on {spec.target_id}?",
        "This update may commit persistent ECU NVM/EEPROM data.",
    ]
    if spec.safety_warning:
        warn_lines.append(spec.safety_warning)
    return "\n\n".join(warn_lines)


def find_active_controller_session(controller: object, tid_key: str) -> object | None:
    """Find an open, active-TX protocol session matching ``tid_key`` on ``controller``."""
    from nulz_studio_sdk.service_action_runner import (  # noqa: PLC0415
        _session_is_listen_only,
        _session_is_open,
    )

    from nulz.protocols.base import ProtocolSession  # noqa: PLC0415

    raw_sessions = getattr(controller, "_protocol_sessions", None)
    if not isinstance(raw_sessions, dict):
        return None
    for sid, entry in raw_sessions.items():
        sess = entry[0] if isinstance(entry, tuple) and entry else entry
        if not isinstance(sess, ProtocolSession):
            continue
        if not _session_is_open(sess) or _session_is_listen_only(sess):
            continue
        if str(sid).strip().lower() == tid_key or sess.protocol_id.strip().lower() == tid_key:
            return sess
    return None


def wire_service_functions_signals(dlg: ServiceFunctionsDialog) -> None:
    """Connect Qt widget signals to ``ServiceFunctionsDialog`` handlers."""
    dlg.connection_btn.clicked.connect(dlg._on_open_connection)  # noqa: SLF001
    dlg.target_combo.currentIndexChanged.connect(
        lambda _i: dlg._populate_action_list()  # noqa: SLF001
    )
    dlg.category_combo.currentIndexChanged.connect(
        lambda _i: dlg._populate_action_list()  # noqa: SLF001
    )
    dlg.search_edit.textChanged.connect(lambda _t: dlg._populate_action_list())  # noqa: SLF001
    dlg.action_list.currentRowChanged.connect(dlg._on_action_selected)  # noqa: SLF001
    dlg.check_btn.clicked.connect(dlg.on_check_preconditions)
    dlg.start_btn.clicked.connect(dlg.on_start_action)
    dlg.update_btn.clicked.connect(dlg.on_update_action)
    dlg.poll_btn.clicked.connect(dlg.on_poll_action)
    dlg.stop_btn.clicked.connect(dlg.on_stop_action)
    dlg.stop_all_btn.clicked.connect(dlg.on_stop_all)
    dlg.close_btn.clicked.connect(dlg.close)


def format_action_list_label(spec: ServiceActionSpec, active_ids: set[str]) -> str:
    """Format one action list label with [ACTIVE / NVM / EXCL] badges."""
    tags: list[str] = []
    if spec.action_id in active_ids:
        tags.append("ACTIVE")
    if spec.commits_nvm:
        tags.append("NVM")
    if spec.exclusive_target:
        tags.append("EXCL")
    suffix = f" [{' · '.join(tags)}]" if tags else ""
    return f"{spec.name}{suffix}"


def refresh_action_list_badges(
    action_list: QListWidget,
    visible_specs: Sequence[ServiceActionSpec],
    active_ids: set[str],
) -> None:
    """Update [ACTIVE] badges in-place without rebuilding the selected right pane."""
    with QSignalBlocker(action_list):
        count = action_list.count()
        for idx, spec in enumerate(visible_specs):
            if idx < count:
                lbl = format_action_list_label(spec, active_ids)
                action_list.item(idx).setText(lbl)
                action_list.item(idx).setToolTip(lbl)


def populate_action_list_widget(
    action_list: QListWidget,
    specs: Sequence[ServiceActionSpec],
    active_ids: set[str],
    query: str,
) -> list[ServiceActionSpec]:
    """Filter ``specs`` by ``query``, populate ``action_list``, and return visible specs."""
    from PySide6.QtWidgets import QListWidgetItem  # noqa: PLC0415

    visible: list[ServiceActionSpec] = []
    with QSignalBlocker(action_list):
        action_list.clear()
        for spec in specs:
            hay = f"{spec.name} {spec.action_id} {spec.group} {spec.description}".lower()
            if query and query not in hay:
                continue
            visible.append(spec)
            lbl = format_action_list_label(spec, active_ids)
            item = QListWidgetItem(lbl)
            item.setToolTip(lbl)
            item.setData(Qt.ItemDataRole.UserRole, spec.action_id)
            action_list.addItem(item)
    return visible


class _ServiceActionSignals(QObject):
    """Unparented signal bridge for safe cross-thread delivery from runner workers."""

    op_finished = Signal(str, object)
    op_failed = Signal(str, str, str)
    preconditions_ready = Signal(str, object)
    runner_event = Signal(object)


def _clear_form_layout(layout: QFormLayout) -> None:
    while layout.rowCount() > 0:
        layout.removeRow(0)


def _build_int_editor(
    param: ServiceActionParamSpec, parent: QWidget
) -> tuple[QWidget, Callable[[], Any]]:
    spin = QSpinBox(parent)
    spin.setRange(
        int(param.min_value) if param.min_value is not None else -1_000_000,
        int(param.max_value) if param.max_value is not None else 1_000_000,
    )
    if param.step is not None and param.step >= 1:
        spin.setSingleStep(int(param.step))
    if param.unit:
        spin.setSuffix(f" {param.unit}")
    if isinstance(param.default, int) and not isinstance(param.default, bool):
        spin.setValue(param.default)
    return spin, spin.value


def _build_float_editor(
    param: ServiceActionParamSpec, parent: QWidget
) -> tuple[QWidget, Callable[[], Any]]:
    dspin = QDoubleSpinBox(parent)
    dspin.setDecimals(3)
    dspin.setRange(
        float(param.min_value) if param.min_value is not None else -1e6,
        float(param.max_value) if param.max_value is not None else 1e6,
    )
    if param.step is not None and param.step > 0:
        dspin.setSingleStep(float(param.step))
    if param.unit:
        dspin.setSuffix(f" {param.unit}")
    if isinstance(param.default, (int, float)) and not isinstance(param.default, bool):
        dspin.setValue(float(param.default))
    return dspin, dspin.value


def _build_enum_editor(
    param: ServiceActionParamSpec, parent: QWidget
) -> tuple[QWidget, Callable[[], Any]]:
    combo = QComboBox(parent)
    for choice in param.choices:
        combo.addItem(choice.label, choice.value)
    if param.default is not None:
        for idx in range(combo.count()):
            val = combo.itemData(idx)
            if type(val) is type(param.default) and val == param.default:
                combo.setCurrentIndex(idx)
                break
    return combo, combo.currentData


def _build_text_or_bytes_editor(
    param: ServiceActionParamSpec, parent: QWidget
) -> tuple[QWidget, Callable[[], Any]]:
    edit = QLineEdit(parent)
    if param.kind == "bytes":
        edit.setPlaceholderText("Hex bytes (e.g. 01 A2 FF)")
        if isinstance(param.default, bytes):
            edit.setText(param.default.hex(" ").upper())

        def _parse_hex(le: QLineEdit = edit) -> bytes:
            cleaned = le.text().replace(" ", "").replace(":", "").strip()
            return bytes.fromhex(cleaned) if cleaned else b""

        return edit, _parse_hex
    if isinstance(param.default, str):
        edit.setText(param.default)
    if param.description:
        edit.setPlaceholderText(param.description)
    return edit, edit.text


def _build_param_editor(
    param: ServiceActionParamSpec,
    parent: QWidget,
) -> tuple[QWidget, Callable[[], Any]]:
    """Build a Qt input widget and value getter for one ``ServiceActionParamSpec``."""
    if param.kind == "int":
        return _build_int_editor(param, parent)
    if param.kind == "float":
        return _build_float_editor(param, parent)
    if param.kind == "bool":
        chk = QCheckBox(param.description or param.label, parent)
        chk.setChecked(bool(param.default) if isinstance(param.default, bool) else False)
        return chk, chk.isChecked
    if param.kind == "enum":
        return _build_enum_editor(param, parent)
    return _build_text_or_bytes_editor(param, parent)


def populate_preconditions_table(
    table: QTableWidget,
    results: Sequence[ServiceActionPreconditionResult],
    *,
    label: QLabel | None = None,
) -> None:
    """Populate the preconditions table with PASS/BLOCKED/WARN badges and toggle visibility."""
    has_rows = bool(results)
    table.setRowCount(len(results))
    for row, res in enumerate(results):
        status = "PASS" if res.passed else ("BLOCKED" if res.blocking else "WARN")
        table.setItem(row, 0, QTableWidgetItem(status))
        table.setItem(row, 1, QTableWidgetItem(res.label))
        table.setItem(row, 2, QTableWidgetItem(res.detail))
    if has_rows:
        table.resizeColumnToContents(0)
        table.resizeColumnToContents(1)
        table.resizeRowsToContents()
    table.setVisible(has_rows)
    if label is not None:
        label.setVisible(has_rows)


def populate_values_table(table: QTableWidget, result: ServiceActionResult | None) -> None:
    """Populate key-value output table from the latest ``ServiceActionResult``."""
    if result is None:
        table.setRowCount(0)
        return
    rows: list[tuple[str, str]] = [(str(k), str(v)) for k, v in result.values.items()]
    if result.raw_hex:
        rows.append(("Raw payload", result.raw_hex))
    for idx, warn in enumerate(result.warnings, start=1):
        rows.append((f"Warning {idx}", warn))
    table.setRowCount(len(rows))
    for row, (key, val) in enumerate(rows):
        table.setItem(row, 0, QTableWidgetItem(key))
        table.setItem(row, 1, QTableWidgetItem(val))


def _build_header_bars(dlg: ServiceFunctionsDialog, root: QVBoxLayout) -> None:
    top_bar = QHBoxLayout()
    top_bar.setSpacing(8)
    dlg.adapter_label = QLabel("Adapter: -", dlg)
    dlg.connection_btn = QPushButton("Connection...", dlg)
    dlg.connection_btn.setToolTip("Configure transport adapter and channel")
    top_bar.addWidget(dlg.adapter_label, 1)
    top_bar.addWidget(dlg.connection_btn)
    root.addLayout(top_bar)

    filter_bar = QHBoxLayout()
    filter_bar.setSpacing(8)
    filter_bar.addWidget(QLabel("Target:", dlg))
    dlg.target_combo = QComboBox(dlg)
    dlg.target_combo.setMinimumWidth(210)
    filter_bar.addWidget(dlg.target_combo, 1)
    filter_bar.addWidget(QLabel("Category:", dlg))
    dlg.category_combo = QComboBox(dlg)
    dlg.category_combo.addItem("All", None)
    dlg.category_combo.addItem("Active Tests", "active_test")
    dlg.category_combo.addItem("Work Support", "work_support")
    dlg.category_combo.addItem("Routines", "routine")
    filter_bar.addWidget(dlg.category_combo)
    dlg.search_edit = QLineEdit(dlg)
    dlg.search_edit.setPlaceholderText("Filter procedures...")
    dlg.search_edit.setClearButtonEnabled(True)
    filter_bar.addWidget(dlg.search_edit, 1)
    root.addLayout(filter_bar)


def _build_detail_tables(
    dlg: ServiceFunctionsDialog, detail_wrap: QWidget, detail_col: QVBoxLayout
) -> None:
    dlg.preconditions_label = QLabel("Preconditions:", detail_wrap)
    detail_col.addWidget(dlg.preconditions_label)
    dlg.preconditions_table = QTableWidget(0, 3, detail_wrap)
    dlg.preconditions_table.setHorizontalHeaderLabels(["State", "Condition", "Detail"])
    dlg.preconditions_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    dlg.preconditions_table.verticalHeader().setVisible(False)
    dlg.preconditions_table.horizontalHeader().setSectionResizeMode(
        0, QHeaderView.ResizeMode.ResizeToContents
    )
    dlg.preconditions_table.horizontalHeader().setSectionResizeMode(
        1, QHeaderView.ResizeMode.ResizeToContents
    )
    dlg.preconditions_table.horizontalHeader().setSectionResizeMode(
        2, QHeaderView.ResizeMode.Stretch
    )
    dlg.preconditions_table.setMaximumHeight(140)
    detail_col.addWidget(dlg.preconditions_table)

    params_scroll = QScrollArea(detail_wrap)
    params_scroll.setWidgetResizable(True)
    params_scroll.setFrameShape(QFrame.Shape.NoFrame)
    params_holder = QWidget(params_scroll)
    dlg.params_layout = QFormLayout(params_holder)
    dlg.params_layout.setContentsMargins(0, 0, 0, 0)
    dlg.params_layout.setSpacing(6)
    params_scroll.setWidget(params_holder)
    params_scroll.setMaximumHeight(160)
    dlg.params_scroll = params_scroll
    detail_col.addWidget(params_scroll)

    btn_row = QHBoxLayout()
    btn_row.setSpacing(6)
    dlg.check_btn = QPushButton("Check Preconditions", detail_wrap)
    dlg.start_btn = QPushButton("Start / Run...", detail_wrap)
    dlg.update_btn = QPushButton("Update", detail_wrap)
    dlg.poll_btn = QPushButton("Poll Status", detail_wrap)
    dlg.stop_btn = QPushButton("Stop / Return Control", detail_wrap)
    dlg.stop_all_btn = QPushButton("Stop All", detail_wrap)
    for btn in (
        dlg.check_btn,
        dlg.start_btn,
        dlg.update_btn,
        dlg.poll_btn,
        dlg.stop_btn,
        dlg.stop_all_btn,
    ):
        btn_row.addWidget(btn)
    btn_row.addStretch(1)
    detail_col.addLayout(btn_row)

    detail_col.addWidget(QLabel("Output / Live Values:", detail_wrap))
    dlg.values_table = QTableWidget(0, 2, detail_wrap)
    dlg.values_table.setHorizontalHeaderLabels(["Field", "Value"])
    dlg.values_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    dlg.values_table.verticalHeader().setVisible(False)
    dlg.values_table.horizontalHeader().setSectionResizeMode(
        0, QHeaderView.ResizeMode.ResizeToContents
    )
    dlg.values_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    detail_col.addWidget(dlg.values_table, 1)


def build_service_functions_ui(dlg: ServiceFunctionsDialog) -> None:
    """Construct the split-pane Service Functions dialog layout on ``dlg``."""
    root = QVBoxLayout(dlg)
    root.setContentsMargins(12, 10, 12, 10)
    root.setSpacing(8)
    _build_header_bars(dlg, root)

    splitter = QSplitter(Qt.Orientation.Horizontal, dlg)
    dlg.action_list = QListWidget(dlg)
    dlg.action_list.setMinimumWidth(340)
    dlg.action_list.setTextElideMode(Qt.TextElideMode.ElideRight)
    dlg.action_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    splitter.addWidget(dlg.action_list)

    detail_wrap = QWidget(dlg)
    detail_col = QVBoxLayout(detail_wrap)
    detail_col.setContentsMargins(6, 0, 0, 0)
    detail_col.setSpacing(6)
    dlg.title_label = QLabel("Select a service function", detail_wrap)
    dlg.title_label.setStyleSheet("font-weight: 700; font-size: 13px;")
    dlg.title_label.setWordWrap(True)
    detail_col.addWidget(dlg.title_label)
    dlg.desc_label = QLabel("", detail_wrap)
    dlg.desc_label.setWordWrap(True)
    detail_col.addWidget(dlg.desc_label)
    dlg.warning_banner = QLabel("", detail_wrap)
    dlg.warning_banner.setWordWrap(True)
    dlg.warning_banner.setFrameShape(QFrame.Shape.StyledPanel)
    dlg.warning_banner.setStyleSheet(
        "padding: 6px; border: 1px solid #d97706; color: #f59e0b; border-radius: 3px;"
    )
    dlg.warning_banner.hide()
    detail_col.addWidget(dlg.warning_banner)
    _build_detail_tables(dlg, detail_wrap, detail_col)

    splitter.addWidget(detail_wrap)
    splitter.setStretchFactor(0, 1)
    splitter.setStretchFactor(1, 2)
    splitter.setSizes([360, 660])
    root.addWidget(splitter, 1)

    footer = QHBoxLayout()
    dlg.status_label = QLabel("Ready", dlg)
    dlg.close_btn = QPushButton("Close", dlg)
    footer.addWidget(dlg.status_label, 1)
    footer.addWidget(dlg.close_btn)
    root.addLayout(footer)


def render_selected_action_detail(
    dlg: ServiceFunctionsDialog,
    spec: ServiceActionSpec | None,
    live_vals: Mapping[str, Any],
    param_getters: dict[str, Callable[[], Any]],
    *,
    last_result: ServiceActionResult | None = None,
) -> None:
    """Render the right-hand detail pane for ``spec`` (or empty state when ``None``)."""
    _clear_form_layout(dlg.params_layout)
    param_getters.clear()
    if spec is None:
        dlg.title_label.setText("No service functions registered")
        dlg.desc_label.setText("Install or enable a platform plugin exposing service actions.")
        dlg.warning_banner.hide()
        populate_preconditions_table(dlg.preconditions_table, (), label=dlg.preconditions_label)
        dlg.params_scroll.hide()
        populate_values_table(dlg.values_table, None)
        return

    meta_bits = [spec.category.replace("_", " ").title(), spec.target_id]
    if spec.mutex_group:
        meta_bits.append(f"mutex: {spec.mutex_group}")
    dlg.title_label.setText(f"{spec.name} ({' · '.join(meta_bits)})")
    dlg.desc_label.setText(spec.description or "")

    warn_parts: list[str] = []
    if spec.commits_nvm:
        warn_parts.append("Writes persistent ECU NVM / EEPROM memory.")
    if spec.safety_warning:
        warn_parts.append(spec.safety_warning)
    if warn_parts:
        dlg.warning_banner.setText("WARNING: " + " ".join(warn_parts))
        dlg.warning_banner.show()
    else:
        dlg.warning_banner.hide()

    initial_pre = tuple(pre.evaluate(live_vals) for pre in spec.preconditions)
    populate_preconditions_table(
        dlg.preconditions_table, initial_pre, label=dlg.preconditions_label
    )

    dlg.params_scroll.setVisible(bool(spec.parameters))
    for param in spec.parameters:
        widget, getter = _build_param_editor(param, dlg)
        if param.description:
            widget.setToolTip(param.description)
        param_getters[param.name] = getter
        dlg.params_layout.addRow(f"{param.label}:", widget)
    populate_values_table(dlg.values_table, last_result)


def _service_live_conflict_reason(dlg: ServiceFunctionsDialog) -> str:
    return (
        (dlg._live_bus_conflict_provider() or "").strip()  # noqa: SLF001
        if dlg._live_bus_conflict_provider is not None  # noqa: SLF001
        else ""
    )


def _set_dialog_status(dlg: ServiceFunctionsDialog, text: str) -> None:
    dlg._set_status(text)  # noqa: SLF001


def is_keepalive_runner_event(event: ServiceActionEvent) -> bool:
    """Return True for periodic background keepalive ticks without a command result."""
    return event.status == "running" and event.result is None and event.keepalive_count > 0


def format_runner_event_status(event: ServiceActionEvent) -> str:
    """Format a ``ServiceActionEvent`` for ``ServiceFunctionsDialog.status_label``."""
    ka_label = f"keepalive #{event.keepalive_count}" if event.keepalive_count else ""
    ka = f" · {ka_label}" if ka_label else ""
    msg = event.message.strip()
    if ka_label and msg == ka_label:
        msg = ""
    suffix = f" {msg}" if msg else ""
    return f"{event.action_id}: {event.status}{ka}{suffix}".strip()


@dataclass(frozen=True)
class ServiceStatusContext:
    """Snapshot of dialog state passed when evaluating background status updates."""

    selected_action_id: str | None
    busy: bool = False
    close_pending: bool = False
    background_op: bool = False


class ServiceStatusController:
    """Coordinates dialog status_label updates against background keepalives and polls."""

    def __init__(self, label: QLabel) -> None:
        self._label = label
        self._keepalive_action_id: str | None = None
        self._keepalive_text: str | None = None

    def set_status(
        self,
        text: str,
        *,
        tooltip: str = "",
        keepalive_action_id: str | None = None,
    ) -> None:
        self._label.setText(text)
        self._label.setToolTip(tooltip)
        self._keepalive_action_id = keepalive_action_id
        self._keepalive_text = text if keepalive_action_id is not None else None

    def owns_background_status(self, action_id: str) -> bool:
        return self._keepalive_action_id == action_id and self._label.text() == self._keepalive_text

    def should_apply_runner_event(
        self,
        event: ServiceActionEvent,
        ctx: ServiceStatusContext,
    ) -> bool:
        if ctx.close_pending:
            return False
        if is_keepalive_runner_event(event):
            return (
                not ctx.busy
                and ctx.selected_action_id == event.action_id
                and self.owns_background_status(event.action_id)
            )
        is_non_terminal_running = event.status == "running" and (
            event.result is None or not event.result.completed
        )
        if ctx.background_op and is_non_terminal_running:
            return ctx.selected_action_id == event.action_id and self.owns_background_status(
                event.action_id
            )
        return True

    def apply_runner_event(
        self,
        event: ServiceActionEvent,
        ctx: ServiceStatusContext,
    ) -> bool:
        if not self.should_apply_runner_event(event, ctx):
            return False
        allows_keepalive = event.status == "running" and (
            event.result is None or not event.result.completed
        )
        self.set_status(
            format_runner_event_status(event),
            keepalive_action_id=event.action_id if allows_keepalive else None,
        )
        return True

    def apply_op_result(
        self,
        op_name: str,
        result: ServiceActionResult,
        ctx: ServiceStatusContext,
    ) -> bool:
        if ctx.close_pending:
            return False
        is_non_terminal_running = (
            op_name != "stop" and not result.completed and result.status == "running"
        )
        if (
            ctx.background_op
            and is_non_terminal_running
            and (
                ctx.selected_action_id != result.action_id
                or not self.owns_background_status(result.action_id)
            )
        ):
            return False
        self.set_status(
            f"{result.action_id}: {result.status}"
            + (f" - {result.message}" if result.message else ""),
            keepalive_action_id=result.action_id if is_non_terminal_running else None,
        )
        return True

    def apply_preconditions_status(
        self, results: Sequence[ServiceActionPreconditionResult]
    ) -> None:
        failed = sum(1 for r in results if r.blocking and not r.passed)
        self.set_status(
            "Preconditions passed" if not failed else f"Preconditions blocked ({failed} failed)"
        )


def ensure_service_bus_available(dlg: ServiceFunctionsDialog) -> bool:
    reason = _service_live_conflict_reason(dlg)
    if bool(getattr(dlg.controller, "bus_exclusive_active", False)):
        detail = f" ({reason})" if reason else ""
        _set_dialog_status(
            dlg,
            f"Adapter is busy with an exclusive bus operation{detail}. "
            "Wait for it to finish first.",
        )
        return False
    if not reason:
        return True
    if not callable(dlg._on_disconnect_live_bus):  # noqa: SLF001
        _set_dialog_status(dlg, f"Adapter is busy ({reason}). Stop live capture first.")
        return False
    ok = dlg._confirm(  # noqa: SLF001
        "Live Bus Busy",
        f"Cannot run service function while {reason}.\n\nDisconnect live stream now?",
    )
    if not ok:
        _set_dialog_status(dlg, "Operation cancelled while live telemetry stream is active.")
        return False
    try:
        dlg._on_disconnect_live_bus()  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        _set_dialog_status(dlg, f"Could not disconnect live stream: {exc}")
        return False
    remaining = _service_live_conflict_reason(dlg)
    if remaining:
        _set_dialog_status(dlg, f"Adapter is still busy ({remaining}).")
    return not remaining
