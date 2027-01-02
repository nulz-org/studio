"""Three-step wizard chrome, theming, state sync, and ui_id wiring for RomBuilderDialog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QHBoxLayout,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
)

from nulz.qt_ui.rom_builder._dialog_geometry import (
    ROM_BUILDER_MIN_HEIGHT,
    ROM_BUILDER_MIN_WIDTH,
    sync_rom_builder_geometry,
)
from nulz.qt_ui.rom_builder._dialog_helpers import (
    build_post_build_notices,
    build_result_headline,
    extract_budget_overflow_details,
    format_build_result_summary,
    format_compact_source_context,
    format_plan_diagnostics,
    format_plan_summary,
    format_plan_write_constraints,
    format_source_detail_rows,
    format_source_summary,
    format_step2_source_prereq_hint,
    format_superseded_confirm_text,
    format_superseded_detail_rows,
    format_target_base_status,
    is_superseded_inspection,
    requires_target_base_image,
    set_button_accent,
    set_label_role,
)
from nulz.qt_ui.rom_builder._dialog_steps import (
    STEP_FEATURES,
    STEP_OUTPUT,
    STEP_SOURCE,
    build_step_features_page,
    build_step_output_page,
    build_step_source_page,
)
from nulz.qt_ui.rom_builder._wizard_chrome import (
    CalloutBanner,
    CalloutSeverity,
    KeyValueTable,
    WizardStepHeader,
    render_rom_chip_pixmap,
    render_status_pixmap,
    rgba_tint,
)
from nulz.qt_ui.theme import ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from pathlib import Path

    from nulz_studio_sdk.rom_builder import (
        RomBuilderInspection,
        RomBuilderPlan,
        RomBuilderProvider,
        RomBuilderResult,
    )
    from PySide6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QFrame,
        QLabel,
        QLineEdit,
        QProgressBar,
        QSplitter,
        QWidget,
    )

    from nulz.qt_ui.rom_builder.budget_widget import ResourceBudgetPanel
    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialog
    from nulz.qt_ui.rom_builder.feature_list import FeatureListPanel

__all__ = [
    "STEP_FEATURES",
    "STEP_OUTPUT",
    "STEP_SOURCE",
    "RomBuilderDialogFields",
    "apply_build_error_view",
    "apply_build_result_view",
    "apply_dialog_card_theme",
    "apply_inspect_supported_view",
    "apply_plan_error_view",
    "apply_plan_success_view",
    "apply_plan_summary_view",
    "apply_source_inspection_meta",
    "apply_superseded_card_view",
    "attach_rom_builder_ui_ids",
    "build_rom_builder_dialog_ui",
    "clear_rom_builder_source_view",
    "format_no_provider_match_detail",
    "populate_rom_builder_providers",
    "select_rom_builder_provider",
    "selected_rom_builder_provider_id",
    "show_rom_builder_unsupported_view",
    "sync_rom_builder_controls",
]


class RomBuilderDialogFields:
    """Typed widget attributes populated by ``build_rom_builder_dialog_ui``."""

    step_header: WizardStepHeader
    step_stack: QStackedWidget
    page_source: QWidget
    page_features: QWidget
    page_output: QWidget
    source_page_content: QWidget
    output_page_content: QWidget

    source_card: QFrame
    builder_combo: QComboBox
    source_path_edit: QLineEdit
    browse_source_btn: QPushButton
    dirty_source_notice: CalloutBanner
    source_summary_label: QLabel
    source_details_divider: QFrame
    source_empty_state: QWidget
    source_empty_icon_label: QLabel
    source_details_table: KeyValueTable
    unsupported_card: CalloutBanner
    unsupported_title_label: QLabel
    unsupported_detail_label: QLabel
    clean_defaults_notice: CalloutBanner
    superseded_card: QFrame
    superseded_icon_label: QLabel
    superseded_title_label: QLabel
    superseded_detail_label: KeyValueTable
    target_base_container: QWidget
    target_base_path_edit: QLineEdit
    browse_target_base_btn: QPushButton
    target_base_status_label: QLabel
    superseded_confirm_check: QCheckBox

    source_context_bar: QFrame
    source_context_label: QLabel
    change_source_btn: QPushButton
    features_pane: QFrame
    main_splitter: QSplitter
    feature_list: FeatureListPanel
    budget_panel: ResourceBudgetPanel
    plan_summary_label: QLabel
    write_constraints_banner: CalloutBanner
    diagnostics_label: CalloutBanner

    progress_row_widget: QFrame
    progress_title_label: QLabel
    status_label: QLabel
    progress_bar: QProgressBar
    cancel_build_btn: QPushButton
    build_error_banner: CalloutBanner
    result_panel: QFrame
    result_icon_label: QLabel
    result_headline_label: QLabel
    result_summary_label: QLabel
    save_path_edit: QLineEdit
    save_path_browse_btn: QPushButton
    post_build_notices_host: QWidget
    post_build_notices_layout: QVBoxLayout
    _post_build_banners: list[CalloutBanner]

    cancel_btn: QPushButton
    back_btn: QPushButton
    next_btn: QPushButton
    build_btn: QPushButton
    retry_build_btn: QPushButton
    save_btn: QPushButton
    open_in_editor_btn: QPushButton
    use_in_flasher_btn: QPushButton


def _clear_vbox(layout: QVBoxLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        if item is None:
            continue
        w = item.widget()
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()


def _build_footer(dlg: RomBuilderDialog, root: QVBoxLayout) -> None:
    footer = QHBoxLayout()
    footer.setSpacing(8)

    dlg.cancel_btn = QPushButton("Close", dlg)
    dlg.back_btn = QPushButton("Back", dlg)
    dlg.next_btn = QPushButton("Next", dlg)
    dlg.next_btn.setProperty("accent", "true")
    dlg.build_btn = QPushButton("Build Custom ROM", dlg)
    dlg.build_btn.setProperty("accent", "true")
    dlg.retry_build_btn = QPushButton("Retry Build", dlg)
    dlg.retry_build_btn.setProperty("accent", "true")
    dlg.save_btn = QPushButton("Save .bin", dlg)
    dlg.open_in_editor_btn = QPushButton("Open in ROM Editor", dlg)
    dlg.use_in_flasher_btn = QPushButton("Use in Flasher", dlg)

    for btn in (
        dlg.cancel_btn,
        dlg.back_btn,
        dlg.next_btn,
        dlg.build_btn,
        dlg.retry_build_btn,
        dlg.save_btn,
        dlg.open_in_editor_btn,
        dlg.use_in_flasher_btn,
    ):
        btn.setAutoDefault(False)
        btn.setDefault(False)

    dlg.cancel_btn.clicked.connect(dlg.reject)
    dlg.back_btn.clicked.connect(dlg.go_prev_step)
    dlg.next_btn.clicked.connect(dlg.go_next_step)
    dlg.build_btn.clicked.connect(dlg.start_build)
    dlg.retry_build_btn.clicked.connect(dlg.start_build)
    dlg.save_btn.clicked.connect(dlg.save_built_rom_and_close)
    dlg.open_in_editor_btn.clicked.connect(dlg.open_built_rom_in_editor)
    dlg.use_in_flasher_btn.clicked.connect(dlg.use_built_rom_in_flasher)

    footer.addWidget(dlg.cancel_btn)
    footer.addWidget(dlg.back_btn)
    footer.addStretch(1)
    footer.addWidget(dlg.next_btn)
    footer.addWidget(dlg.build_btn)
    footer.addWidget(dlg.retry_build_btn)
    footer.addWidget(dlg.save_btn)
    footer.addWidget(dlg.open_in_editor_btn)
    footer.addWidget(dlg.use_in_flasher_btn)
    root.addLayout(footer)


def apply_dialog_card_theme(dlg: RomBuilderDialog, theme: ThemeTokens) -> None:
    surface = rgba_tint(theme.text, 0.03 if theme.is_dark else 0.025)
    dlg.source_card.setStyleSheet(
        f"QFrame#RomBuilderSourceCard {{ background-color: {surface}; "
        f"border: 1px solid {theme.thin}; border-radius: 5px; }}"
    )
    dlg.source_details_divider.setStyleSheet(f"background-color: {theme.thin}; border: none;")
    dlg.source_context_bar.setStyleSheet(
        f"QFrame#RomBuilderSourceContextBar {{ background-color: {surface}; "
        f"border: 1px solid {theme.thin}; border-radius: 4px; }}"
    )
    dlg.features_pane.setStyleSheet(
        f"QFrame#RomBuilderFeaturesPane {{ background-color: {surface}; "
        f"border: 1px solid {theme.thin}; border-radius: 5px; }}"
    )
    dlg.progress_row_widget.setStyleSheet(
        f"QFrame#RomBuilderProgressCard {{ background-color: {surface}; "
        f"border: 1px solid {theme.thin}; border-radius: 5px; }}"
    )
    dlg.result_panel.setStyleSheet(
        f"QFrame#RomBuilderResultPanel {{ background-color: {surface}; "
        f"border: 1px solid {theme.thin}; border-radius: 6px; }}"
    )
    amb_bg = rgba_tint(theme.amber, 0.08 if theme.is_dark else 0.065)
    dlg.superseded_card.setStyleSheet(
        f"QFrame#RomBuilderSupersededCard {{ background-color: {amb_bg}; "
        f"border: none; border-left: 3px solid {theme.amber}; border-radius: 4px; }}"
    )
    dlg.superseded_title_label.setStyleSheet(
        f"color: {theme.amber}; font-weight: 700; background: transparent; border: none;"
    )
    dlg.superseded_icon_label.setPixmap(
        render_status_pixmap("warn", theme.amber, size=scaled_px(17))
    )
    dlg.source_empty_icon_label.setPixmap(render_rom_chip_pixmap(theme.muted, size=scaled_px(30)))
    dlg.result_icon_label.setPixmap(render_status_pixmap("ok", theme.green, size=scaled_px(30)))
    dlg.source_details_table.apply_theme(theme)
    dlg.superseded_detail_label.apply_theme(theme)

    dlg.step_header.set_theme(theme)
    for banner in (
        dlg.dirty_source_notice,
        dlg.unsupported_card,
        dlg.clean_defaults_notice,
        dlg.write_constraints_banner,
        dlg.diagnostics_label,
        dlg.build_error_banner,
        *dlg._post_build_banners,  # noqa: SLF001
    ):
        banner.apply_theme(theme)


def attach_rom_builder_ui_ids(dlg: RomBuilderDialog) -> None:
    set_ui_ids(
        [
            (dlg, "dialog.rom_builder"),
            (dlg.page_source, "dialog.rom_builder.page.source"),
            (dlg.page_features, "dialog.rom_builder.page.features"),
            (dlg.page_output, "dialog.rom_builder.page.output"),
            (dlg.builder_combo, "dialog.rom_builder.builder_combo"),
            (dlg.source_path_edit, "dialog.rom_builder.source_path"),
            (dlg.browse_source_btn, "dialog.rom_builder.browse_source_btn"),
            (dlg.dirty_source_notice, "dialog.rom_builder.dirty_source_notice"),
            (dlg.source_summary_label, "dialog.rom_builder.source_summary"),
            (dlg.source_empty_state, "dialog.rom_builder.source_empty_state"),
            (dlg.source_details_table, "dialog.rom_builder.source_details"),
            (dlg.unsupported_card, "dialog.rom_builder.unsupported_card"),
            (dlg.unsupported_title_label, "dialog.rom_builder.unsupported_title"),
            (dlg.unsupported_detail_label, "dialog.rom_builder.unsupported_detail"),
            (dlg.clean_defaults_notice, "dialog.rom_builder.clean_defaults_notice"),
            (dlg.superseded_card, "dialog.rom_builder.superseded_card"),
            (dlg.superseded_detail_label, "dialog.rom_builder.superseded_detail"),
            (dlg.target_base_path_edit, "dialog.rom_builder.target_base_path"),
            (dlg.browse_target_base_btn, "dialog.rom_builder.browse_target_base_btn"),
            (dlg.target_base_status_label, "dialog.rom_builder.target_base_status"),
            (dlg.superseded_confirm_check, "dialog.rom_builder.superseded_confirm_check"),
            (dlg.source_context_label, "dialog.rom_builder.source_context"),
            (dlg.change_source_btn, "dialog.rom_builder.change_source_btn"),
            (dlg.feature_list, "dialog.rom_builder.feature_list"),
            (dlg.budget_panel, "dialog.rom_builder.budget"),
            (dlg.plan_summary_label, "dialog.rom_builder.plan_summary"),
            (dlg.write_constraints_banner, "dialog.rom_builder.write_constraints_banner"),
            (dlg.diagnostics_label, "dialog.rom_builder.diagnostics_label"),
            (dlg.progress_bar, "dialog.rom_builder.progress"),
            (dlg.status_label, "dialog.rom_builder.status"),
            (dlg.cancel_build_btn, "dialog.rom_builder.cancel_build_btn"),
            (dlg.build_error_banner, "dialog.rom_builder.build_error_banner"),
            (dlg.result_panel, "dialog.rom_builder.result_panel"),
            (dlg.result_summary_label, "dialog.rom_builder.result_summary"),
            (dlg.save_path_edit, "dialog.rom_builder.save_path_edit"),
            (dlg.save_path_browse_btn, "dialog.rom_builder.save_path_browse_btn"),
            (dlg.post_build_notices_host, "dialog.rom_builder.post_build_notices"),
            (dlg.back_btn, "dialog.rom_builder.back_btn"),
            (dlg.next_btn, "dialog.rom_builder.next_btn"),
            (dlg.build_btn, "dialog.rom_builder.build_btn"),
            (dlg.retry_build_btn, "dialog.rom_builder.retry_build_btn"),
            (dlg.save_btn, "dialog.rom_builder.save_btn"),
            (dlg.open_in_editor_btn, "dialog.rom_builder.open_in_editor_btn"),
            (dlg.use_in_flasher_btn, "dialog.rom_builder.use_in_flasher_btn"),
            (dlg.cancel_btn, "dialog.rom_builder.cancel_btn"),
        ]
    )


def clear_rom_builder_source_view(dlg: RomBuilderDialog) -> None:
    dlg.feature_list.clear()
    dlg.budget_panel.clear()
    dlg.source_context_label.setText("")
    dlg.source_details_table.clear()
    dlg.source_summary_label.setVisible(True)
    for w in (
        dlg.source_empty_state,
        dlg.source_details_divider,
        dlg.source_details_table,
        dlg.unsupported_card,
        dlg.clean_defaults_notice,
        dlg.superseded_card,
        dlg.plan_summary_label,
        dlg.write_constraints_banner,
        dlg.diagnostics_label,
        dlg.build_error_banner,
        dlg.result_panel,
        dlg.post_build_notices_host,
    ):
        w.setVisible(False)
    _clear_vbox(dlg.post_build_notices_layout)
    dlg._post_build_banners.clear()  # noqa: SLF001


def show_rom_builder_unsupported_view(dlg: RomBuilderDialog, title: str, detail: str) -> None:
    dlg.source_empty_state.setVisible(False)
    dlg.source_summary_label.setVisible(True)
    dlg.unsupported_card.set_content(detail, title=title, severity="error")
    dlg.unsupported_card.setVisible(True)
    dlg.clean_defaults_notice.setVisible(False)
    dlg.superseded_card.setVisible(False)
    dlg.feature_list.clear()
    dlg.budget_panel.clear()


def apply_superseded_card_view(  # noqa: PLR0913
    dlg: RomBuilderDialog,
    insp: RomBuilderInspection,
    plan: RomBuilderPlan | None,
    *,
    target_base_bytes: bytes | None,
    target_base_sha256: str,
    target_base_hash_error: str,
    plan_error: str = "",
) -> None:
    is_sup = is_superseded_inspection(insp, plan)
    need_base = requires_target_base_image(insp, plan)
    show_base = need_base or target_base_bytes is not None
    show_card = is_sup or show_base
    dlg.superseded_card.setVisible(show_card)
    if not show_card:
        return
    dlg.superseded_title_label.setText(
        "Superseded ROM Upgrade" if is_sup else "Target Base ROM Required"
    )
    dlg.superseded_detail_label.setVisible(is_sup)
    dlg.superseded_confirm_check.setVisible(is_sup)
    if is_sup:
        dlg.superseded_detail_label.set_rows(format_superseded_detail_rows(insp))
        dlg.superseded_confirm_check.setText(format_superseded_confirm_text(insp))
    dlg.target_base_container.setVisible(show_base)
    if show_base:
        text, role = format_target_base_status(
            target_base_bytes=target_base_bytes,
            target_base_sha256=target_base_sha256,
            target_base_hash_error=target_base_hash_error,
            plan=plan,
            plan_error=plan_error,
        )
        dlg.target_base_status_label.setText(text)
        set_label_role(dlg.target_base_status_label, role)


def apply_build_error_view(
    dlg: RomBuilderDialog,
    *,
    title: str,
    body: str,
    diag_text: str,
    severity: CalloutSeverity,
) -> None:
    dlg.build_error_banner.set_content(body, title=title, severity=severity)
    dlg.build_error_banner.setVisible(True)
    dlg.diagnostics_label.set_content(diag_text, severity=severity)
    dlg.diagnostics_label.setVisible(True)


def apply_build_result_view(
    dlg: RomBuilderDialog,
    result: RomBuilderResult,
    *,
    default_save_path: Path,
    clean_defaults_rebuild: bool,
    theme: ThemeTokens,
) -> None:
    dlg.build_error_banner.setVisible(False)
    dlg.result_headline_label.setText(build_result_headline(result))
    dlg.result_summary_label.setText(format_build_result_summary(result))
    dlg.save_path_edit.setText(str(default_save_path))
    dlg.result_panel.setVisible(True)

    notices = build_post_build_notices(result, clean_defaults_rebuild=clean_defaults_rebuild)
    _clear_vbox(dlg.post_build_notices_layout)
    dlg._post_build_banners.clear()  # noqa: SLF001
    for sev, title, body in notices:
        banner = CalloutBanner(
            sev, title=title, body=body, theme=theme, parent=dlg.post_build_notices_host
        )
        dlg._post_build_banners.append(banner)  # noqa: SLF001
        dlg.post_build_notices_layout.addWidget(banner)
    dlg.post_build_notices_host.setVisible(bool(notices))


def apply_source_inspection_meta(  # noqa: PLR0913
    dlg: RomBuilderDialog,
    provider: RomBuilderProvider,
    insp: RomBuilderInspection,
    *,
    source_bytes_len: int,
    source_sha256: str,
    source_label: str,
) -> None:
    dlg.source_empty_state.setVisible(False)
    dlg.source_summary_label.setVisible(True)
    dlg.source_summary_label.setText(
        format_source_summary(
            insp,
            source_bytes_len=source_bytes_len,
            source_sha256=source_sha256,
            provider=provider,
        )
    )
    detail_rows = format_source_detail_rows(
        insp,
        source_bytes_len=source_bytes_len,
        source_sha256=source_sha256,
        provider=provider,
    )
    dlg.source_details_table.set_rows(detail_rows)
    dlg.source_details_divider.setVisible(bool(detail_rows))
    dlg.source_details_table.setVisible(bool(detail_rows))
    dlg.source_context_label.setText(format_compact_source_context(insp, source_label=source_label))


def apply_inspect_supported_view(
    dlg: RomBuilderDialog,
    provider: RomBuilderProvider,
    insp: RomBuilderInspection,
) -> bool:
    """Populate Step 1/2 widgets for a supported inspection; return clean_defaults_rebuild."""
    dlg.unsupported_card.setVisible(False)
    caps = provider.capabilities()
    is_patched = (
        insp.match_kind == "patched" or insp.can_rebuild_in_place or bool(insp.installed_features)
    )
    clean_defaults = is_patched and not bool(caps.supports_patch_settings_transfer)
    dlg.clean_defaults_notice.setVisible(clean_defaults)
    apply_superseded_card_view(
        dlg,
        insp,
        None,
        target_base_bytes=dlg._target_base_bytes,  # noqa: SLF001
        target_base_sha256=dlg._target_base_sha256,  # noqa: SLF001
        target_base_hash_error=dlg._target_base_hash_error,  # noqa: SLF001
    )
    feature_labels = {f.feature_id: f.label for f in insp.features}
    dlg.feature_list.set_features(
        insp.features,
        preselect_installed=is_patched,
        supports_options=bool(caps.supports_feature_options),
    )
    dlg.budget_panel.set_inspection_windows(
        insp.flash_windows,
        insp.ram_windows,
        feature_labels=feature_labels,
    )
    return clean_defaults


def apply_plan_error_view(  # noqa: PLR0913
    dlg: RomBuilderDialog,
    insp: RomBuilderInspection | None,
    *,
    err_txt: str,
    target_base_bytes: bytes | None,
    target_base_sha256: str,
    target_base_hash_error: str,
) -> None:
    dlg.feature_list.apply_plan(None)
    if insp is not None:
        dlg.budget_panel.set_inspection_windows(
            insp.flash_windows,
            insp.ram_windows,
            feature_labels={f.feature_id: f.label for f in insp.features},
        )
        apply_superseded_card_view(
            dlg,
            insp,
            None,
            target_base_bytes=target_base_bytes,
            target_base_sha256=target_base_sha256,
            target_base_hash_error=target_base_hash_error,
            plan_error=err_txt,
        )
    else:
        dlg.budget_panel.clear()
    dlg.plan_summary_label.setVisible(False)
    dlg.write_constraints_banner.setVisible(False)
    dlg.diagnostics_label.set_content(err_txt, severity="error")
    dlg.diagnostics_label.setVisible(True)


def apply_plan_success_view(
    dlg: RomBuilderDialog,
    insp: RomBuilderInspection | None,
    plan_obj: RomBuilderPlan,
) -> None:
    """Apply a completed ``RomBuilderPlan`` to budget bars, feature list, and banners."""
    feature_labels = {f.feature_id: f.label for f in insp.features} if insp is not None else {}
    flash_ovf_detail, ram_ovf_detail = extract_budget_overflow_details(plan_obj)
    dlg.budget_panel.set_budgets(
        plan_obj.flash_budget,
        plan_obj.ram_budget,
        feature_labels=feature_labels,
        flash_overflow_detail=flash_ovf_detail,
        ram_overflow_detail=ram_ovf_detail,
    )
    dlg.feature_list.apply_plan(plan_obj)
    if insp is not None:
        apply_superseded_card_view(
            dlg,
            insp,
            plan_obj,
            target_base_bytes=dlg._target_base_bytes,  # noqa: SLF001
            target_base_sha256=dlg._target_base_sha256,  # noqa: SLF001
            target_base_hash_error=dlg._target_base_hash_error,  # noqa: SLF001
        )
    diag_txt, diag_sev = format_plan_diagnostics(plan_obj)
    if dlg.current_step == STEP_FEATURES:
        prereq_hint = format_step2_source_prereq_hint(dlg, insp, plan_obj)
        if prereq_hint:
            diag_txt = f"{diag_txt}\n{prereq_hint}" if diag_txt else prereq_hint
            if diag_sev in {"muted", "info"}:
                diag_sev = "warn"
    apply_plan_summary_view(
        dlg,
        summary_text=format_plan_summary(plan_obj, feature_labels, insp),
        write_constraints_text=format_plan_write_constraints(plan_obj),
        diagnostics_text=diag_txt,
        diagnostics_severity=diag_sev,
    )


def apply_plan_summary_view(
    dlg: RomBuilderDialog,
    *,
    summary_text: str,
    write_constraints_text: str,
    diagnostics_text: str,
    diagnostics_severity: CalloutSeverity,
) -> None:
    dlg.plan_summary_label.setText(summary_text)
    dlg.plan_summary_label.setVisible(True)
    if write_constraints_text:
        dlg.write_constraints_banner.set_content(write_constraints_text, severity="warn")
    dlg.write_constraints_banner.setVisible(bool(write_constraints_text))
    if diagnostics_text:
        dlg.diagnostics_label.set_content(diagnostics_text, severity=diagnostics_severity)
    dlg.diagnostics_label.setVisible(bool(diagnostics_text))


def populate_rom_builder_providers(dlg: RomBuilderDialog) -> None:
    """Populate the Step 1 ``Builder:`` selector from registered SDK 1.6 providers."""
    providers = dlg._registry.providers()  # noqa: SLF001
    with QSignalBlocker(dlg.builder_combo):
        dlg.builder_combo.clear()
        if not providers:
            dlg.builder_combo.addItem("No ROM builder plugins installed", "")
            dlg.builder_combo.setEnabled(False)
            return
        if len(providers) > 1:
            dlg.builder_combo.addItem("Auto (detect from ROM)", "")
        for prov in providers:
            label = prov.display_name or prov.provider_id
            dlg.builder_combo.addItem(label, prov.provider_id)
        dlg.builder_combo.setCurrentIndex(0)
        dlg.builder_combo.setEnabled(True)


def selected_rom_builder_provider_id(dlg: RomBuilderDialog) -> str | None:
    """Return explicitly selected provider ID, or ``None`` when in Auto mode."""
    raw: object = dlg.builder_combo.currentData()
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            return cleaned
    return None


def select_rom_builder_provider(dlg: RomBuilderDialog, provider_id: str | None) -> bool:
    """Select an explicit ``provider_id`` or ``None`` (Auto mode) in ``builder_combo``."""
    target = (provider_id or "").strip().lower()
    for idx in range(dlg.builder_combo.count()):
        data = str(dlg.builder_combo.itemData(idx) or "").strip().lower()
        if data == target:
            dlg.builder_combo.setCurrentIndex(idx)
            return True
    return False


def format_no_provider_match_detail(dlg: RomBuilderDialog) -> str:
    """Return clear unsupported-image explanation respecting explicit Builder selection."""
    selected_pid = selected_rom_builder_provider_id(dlg)
    providers = dlg._registry.providers()  # noqa: SLF001
    if selected_pid is not None:
        selected_label = dlg.builder_combo.currentText().strip() or selected_pid
        if len(providers) > 1:
            return (
                f"Selected builder plugin ({selected_label}) does not support this ROM image. "
                "Switch Builder to Auto (detect from ROM) or choose another plugin."
            )
        return f"Builder plugin ({selected_label}) does not support this ROM image."
    return "No installed Custom ROM Builder plugin supports this ROM image."


def sync_rom_builder_controls(  # noqa: PLR0913
    dlg: RomBuilderDialog,
    *,
    current_step: int,
    max_reachable_step: int,
    building: bool,
    has_result: bool,
    has_build_error: bool,
    can_advance_source: bool,
    can_edit: bool,
    can_build: bool,
    action_label: str,
    allow_use_in_flasher: bool,
) -> None:
    dlg.step_header.set_state(
        current_step,
        max_reachable=max_reachable_step,
        interactive=not building,
    )
    dlg.builder_combo.setEnabled((not building) and bool(dlg._registry.providers()))  # noqa: SLF001
    dlg.browse_source_btn.setEnabled(not building)
    set_button_accent(dlg.browse_source_btn, accent=(not dlg._source_bytes) and (not building))  # noqa: SLF001
    dlg.browse_target_base_btn.setEnabled(can_edit)
    dlg.superseded_confirm_check.setEnabled(can_edit)
    dlg.change_source_btn.setEnabled(not building)
    dlg.feature_list.set_interactive_enabled(enabled=can_edit)
    dlg.cancel_build_btn.setEnabled(building)

    dlg.back_btn.setVisible(current_step > STEP_SOURCE and not building)
    dlg.back_btn.setEnabled(not building)

    dlg.next_btn.setVisible(current_step == STEP_SOURCE)
    dlg.next_btn.setEnabled(can_advance_source and not building)

    dlg.build_btn.setText(action_label)
    dlg.build_btn.setVisible(current_step == STEP_FEATURES)
    dlg.build_btn.setEnabled(can_build)

    show_retry = current_step == STEP_OUTPUT and not building and not has_result and has_build_error
    dlg.retry_build_btn.setVisible(show_retry)
    dlg.retry_build_btn.setEnabled(show_retry and can_build)

    show_output_actions = current_step == STEP_OUTPUT and has_result and not building
    dlg.save_btn.setVisible(show_output_actions)
    dlg.save_btn.setEnabled(show_output_actions)
    dlg.open_in_editor_btn.setVisible(show_output_actions)
    dlg.open_in_editor_btn.setEnabled(show_output_actions)
    dlg.use_in_flasher_btn.setVisible(show_output_actions and allow_use_in_flasher)
    dlg.use_in_flasher_btn.setEnabled(show_output_actions and allow_use_in_flasher)


def build_rom_builder_dialog_ui(dlg: RomBuilderDialog, theme: ThemeTokens) -> None:
    dlg.setWindowTitle("Custom ROM Builder")
    dlg.setModal(True)
    dlg.setMinimumSize(scaled_px(ROM_BUILDER_MIN_WIDTH), scaled_px(ROM_BUILDER_MIN_HEIGHT))

    root = QVBoxLayout(dlg)
    root.setContentsMargins(16, 12, 16, 12)
    root.setSpacing(10)

    dlg.step_header = WizardStepHeader(
        (
            ("source", "Source ROM"),
            ("features", "Features & Budget"),
            ("output", "Build & Output"),
        ),
        theme=theme,
        parent=dlg,
    )
    dlg.step_header.step_clicked.connect(dlg.go_to_step)
    root.addWidget(dlg.step_header)

    dlg.step_stack = QStackedWidget(dlg)
    dlg.step_stack.addWidget(build_step_source_page(dlg, theme))
    dlg.step_stack.addWidget(build_step_features_page(dlg, theme))
    dlg.step_stack.addWidget(build_step_output_page(dlg, theme))
    dlg.step_stack.setCurrentIndex(STEP_SOURCE)
    root.addWidget(dlg.step_stack, 1)

    _build_footer(dlg, root)
    populate_rom_builder_providers(dlg)
    apply_dialog_card_theme(dlg, theme)
    attach_rom_builder_ui_ids(dlg)
    sync_rom_builder_geometry(dlg, recenter=False)
