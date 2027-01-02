"""Step page builders for the three-step Custom ROM Builder wizard."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom_builder._wizard_chrome import CalloutBanner, ElidedContextLabel, KeyValueTable
from nulz.qt_ui.rom_builder.budget_widget import ResourceBudgetPanel
from nulz.qt_ui.rom_builder.feature_list import FeatureListPanel
from nulz.qt_ui.theme import ThemeTokens, scaled_px

if TYPE_CHECKING:
    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialog

STEP_SOURCE = 0
STEP_FEATURES = 1
STEP_OUTPUT = 2


class _ScrollContentWidget(QWidget):
    """Scroll-area child whose minimumSizeHint uses its actual width for wrapped labels."""

    def minimumSizeHint(self) -> QSize:
        lay = self.layout()
        w = self.width()
        if lay is not None and lay.hasHeightForWidth() and w > 0:
            h = max(lay.heightForWidth(w), lay.minimumHeightForWidth(w))
            return QSize(lay.minimumSize().width(), max(0, h))
        return super().minimumSizeHint()


def _make_scroll_area(
    child: QWidget,
    parent: QWidget,
    *,
    transparent_viewport: bool = False,
) -> QScrollArea:
    scroll = QScrollArea(parent)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    if transparent_viewport:
        vp = scroll.viewport()
        vp.setObjectName("RomBuilderTransparentViewport")
        child_name = child.objectName() or "RomBuilderTransparentScrollChild"
        child.setObjectName(child_name)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QWidget#RomBuilderTransparentViewport { background: transparent; }"
            f"QWidget#{child_name} {{ background: transparent; }}"
        )
    child.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    scroll.setWidget(child)
    return scroll


def _build_source_empty_state(dlg: RomBuilderDialog, parent: QWidget) -> QWidget:
    empty = QWidget(parent)
    empty.setObjectName("RomBuilderSourceEmptyState")
    lay = QVBoxLayout(empty)
    lay.setContentsMargins(40, 44, 40, 44)
    lay.setSpacing(6)

    dlg.source_empty_icon_label = QLabel(empty)
    dlg.source_empty_icon_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    lay.addWidget(dlg.source_empty_icon_label)

    title = QLabel("No ROM Image Selected", empty)
    tf = title.font()
    tf.setBold(True)
    title.setFont(tf)
    title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    lay.addWidget(title)

    hint = QLabel(
        "Browse for a clean stock .bin image, ECU readback, or supported custom ROM "
        "to inspect memory windows and available features.",
        empty,
    )
    hint.setProperty("role", "muted")
    hint.setWordWrap(True)
    hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    hint.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    lay.addWidget(hint)

    dlg.source_empty_state = empty
    return empty


def _build_source_card(dlg: RomBuilderDialog, parent: QWidget, theme: ThemeTokens) -> QFrame:
    card = QFrame(parent)
    card.setObjectName("RomBuilderSourceCard")
    card.setFrameShape(QFrame.Shape.NoFrame)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(10)

    form = QGridLayout()
    form.setContentsMargins(0, 0, 0, 0)
    form.setHorizontalSpacing(8)
    form.setVerticalSpacing(8)
    form.setColumnStretch(1, 1)

    builder_lbl = QLabel("Builder:", card)
    builder_lbl.setProperty("role", "muted")
    dlg.builder_combo = QComboBox(card)
    dlg.builder_combo.setMinimumHeight(scaled_px(24))
    dlg.builder_combo.currentIndexChanged.connect(dlg._on_builder_provider_changed)  # noqa: SLF001
    form.addWidget(builder_lbl, 0, 0)
    form.addWidget(dlg.builder_combo, 0, 1, 1, 2)

    src_lbl = QLabel("Source .bin:", card)
    src_lbl.setProperty("role", "muted")
    dlg.source_path_edit = QLineEdit(card)
    dlg.source_path_edit.setReadOnly(True)
    dlg.source_path_edit.setPlaceholderText("Path to .bin ROM image...")
    dlg.browse_source_btn = QPushButton("Browse .bin...", card)
    dlg.browse_source_btn.setAutoDefault(False)
    dlg.browse_source_btn.setDefault(False)
    dlg.browse_source_btn.clicked.connect(dlg.browse_source_image)
    form.addWidget(src_lbl, 1, 0)
    form.addWidget(dlg.source_path_edit, 1, 1)
    form.addWidget(dlg.browse_source_btn, 1, 2)
    lay.addLayout(form)

    dlg.source_summary_label = QLabel("No ROM image selected.", card)
    dlg.source_summary_label.setProperty("role", "muted")
    dlg.source_summary_label.setWordWrap(True)
    dlg.source_summary_label.setVisible(False)
    lay.addWidget(dlg.source_summary_label)

    dlg.source_details_divider = QFrame(card)
    dlg.source_details_divider.setFrameShape(QFrame.Shape.HLine)
    dlg.source_details_divider.setFixedHeight(1)
    dlg.source_details_divider.setVisible(True)
    lay.addWidget(dlg.source_details_divider)

    lay.addWidget(_build_source_empty_state(dlg, card))

    dlg.source_details_table = KeyValueTable(key_min_width=136, theme=theme, parent=card)
    dlg.source_details_table.setVisible(False)
    lay.addWidget(dlg.source_details_table)

    dlg.source_card = card
    return card


def _build_superseded_card(dlg: RomBuilderDialog, parent: QWidget, theme: ThemeTokens) -> QFrame:
    card = QFrame(parent)
    card.setObjectName("RomBuilderSupersededCard")
    card.setFrameShape(QFrame.Shape.NoFrame)
    sup_lay = QVBoxLayout(card)
    sup_lay.setContentsMargins(14, 12, 14, 12)
    sup_lay.setSpacing(10)

    hdr = QHBoxLayout()
    hdr.setSpacing(8)
    dlg.superseded_icon_label = QLabel(card)
    dlg.superseded_icon_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    dlg.superseded_title_label = QLabel("Superseded ROM Upgrade", card)
    sf = dlg.superseded_title_label.font()
    sf.setBold(True)
    dlg.superseded_title_label.setFont(sf)
    hdr.addWidget(dlg.superseded_icon_label)
    hdr.addWidget(dlg.superseded_title_label)
    hdr.addStretch(1)
    sup_lay.addLayout(hdr)

    dlg.superseded_detail_label = KeyValueTable(key_min_width=136, theme=theme, parent=card)
    sup_lay.addWidget(dlg.superseded_detail_label)

    dlg.target_base_container = QWidget(card)
    tb_lay = QVBoxLayout(dlg.target_base_container)
    tb_lay.setContentsMargins(0, 2, 0, 0)
    tb_lay.setSpacing(5)
    tb_row = QHBoxLayout()
    tb_row.setSpacing(8)
    tb_lbl = QLabel("Target Base .bin:", dlg.target_base_container)
    tb_lbl.setProperty("role", "muted")
    dlg.target_base_path_edit = QLineEdit(dlg.target_base_container)
    dlg.target_base_path_edit.setReadOnly(True)
    dlg.target_base_path_edit.setPlaceholderText(
        "Select verified target stock .bin image for superseded upgrade"
    )
    dlg.browse_target_base_btn = QPushButton("Browse Target Base...", dlg.target_base_container)
    dlg.browse_target_base_btn.setAutoDefault(False)
    dlg.browse_target_base_btn.setDefault(False)
    dlg.browse_target_base_btn.clicked.connect(dlg.browse_target_base_image)
    tb_row.addWidget(tb_lbl)
    tb_row.addWidget(dlg.target_base_path_edit, 1)
    tb_row.addWidget(dlg.browse_target_base_btn)
    tb_lay.addLayout(tb_row)

    dlg.target_base_status_label = QLabel("", dlg.target_base_container)
    dlg.target_base_status_label.setWordWrap(True)
    tb_lay.addWidget(dlg.target_base_status_label)
    dlg.target_base_container.setVisible(False)
    sup_lay.addWidget(dlg.target_base_container)

    dlg.superseded_confirm_check = QCheckBox(
        "I confirm this superseded ROM upgrade (source calibrations discarded, source "
        "bootloader preserved, Full Flash write required).",
        card,
    )
    dlg.superseded_confirm_check.toggled.connect(dlg._on_superseded_confirm_toggled)  # noqa: SLF001
    sup_lay.addWidget(dlg.superseded_confirm_check)
    card.setVisible(False)
    dlg.superseded_card = card
    return card


def build_step_source_page(dlg: RomBuilderDialog, theme: ThemeTokens) -> QWidget:
    page = QWidget(dlg)
    page.setObjectName("RomBuilderStepSource")
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    inner = _ScrollContentWidget(page)
    lay = QVBoxLayout(inner)
    lay.setContentsMargins(2, 4, 2, 6)
    lay.setSpacing(10)

    heading = QLabel("Select Source ROM Image", inner)
    hf = heading.font()
    hf.setBold(True)
    hf.setPointSizeF(hf.pointSizeF() + 1.0)
    heading.setFont(hf)
    lay.addWidget(heading)

    subtitle = QLabel(
        "Choose a clean on-disk .bin image (or ECU readback). "
        "Custom ROM Builder inspects layout windows and available features before building.",
        inner,
    )
    subtitle.setProperty("role", "muted")
    subtitle.setWordWrap(True)
    lay.addWidget(subtitle)

    lay.addWidget(_build_source_card(dlg, inner, theme))

    dlg.dirty_source_notice = CalloutBanner("warn", theme=theme, parent=inner)
    dlg.dirty_source_notice.setVisible(False)
    lay.addWidget(dlg.dirty_source_notice)

    dlg.unsupported_card = CalloutBanner(
        "error", title="Unsupported ROM Image", theme=theme, parent=inner
    )
    dlg.unsupported_card.setObjectName("RomBuilderUnsupportedCard")
    dlg.unsupported_title_label = dlg.unsupported_card.title_label
    dlg.unsupported_detail_label = dlg.unsupported_card.body_label
    dlg.unsupported_card.setVisible(False)
    lay.addWidget(dlg.unsupported_card)

    dlg.clean_defaults_notice = CalloutBanner(
        "info",
        title="Clean-Defaults Rebuild",
        body=(
            "Existing patch code is rolled back in memory to verified stock code before "
            "applying your new feature selection. Patch tables and options start from clean "
            "defaults."
        ),
        theme=theme,
        parent=inner,
    )
    dlg.clean_defaults_notice.setVisible(False)
    lay.addWidget(dlg.clean_defaults_notice)

    lay.addWidget(_build_superseded_card(dlg, inner, theme))
    lay.addStretch(1)

    dlg.source_page_content = inner
    outer.addWidget(_make_scroll_area(inner, page), 1)
    dlg.page_source = page
    return page


def _build_right_budget_pane(
    dlg: RomBuilderDialog, splitter: QSplitter, theme: ThemeTokens
) -> QWidget:
    right_frame = QWidget(splitter)
    right_frame.setObjectName("RomBuilderBudgetPane")
    right_lay = QVBoxLayout(right_frame)
    right_lay.setContentsMargins(6, 0, 0, 0)
    right_lay.setSpacing(8)

    right_inner = _ScrollContentWidget(right_frame)
    inner_lay = QVBoxLayout(right_inner)
    inner_lay.setContentsMargins(0, 0, 4, 0)
    inner_lay.setSpacing(8)

    dlg.budget_panel = ResourceBudgetPanel(theme=theme, parent=right_inner)
    inner_lay.addWidget(dlg.budget_panel)

    dlg.plan_summary_label = QLabel("", right_inner)
    dlg.plan_summary_label.setProperty("role", "muted")
    dlg.plan_summary_label.setWordWrap(True)
    dlg.plan_summary_label.setMinimumWidth(0)
    dlg.plan_summary_label.setVisible(False)
    inner_lay.addWidget(dlg.plan_summary_label)

    dlg.write_constraints_banner = CalloutBanner(
        "warn", theme=theme, compact=True, parent=right_inner
    )
    dlg.write_constraints_banner.setVisible(False)
    inner_lay.addWidget(dlg.write_constraints_banner)

    dlg.diagnostics_label = CalloutBanner("error", theme=theme, compact=True, parent=right_inner)
    dlg.diagnostics_label.setVisible(False)
    inner_lay.addWidget(dlg.diagnostics_label)
    inner_lay.addStretch(1)

    right_lay.addWidget(_make_scroll_area(right_inner, right_frame), 1)
    return right_frame


def _build_source_context_bar(dlg: RomBuilderDialog, parent: QWidget) -> QFrame:
    ctx_bar = QFrame(parent)
    ctx_bar.setObjectName("RomBuilderSourceContextBar")
    ctx_bar.setFrameShape(QFrame.Shape.NoFrame)
    ctx_lay = QHBoxLayout(ctx_bar)
    ctx_lay.setContentsMargins(10, 5, 10, 5)
    ctx_lay.setSpacing(8)
    ctx_prefix = QLabel("Source:", ctx_bar)
    ctx_prefix.setProperty("role", "muted")
    dlg.source_context_label = ElidedContextLabel("", ctx_bar)
    dlg.source_context_label.setProperty("role", "mono")
    dlg.change_source_btn = QPushButton("Change ROM...", ctx_bar)
    dlg.change_source_btn.setAutoDefault(False)
    dlg.change_source_btn.setDefault(False)
    dlg.change_source_btn.clicked.connect(lambda: dlg.go_to_step(STEP_SOURCE))
    ctx_lay.addWidget(ctx_prefix)
    ctx_lay.addWidget(dlg.source_context_label, 1)
    ctx_lay.addWidget(dlg.change_source_btn)
    dlg.source_context_bar = ctx_bar
    return ctx_bar


def build_step_features_page(dlg: RomBuilderDialog, theme: ThemeTokens) -> QWidget:
    page = QWidget(dlg)
    page.setObjectName("RomBuilderStepFeatures")
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(8)
    lay.addWidget(_build_source_context_bar(dlg, page))

    splitter = QSplitter(Qt.Orientation.Horizontal, page)
    splitter.setChildrenCollapsible(False)
    splitter.setHandleWidth(8)

    left_frame = QFrame(splitter)
    left_frame.setObjectName("RomBuilderFeaturesPane")
    left_frame.setFrameShape(QFrame.Shape.NoFrame)
    left_lay = QVBoxLayout(left_frame)
    left_lay.setContentsMargins(12, 10, 8, 10)
    left_lay.setSpacing(6)
    feat_hdr = QLabel("Features", left_frame)
    ff = feat_hdr.font()
    ff.setBold(True)
    feat_hdr.setFont(ff)
    left_lay.addWidget(feat_hdr)
    dlg.feature_list = FeatureListPanel(theme=theme, parent=left_frame)
    dlg.feature_list.selection_changed.connect(dlg._on_selection_changed)  # noqa: SLF001
    dlg.feature_list.option_pending_changed.connect(dlg._on_option_pending_changed)  # noqa: SLF001
    dlg.feature_list.fit_hint_clicked.connect(dlg._on_fit_hint_clicked)  # noqa: SLF001
    left_lay.addWidget(
        _make_scroll_area(dlg.feature_list, left_frame, transparent_viewport=True), 1
    )
    dlg.features_pane = left_frame

    right_frame = _build_right_budget_pane(dlg, splitter, theme)
    splitter.addWidget(left_frame)
    splitter.addWidget(right_frame)
    splitter.setStretchFactor(0, 10)
    splitter.setStretchFactor(1, 11)
    splitter.setSizes([scaled_px(460), scaled_px(490)])
    dlg.main_splitter = splitter
    lay.addWidget(splitter, 1)

    dlg.page_features = page
    return page


def _build_progress_card(dlg: RomBuilderDialog, parent: QWidget) -> QFrame:
    card = QFrame(parent)
    card.setObjectName("RomBuilderProgressCard")
    card.setFrameShape(QFrame.Shape.NoFrame)
    prog_col = QVBoxLayout(card)
    prog_col.setContentsMargins(16, 14, 16, 14)
    prog_col.setSpacing(8)
    dlg.progress_title_label = QLabel("Building Custom ROM...", card)
    pf = dlg.progress_title_label.font()
    pf.setBold(True)
    pf.setPointSizeF(pf.pointSizeF() + 1.0)
    dlg.progress_title_label.setFont(pf)
    prog_col.addWidget(dlg.progress_title_label)

    dlg.status_label = QLabel("", card)
    dlg.status_label.setProperty("role", "muted")
    prog_col.addWidget(dlg.status_label)

    prog_row = QHBoxLayout()
    prog_row.setSpacing(10)
    dlg.progress_bar = QProgressBar(card)
    dlg.progress_bar.setRange(0, 100)
    dlg.progress_bar.setValue(0)
    dlg.progress_bar.setTextVisible(True)
    dlg.progress_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dlg.cancel_build_btn = QPushButton("Cancel Build", card)
    dlg.cancel_build_btn.setAutoDefault(False)
    dlg.cancel_build_btn.setDefault(False)
    dlg.cancel_build_btn.setProperty("danger", "true")
    dlg.cancel_build_btn.clicked.connect(dlg.cancel_active_build)
    prog_row.addWidget(dlg.progress_bar, 1)
    prog_row.addWidget(dlg.cancel_build_btn)
    prog_col.addLayout(prog_row)
    card.setVisible(False)
    dlg.progress_row_widget = card
    return card


def _build_result_card(dlg: RomBuilderDialog, parent: QWidget) -> QFrame:
    panel = QFrame(parent)
    panel.setObjectName("RomBuilderResultPanel")
    panel.setFrameShape(QFrame.Shape.NoFrame)
    res_lay = QVBoxLayout(panel)
    res_lay.setContentsMargins(16, 14, 16, 14)
    res_lay.setSpacing(12)

    hero_row = QHBoxLayout()
    hero_row.setSpacing(12)
    dlg.result_icon_label = QLabel(panel)
    dlg.result_icon_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    hero_row.addWidget(dlg.result_icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

    hero_text = QVBoxLayout()
    hero_text.setContentsMargins(0, 0, 0, 0)
    hero_text.setSpacing(3)
    dlg.result_headline_label = QLabel("Custom ROM Built Successfully", panel)
    rf = dlg.result_headline_label.font()
    rf.setBold(True)
    rf.setPointSizeF(rf.pointSizeF() + 1.5)
    dlg.result_headline_label.setFont(rf)
    hero_text.addWidget(dlg.result_headline_label)

    dlg.result_summary_label = QLabel("", panel)
    dlg.result_summary_label.setProperty("role", "mono")
    dlg.result_summary_label.setWordWrap(True)
    hero_text.addWidget(dlg.result_summary_label)
    hero_row.addLayout(hero_text, 1)
    res_lay.addLayout(hero_row)

    save_row = QHBoxLayout()
    save_row.setSpacing(8)
    save_lbl = QLabel("Output .bin:", panel)
    save_lbl.setProperty("role", "muted")
    dlg.save_path_edit = QLineEdit(panel)
    dlg.save_path_edit.setPlaceholderText("Path where built .bin will be saved on disk")
    dlg.save_path_browse_btn = QPushButton("Browse...", panel)
    dlg.save_path_browse_btn.setAutoDefault(False)
    dlg.save_path_browse_btn.setDefault(False)
    dlg.save_path_browse_btn.clicked.connect(dlg.browse_save_path)
    save_row.addWidget(save_lbl)
    save_row.addWidget(dlg.save_path_edit, 1)
    save_row.addWidget(dlg.save_path_browse_btn)
    res_lay.addLayout(save_row)

    panel.setVisible(False)
    dlg.result_panel = panel
    return panel


def build_step_output_page(dlg: RomBuilderDialog, theme: ThemeTokens) -> QWidget:
    page = QWidget(dlg)
    page.setObjectName("RomBuilderStepOutput")
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    inner = _ScrollContentWidget(page)
    lay = QVBoxLayout(inner)
    lay.setContentsMargins(2, 6, 2, 8)
    lay.setSpacing(12)

    lay.addWidget(_build_progress_card(dlg, inner))

    dlg.build_error_banner = CalloutBanner("error", theme=theme, parent=inner)
    dlg.build_error_banner.setVisible(False)
    lay.addWidget(dlg.build_error_banner)

    lay.addWidget(_build_result_card(dlg, inner))

    dlg.post_build_notices_host = QWidget(inner)
    dlg.post_build_notices_host.setObjectName("RomBuilderPostBuildNotices")
    dlg.post_build_notices_layout = QVBoxLayout(dlg.post_build_notices_host)
    dlg.post_build_notices_layout.setContentsMargins(0, 0, 0, 0)
    dlg.post_build_notices_layout.setSpacing(8)
    dlg.post_build_notices_host.setVisible(False)
    dlg._post_build_banners = []  # noqa: SLF001
    lay.addWidget(dlg.post_build_notices_host)
    lay.addStretch(1)

    dlg.output_page_content = inner
    outer.addWidget(_make_scroll_area(inner, page), 1)
    dlg.page_output = page
    return page
