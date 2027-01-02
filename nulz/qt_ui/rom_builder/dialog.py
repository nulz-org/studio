"""Modal three-step Custom ROM Builder wizard dialog (SDK 1.6, ECU-agnostic)."""

from __future__ import annotations

import contextlib
import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from nulz_studio_sdk.rom_builder import (
    RomBuilderCancelledError,
    RomBuilderError,
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderProgress,
    RomBuilderProvider,
    RomBuilderRegistry,
    RomBuilderResult,
)
from PySide6.QtCore import QCoreApplication, QSignalBlocker, Qt
from PySide6.QtWidgets import QDialog, QWidget

from nulz.qt_ui.rom_builder._dialog_geometry import (
    RomBuilderGeometryState,
    handle_rom_builder_show,
    record_rom_builder_move,
    record_rom_builder_resize,
    sync_rom_builder_geometry,
)
from nulz.qt_ui.rom_builder._dialog_helpers import (
    ACTION_BUTTON_LABELS,
    build_rom_builder_request,
    can_advance_source_step,
    can_start_rom_build,
    compute_default_save_path,
    format_build_error_message,
    format_progress_message,
    format_size_kb,
    format_target_base_status,
    format_unsupported_detail,
    read_rom_file_interactive,
    resolve_browse_start_dir,
    save_result_bytes_interactive,
    set_button_accent,
    set_label_role,
    unsupported_card_title,
    validate_target_base_hash,
)
from nulz.qt_ui.rom_builder._dialog_ui import (
    STEP_FEATURES,
    STEP_OUTPUT,
    STEP_SOURCE,
    RomBuilderDialogFields,
    apply_build_error_view,
    apply_build_result_view,
    apply_dialog_card_theme,
    apply_inspect_supported_view,
    apply_plan_error_view,
    apply_plan_success_view,
    apply_source_inspection_meta,
    build_rom_builder_dialog_ui,
    clear_rom_builder_source_view,
    format_no_provider_match_detail,
    select_rom_builder_provider,
    selected_rom_builder_provider_id,
    show_rom_builder_unsupported_view,
    sync_rom_builder_controls,
)
from nulz.qt_ui.rom_builder.worker import RomBuilderWorker
from nulz.qt_ui.services import DialogService, resolve_dialog_service
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.rom.engine import MAX_ROM_IMAGE_BYTES

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz_studio_sdk.rom_overlays import RomImageResolution
    from PySide6.QtGui import QCloseEvent, QMoveEvent, QResizeEvent, QShowEvent

    from nulz.rom.defs import RomDefinition

RomBuilderOutcomeAction = Literal["cancelled", "use_in_flasher", "open_in_editor", "saved"]


@dataclass(frozen=True)
class RomBuilderDialogOutcome:
    """Structured outcome returned by ``RomBuilderDialog.outcome`` after ``exec()``."""

    action: RomBuilderOutcomeAction = "cancelled"
    result: RomBuilderResult | None = None
    saved_path: Path | None = None
    suggested_save_path: Path | None = None
    source_path: Path | None = None
    source_bytes: bytes | None = None
    inspection: RomBuilderInspection | None = None
    plan: RomBuilderPlan | None = None


class RomBuilderDialog(RomBuilderDialogFields, QDialog):
    """Modal ECU-agnostic three-step Custom ROM Builder dialog backed by SDK 1.6 providers."""

    def __init__(  # noqa: PLR0913
        self,
        rom_builder_registry: RomBuilderRegistry,
        *,
        rom_image_resolver: (
            Callable[[bytes], tuple[RomDefinition | None, RomImageResolution | None]] | None
        ) = None,
        initial_source_path: Path | None = None,
        initial_source_bytes: bytes | None = None,
        initial_source_label: str = "",
        dirty_source_notice: str = "",
        readback_dir: Path | None = None,
        launched_from_flasher: bool = False,
        allow_use_in_flasher: bool = True,
        on_build_active_changed: Callable[[bool], None] | None = None,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        dialogs: DialogService | None = None,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._registry = rom_builder_registry
        self._rom_image_resolver = rom_image_resolver
        self._readback_dir = readback_dir
        self._launched_from_flasher = bool(launched_from_flasher)
        self._allow_use_in_flasher = bool(allow_use_in_flasher or launched_from_flasher)
        self._get_dir = get_dir
        self._remember_dir = remember_dir
        self._dialogs = resolve_dialog_service(self, dialogs)
        self._theme = theme

        self._closed = False
        self._geom = RomBuilderGeometryState()
        self._current_step = STEP_SOURCE
        self._source_path: Path | None = None
        self._source_bytes: bytes = b""
        self._source_sha256 = self._source_label = ""
        self._resolved_def: RomDefinition | None = None
        self._resolved_res: RomImageResolution | None = None

        self._provider: RomBuilderProvider | None = None
        self._inspection: RomBuilderInspection | None = None
        self._plan: RomBuilderPlan | None = None
        self._build_result: RomBuilderResult | None = None
        self._browsed_save_path: Path | None = None
        self._clean_defaults_rebuild = False
        self._last_build_error = ""
        self._outcome = RomBuilderDialogOutcome()

        self._target_base_path: Path | None = None
        self._target_base_bytes: bytes | None = None
        self._target_base_sha256 = ""
        self._target_base_hash_error = ""

        self._inspect_inflight = self._plan_inflight = self._build_inflight = False

        self._worker = RomBuilderWorker(on_build_active_changed=on_build_active_changed)
        queued = Qt.ConnectionType.QueuedConnection
        self._worker.signals.inspect_finished.connect(self._on_inspect_finished, queued)
        self._worker.signals.plan_finished.connect(self._on_plan_finished, queued)
        self._worker.signals.build_progress.connect(self._on_build_progress, queued)
        self._worker.signals.build_finished.connect(self._on_build_finished, queued)

        build_rom_builder_dialog_ui(self, theme)
        self.save_path_edit.textEdited.connect(self._on_save_path_edited)
        set_button_accent(self.use_in_flasher_btn, accent=self._launched_from_flasher)
        set_button_accent(self.open_in_editor_btn, accent=not self._launched_from_flasher)

        if dirty_source_notice:
            self.dirty_source_notice.set_content(
                dirty_source_notice, title="Unsaved Editor Edits Not Used", severity="warn"
            )
            self.dirty_source_notice.setVisible(True)

        self._sync_controls()
        sync_rom_builder_geometry(self, recenter=False)

        if initial_source_bytes is not None and len(initial_source_bytes) > 0:
            self.load_source_bytes(
                initial_source_bytes,
                source_path=initial_source_path,
                label=initial_source_label,
            )
        elif initial_source_path is not None:
            self.load_source_file(initial_source_path)

    @property
    def current_step(self) -> int:
        return self._current_step

    @property
    def outcome(self) -> RomBuilderDialogOutcome:
        return self._outcome

    @property
    def inspection(self) -> RomBuilderInspection | None:
        return self._inspection

    @property
    def plan(self) -> RomBuilderPlan | None:
        return self._plan

    @property
    def build_result(self) -> RomBuilderResult | None:
        return self._build_result

    @property
    def current_plan_seq(self) -> int:
        return self._worker.plan_seq

    @property
    def is_busy(self) -> bool:
        return (
            self._inspect_inflight
            or self._plan_inflight
            or self._build_inflight
            or self.feature_list.has_pending_option_changes()
        )

    @property
    def is_building(self) -> bool:
        return self._build_inflight or self._worker.is_building

    @property
    def has_deferred_worker_cleanup(self) -> bool:
        return self._worker.has_deferred_cleanup

    def selected_builder_provider_id(self) -> str | None:
        return selected_rom_builder_provider_id(self)

    def select_builder_provider(self, provider_id: str | None) -> bool:
        return select_rom_builder_provider(self, provider_id)

    def _on_builder_provider_changed(self, _index: int = -1) -> None:
        if self._build_inflight or not self._source_bytes:
            return
        self.load_source_bytes(
            self._source_bytes, source_path=self._source_path, label=self._source_label
        )

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        apply_dialog_card_theme(self, theme)
        self.budget_panel.set_theme(theme)
        self.feature_list.set_theme(theme)
        sync_rom_builder_geometry(self, recenter=False)

    def _can_advance_from_source(self) -> bool:
        return can_advance_source_step(self)

    def _max_reachable_step(self) -> int:
        if self._build_inflight or self._build_result is not None or self._last_build_error:
            return STEP_OUTPUT
        return STEP_FEATURES if self._can_advance_from_source() else STEP_SOURCE

    def go_to_step(self, step: int) -> bool:
        if self._build_inflight:
            return False
        target = max(STEP_SOURCE, min(STEP_OUTPUT, int(step)))
        if target > self._max_reachable_step():
            return False
        self._current_step = target
        self.step_stack.setCurrentIndex(target)
        self._sync_controls()
        sync_rom_builder_geometry(self, recenter=False)
        return True

    def go_next_step(self) -> bool:
        if self._current_step == STEP_SOURCE:
            return self.go_to_step(STEP_FEATURES)
        if self._current_step == STEP_FEATURES:
            return self.start_build()
        return False

    def go_prev_step(self) -> bool:
        if self._build_inflight or self._current_step <= STEP_SOURCE:
            return False
        return self.go_to_step(self._current_step - 1)

    def wait_for_idle(self, timeout_s: float = 5.0) -> bool:
        """Pump the Qt event loop until async inspect/plan/build work settles."""
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            if not self.is_busy and not self._worker.has_running_workers:
                QCoreApplication.processEvents()
                return True
            time.sleep(0.005)
        QCoreApplication.processEvents()
        return not self.is_busy

    def browse_source_image(self) -> None:
        if self._build_inflight:
            return
        start_dir = resolve_browse_start_dir(
            self._source_path, self._readback_dir, get_dir=self._get_dir
        )
        chosen, _ = self._dialogs.open_file(
            self,
            "Select Clean Source ROM Image (.bin)",
            start_dir,
            "ROM Images (*.bin);;All files (*)",
        )
        if chosen:
            if self._remember_dir is not None:
                self._remember_dir("rom", chosen)
            self.load_source_file(Path(chosen))

    def load_source_file(self, path: Path | str) -> bool:
        loaded = read_rom_file_interactive(
            self,
            path,
            max_bytes=MAX_ROM_IMAGE_BYTES,
            error_title="ROM Read Error",
            error_prefix="Failed to read",
        )
        if loaded is None:
            return False
        resolved, data = loaded
        self.load_source_bytes(data, source_path=resolved, label=str(resolved))
        return True

    def load_source_bytes(
        self,
        image: bytes | bytearray,
        *,
        source_path: Path | None = None,
        label: str = "",
    ) -> None:
        data = bytes(image)
        if not data:
            return
        self._invalidate_build_result()
        self._current_step = STEP_SOURCE
        self.step_stack.setCurrentIndex(STEP_SOURCE)
        self._source_path = source_path
        self._source_bytes = data
        self._source_sha256 = hashlib.sha256(data).hexdigest()
        self._source_label = label or (str(source_path) if source_path is not None else "ROM image")
        self.source_path_edit.setText(self._source_label)

        self._provider = None
        self._inspection = None
        self._plan = None
        self._clean_defaults_rebuild = False
        self._reset_superseded_inputs()
        clear_rom_builder_source_view(self)

        self._resolved_def = None
        self._resolved_res = None
        if self._rom_image_resolver is not None:
            with contextlib.suppress(Exception):
                self._resolved_def, self._resolved_res = self._rom_image_resolver(data)

        self.source_summary_label.setText(
            f"Inspecting {format_size_kb(len(data))} \u00b7 "
            f"SHA-256: {self._source_sha256[:8].upper()}..."
        )
        self._inspect_inflight = True
        self._plan_inflight = False
        self._worker.invalidate_plans()
        self._worker.start_inspect(
            self._registry,
            data,
            resolution=self._resolved_res,
            base_definition=self._resolved_def,
            provider_id=self.selected_builder_provider_id(),
        )
        self._sync_controls()
        sync_rom_builder_geometry(self, recenter=False)

    def _reset_superseded_inputs(self) -> None:
        self._target_base_path = None
        self._target_base_bytes = None
        self._target_base_sha256 = ""
        self._target_base_hash_error = ""
        self.target_base_path_edit.clear()
        self.target_base_status_label.setText("")
        with QSignalBlocker(self.superseded_confirm_check):
            self.superseded_confirm_check.setChecked(False)

    def _invalidate_build_result(self) -> None:
        self._build_result = None
        self._browsed_save_path = None
        self._last_build_error = ""
        self.result_panel.setVisible(False)
        self.build_error_banner.setVisible(False)
        self.post_build_notices_host.setVisible(False)

    def _on_inspect_finished(
        self,
        seq: int,
        provider_obj: object,
        inspection_obj: object,
        err_msg: str,
    ) -> None:
        if self._closed or seq != self._worker.inspect_seq:
            return
        self._inspect_inflight = False
        if (
            err_msg
            or not isinstance(inspection_obj, RomBuilderInspection)
            or not isinstance(provider_obj, RomBuilderProvider)
        ):
            self._plan_inflight = False
            title = "ROM Inspection Failed" if err_msg else "Unsupported ROM Image"
            detail = err_msg or format_no_provider_match_detail(self)
            show_rom_builder_unsupported_view(self, title, format_unsupported_detail(detail, ()))
            self._sync_controls()
            sync_rom_builder_geometry(self, recenter=False)
            return

        self._provider = provider_obj
        self._inspection = inspection_obj
        apply_source_inspection_meta(
            self,
            provider_obj,
            inspection_obj,
            source_bytes_len=len(self._source_bytes),
            source_sha256=self._source_sha256,
            source_label=self._source_label,
        )

        if not inspection_obj.supported:
            self._plan_inflight = False
            reason = (
                inspection_obj.unsupported_reason
                or "This ROM image is not supported by Custom ROM Builder."
            )
            show_rom_builder_unsupported_view(
                self,
                unsupported_card_title(inspection_obj),
                format_unsupported_detail(reason, inspection_obj.diagnostics),
            )
            self._sync_controls()
            sync_rom_builder_geometry(self, recenter=False)
            return

        self._clean_defaults_rebuild = apply_inspect_supported_view(
            self, provider_obj, inspection_obj
        )
        self._schedule_plan()
        self._sync_controls()
        sync_rom_builder_geometry(self, recenter=False)

    def browse_target_base_image(self) -> None:
        if self._build_inflight:
            return
        start_dir = resolve_browse_start_dir(
            self._target_base_path, self._source_path, get_dir=self._get_dir
        )
        chosen, _ = self._dialogs.open_file(
            self,
            "Select Target Stock Base ROM Image (.bin)",
            start_dir,
            "ROM Images (*.bin);;All files (*)",
        )
        if chosen:
            self.load_target_base_file(Path(chosen))

    def load_target_base_file(self, path: Path | str) -> bool:
        loaded = read_rom_file_interactive(
            self,
            path,
            max_bytes=MAX_ROM_IMAGE_BYTES,
            error_title="Target Base Read Error",
            error_prefix="Failed to read target base image",
        )
        if loaded is None:
            return False
        resolved, data = loaded
        self.set_target_base_image(data, path=resolved)
        return True

    def set_target_base_image(self, data: bytes | bytearray, *, path: Path | None = None) -> None:
        payload = bytes(data)
        if not payload:
            return
        self._invalidate_build_result()
        self._target_base_path = path
        self._target_base_bytes = payload
        self._target_base_sha256 = hashlib.sha256(payload).hexdigest()
        self.target_base_path_edit.setText(str(path) if path is not None else "target_base.bin")
        self._target_base_hash_error = validate_target_base_hash(
            self._inspection, self._target_base_sha256
        )
        text, role = format_target_base_status(
            target_base_bytes=self._target_base_bytes,
            target_base_sha256=self._target_base_sha256,
            target_base_hash_error=self._target_base_hash_error,
            plan=None,
        )
        self.target_base_status_label.setText(text)
        set_label_role(self.target_base_status_label, role)
        self._schedule_plan()
        self._sync_controls()

    def _on_superseded_confirm_toggled(self, _checked: bool = False) -> None:  # noqa: FBT001, FBT002
        self._invalidate_build_result()
        self._schedule_plan()
        self._sync_controls()

    def _on_selection_changed(self) -> None:
        self._invalidate_build_result()
        self._schedule_plan()
        self._sync_controls()

    def _on_option_pending_changed(self, pending: bool) -> None:  # noqa: FBT001
        if pending:
            self._invalidate_build_result()
        self._sync_controls()

    def _on_fit_hint_clicked(self, _feature_id: str, _detail: str) -> None:
        """Fit-hint toggle is handled inline by FeatureListPanel."""

    def _schedule_plan(self) -> None:
        if (
            self._closed
            or self._provider is None
            or self._inspection is None
            or not self._inspection.supported
            or not self._source_bytes
        ):
            return
        req = build_rom_builder_request(self)
        self.feature_list.sync_emitted_option_states()
        self._plan_inflight = True
        self._worker.start_plan(
            self._registry,
            self._provider.provider_id,
            self._source_bytes,
            req,
            resolution=self._resolved_res,
            base_definition=self._resolved_def,
        )

    def _on_plan_finished(self, seq: int, plan_obj: object, err_msg: str) -> None:
        if self._closed or seq != self._worker.plan_seq:
            return
        self._plan_inflight = False
        if err_msg or not isinstance(plan_obj, RomBuilderPlan):
            self._plan = None
            apply_plan_error_view(
                self,
                self._inspection,
                err_txt=err_msg or "Failed to compute build plan.",
                target_base_bytes=self._target_base_bytes,
                target_base_sha256=self._target_base_sha256,
                target_base_hash_error=self._target_base_hash_error,
            )
        else:
            self._plan = plan_obj
            apply_plan_success_view(self, self._inspection, plan_obj)
        self._sync_controls()
        if self._current_step == STEP_SOURCE:
            sync_rom_builder_geometry(self, recenter=False)

    def _can_start_build(self) -> bool:
        return can_start_rom_build(self)

    def start_build(self) -> bool:
        self.feature_list.flush_pending_option_changes()
        if not self._can_start_build() or self._provider is None:
            return False
        self._invalidate_build_result()
        req = build_rom_builder_request(self)
        self._build_inflight = True
        self._current_step = STEP_OUTPUT
        self.step_stack.setCurrentIndex(STEP_OUTPUT)
        self.progress_bar.setValue(0)
        self.status_label.setText("Starting build...")
        self.progress_row_widget.setVisible(True)
        self._worker.start_build(
            self._registry,
            self._provider.provider_id,
            self._source_bytes,
            req,
            resolution=self._resolved_res,
            base_definition=self._resolved_def,
        )
        self._sync_controls()
        sync_rom_builder_geometry(self, recenter=False)
        return True

    def cancel_active_build(self) -> None:
        if not self._build_inflight:
            return
        self.status_label.setText("Cancelling build...")
        self.cancel_build_btn.setEnabled(False)
        self._worker.cancel_build()

    def _on_build_progress(self, seq: int, prog_obj: object) -> None:
        if (
            self._closed
            or seq != self._worker.build_seq
            or not isinstance(prog_obj, RomBuilderProgress)
        ):
            return
        self.progress_bar.setValue(max(0, min(100, round(prog_obj.fraction * 100.0))))
        self.status_label.setText(
            format_progress_message(
                prog_obj.stage, prog_obj.message, prog_obj.step_index, prog_obj.step_total
            )
        )

    def _on_build_finished(
        self,
        seq: int,
        result_obj: object,
        builder_err_obj: object,
        err_msg: str,
    ) -> None:
        if self._closed or seq != self._worker.build_seq:
            return
        self._build_inflight = False
        self.progress_row_widget.setVisible(False)
        if isinstance(builder_err_obj, RomBuilderCancelledError):
            self._last_build_error = "Build cancelled."
            apply_build_error_view(
                self,
                title="Build Cancelled",
                body=(
                    "Build was cancelled before completion. Return to Features & Budget or retry."
                ),
                diag_text="Build cancelled.",
                severity="muted",
            )
            self._sync_controls()
            sync_rom_builder_geometry(self, recenter=False)
            return
        if (
            isinstance(builder_err_obj, RomBuilderError)
            or err_msg
            or not isinstance(result_obj, RomBuilderResult)
        ):
            msg = format_build_error_message(builder_err_obj, err_msg)
            self._last_build_error = msg
            apply_build_error_view(
                self, title="Build Failed", body=msg, diag_text=msg, severity="error"
            )
            self._sync_controls()
            sync_rom_builder_geometry(self, recenter=False)
            return

        self._build_result = result_obj
        self._last_build_error = ""
        apply_build_result_view(
            self,
            result_obj,
            default_save_path=self._default_save_path_for(result_obj),
            clean_defaults_rebuild=(
                self._clean_defaults_rebuild and result_obj.action_kind == "rebuild"
            ),
            theme=self._theme,
        )
        self._sync_controls()
        sync_rom_builder_geometry(self, recenter=False)

    def _default_save_path_for(self, result: RomBuilderResult) -> Path:
        return compute_default_save_path(
            result,
            inspection=self._inspection,
            readback_dir=self._readback_dir,
            source_path=self._source_path,
            get_dir=self._get_dir,
        )

    def _on_save_path_edited(self, _text: str = "") -> None:
        self._browsed_save_path = None

    def browse_save_path(self) -> None:
        if self._build_result is None or self._build_inflight:
            return
        initial = self.save_path_edit.text().strip() or str(
            self._default_save_path_for(self._build_result)
        )
        chosen, _ = self._dialogs.save_file(
            self,
            "Save Built ROM Image (.bin)",
            initial,
            "ROM Images (*.bin);;All files (*)",
        )
        if chosen:
            self._browsed_save_path = Path(chosen).expanduser().resolve()
            self.save_path_edit.setText(chosen)

    def _finish_with_outcome(
        self,
        action: RomBuilderOutcomeAction,
        *,
        saved_path: Path | None,
        suggested_save_path: Path | None,
    ) -> bool:
        self._outcome = RomBuilderDialogOutcome(
            action=action,
            result=self._build_result,
            saved_path=saved_path,
            suggested_save_path=suggested_save_path,
            source_path=self._source_path,
            source_bytes=self._source_bytes or None,
            inspection=self._inspection,
            plan=self._plan,
        )
        self.accept()
        return True

    def _save_and_finish(self, action: RomBuilderOutcomeAction) -> bool:
        if self._build_result is None or self._build_inflight:
            return False
        saved = save_result_bytes_interactive(
            self,
            self._build_result,
            raw_path=self.save_path_edit.text(),
            source_path=self._source_path,
            remember_dir=self._remember_dir,
            confirmed_overwrite_path=self._browsed_save_path,
        )
        if saved is None:
            return False
        return self._finish_with_outcome(action, saved_path=saved, suggested_save_path=saved)

    def save_built_rom_and_close(self) -> bool:
        return self._save_and_finish("saved")

    def open_built_rom_in_editor(self) -> bool:
        if self._build_result is None or self._build_inflight:
            return False
        raw_path = self.save_path_edit.text().strip()
        sugg = (
            Path(raw_path).expanduser()
            if raw_path
            else self._default_save_path_for(self._build_result)
        )
        return self._finish_with_outcome(
            "open_in_editor", saved_path=None, suggested_save_path=sugg
        )

    def use_built_rom_in_flasher(self) -> bool:
        return self._save_and_finish("use_in_flasher")

    def _sync_controls(self) -> None:
        building = self._build_inflight
        action_kind = self._plan.action_kind if self._plan is not None else "build"
        sync_rom_builder_controls(
            self,
            current_step=self._current_step,
            max_reachable_step=self._max_reachable_step(),
            building=building,
            has_result=self._build_result is not None and not building,
            has_build_error=bool(self._last_build_error) and not building,
            can_advance_source=self._can_advance_from_source(),
            can_edit=(
                not building
                and not self._inspect_inflight
                and self._inspection is not None
                and self._inspection.supported
            ),
            can_build=self._can_start_build(),
            action_label=ACTION_BUTTON_LABELS.get(action_kind, "Build Custom ROM"),
            allow_use_in_flasher=self._allow_use_in_flasher,
        )

    def cleanup_signals(self) -> None:
        self._closed = True
        self._inspect_inflight = self._plan_inflight = self._build_inflight = False
        self.feature_list.cancel_pending_option_changes()
        self._worker.cleanup()

    def done(self, result: int) -> None:
        if result != int(QDialog.DialogCode.Accepted):
            self._outcome = RomBuilderDialogOutcome(
                action="cancelled",
                source_path=self._source_path,
                source_bytes=self._source_bytes or None,
                inspection=self._inspection,
                plan=self._plan,
            )
        self.cleanup_signals()
        super().done(result)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        handle_rom_builder_show(self)

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        record_rom_builder_move(self, event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        record_rom_builder_resize(self, event)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.cleanup_signals()
        super().closeEvent(event)
