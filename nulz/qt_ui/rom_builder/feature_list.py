"""Layout-aware feature list, dependency/conflict badges, fit hints, and option editors."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom_builder._feature_options import FeatureOptionsPanel, OptionScalar
from nulz.qt_ui.rom_builder._wizard_chrome import (
    CalloutBanner,
    PillBadge,
    checkbox_text_indent,
)
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz_studio_sdk.rom_builder import (
        RomBuilderFeatureFitHint,
        RomBuilderFeatureSpec,
        RomBuilderPlan,
    )

__all__ = ["FeatureListPanel", "FeatureOptionsPanel", "OptionScalar"]


def _format_est_cost(flash_bytes: int, ram_bytes: int) -> str:
    parts: list[str] = []
    if flash_bytes > 0:
        f_txt = f"{flash_bytes / 1024.0:.1f} KiB" if flash_bytes >= 2048 else f"{flash_bytes:,} B"
        parts.append(f"{f_txt} Flash")
    if ram_bytes > 0:
        parts.append(f"{ram_bytes:,} B RAM")
    return " \u00b7 ".join(parts)


def _format_fit_hint_detail(label: str, hint: RomBuilderFeatureFitHint) -> str:
    pieces: list[str] = []
    if hint.reason:
        pieces.append(hint.reason)
    if hint.fragmentation_blocked:
        pieces.append("Blocked by memory fragmentation (no single contiguous gap large enough).")
    if hint.overflow_flash_bytes > 0:
        pieces.append(f"Flash overflow: +{hint.overflow_flash_bytes:,} B")
    if hint.overflow_ram_bytes > 0:
        pieces.append(f"RAM overflow: +{hint.overflow_ram_bytes:,} B")
    if hint.required_flash_bytes > 0 or hint.required_ram_bytes > 0:
        req = _format_est_cost(hint.required_flash_bytes, hint.required_ram_bytes)
        pieces.append(f"Requires: {req}")
    if not pieces:
        pieces.append(f"{label} does not fit in the remaining Flash/RAM budget.")
    return " ".join(pieces)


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


def _is_trailing_category(cat: str, items: list[RomBuilderFeatureSpec]) -> bool:
    if cat.strip().lower() == "experimental":
        return True
    return bool(items) and all(not spec.hardware_verified for spec in items)


class _FeatureRowWidget(QFrame):
    """Single feature card with checkbox, badges, clickable fit hint, and option editor."""

    def __init__(  # noqa: PLR0913
        self,
        spec: RomBuilderFeatureSpec,
        *,
        theme: ThemeTokens,
        supports_options: bool,
        on_toggled: Callable[[str, bool], None],
        on_options_changed: Callable[[], None],
        on_options_pending_changed: Callable[[bool], None],
        on_fit_hint_clicked: Callable[[str], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.spec = spec
        self._theme = theme
        self._fit_detail_text = ""
        self.setObjectName(f"RomBuilderFeatureRow_{spec.feature_id}")

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(4)
        self._build_header_row(
            root, spec, on_toggled=on_toggled, on_fit_hint_clicked=on_fit_hint_clicked
        )
        self._build_detail_and_options(
            root,
            spec,
            supports_options=supports_options,
            on_options_changed=on_options_changed,
            on_options_pending_changed=on_options_pending_changed,
        )
        self.apply_theme(theme)

    def _build_header_row(
        self,
        root: QVBoxLayout,
        spec: RomBuilderFeatureSpec,
        *,
        on_toggled: Callable[[str, bool], None],
        on_fit_hint_clicked: Callable[[str], None],
    ) -> None:
        top = QHBoxLayout()
        top.setSpacing(6)
        self.checkbox = QCheckBox(spec.label, self)
        self.checkbox.setEnabled(spec.available)
        if not spec.available and spec.unavailable_reason:
            self.checkbox.setToolTip(spec.unavailable_reason)
        set_ui_id(self.checkbox, f"dialog.rom_builder.feature.{spec.feature_id}")
        self.checkbox.toggled.connect(lambda checked: on_toggled(spec.feature_id, checked))
        top.addWidget(self.checkbox)
        top.addStretch(1)

        cost_txt = _format_est_cost(spec.estimated_flash_bytes, spec.estimated_ram_bytes)
        self.cost_label = QLabel(cost_txt, self)
        self.cost_label.setProperty("role", "muted")
        self.cost_label.setVisible(bool(cost_txt))
        top.addWidget(self.cost_label)
        root.addLayout(top)

        self.badges_row_widget = QWidget(self)
        indent = checkbox_text_indent(self.checkbox)
        badges = QHBoxLayout(self.badges_row_widget)
        badges.setContentsMargins(indent, 0, 0, 0)
        badges.setSpacing(6)

        self.installed_badge = PillBadge(
            "Installed", variant="ok", theme=self._theme, parent=self.badges_row_widget
        )
        self.installed_badge.setVisible(spec.installed)
        badges.addWidget(self.installed_badge)

        self.dep_badge = PillBadge(
            "Auto-required", variant="neutral", theme=self._theme, parent=self.badges_row_widget
        )
        self.dep_badge.setVisible(False)
        badges.addWidget(self.dep_badge)

        self.hw_untested_badge = PillBadge(
            "HW Untested", variant="warn", theme=self._theme, parent=self.badges_row_widget
        )
        self.hw_untested_badge.setToolTip(
            "This feature has not yet been hardware-verified on this ROM layout."
        )
        self.hw_untested_badge.setVisible(not spec.hardware_verified)
        set_ui_id(
            self.hw_untested_badge,
            f"dialog.rom_builder.feature.{spec.feature_id}.hw_untested_badge",
        )
        badges.addWidget(self.hw_untested_badge)

        self.conflict_badge = PillBadge(
            "", variant="error", theme=self._theme, parent=self.badges_row_widget
        )
        self.conflict_badge.setVisible(False)
        set_ui_id(
            self.conflict_badge,
            f"dialog.rom_builder.feature.{spec.feature_id}.conflict_badge",
        )
        badges.addWidget(self.conflict_badge)

        self.fit_hint_btn = PillBadge(
            "Won't fit",
            variant="warn",
            clickable=True,
            theme=self._theme,
            parent=self.badges_row_widget,
        )
        self.fit_hint_btn.setVisible(False)
        set_ui_id(self.fit_hint_btn, f"dialog.rom_builder.feature.{spec.feature_id}.fit_hint")
        self.fit_hint_btn.clicked.connect(lambda: on_fit_hint_clicked(spec.feature_id))
        badges.addWidget(self.fit_hint_btn)
        badges.addStretch(1)
        root.addWidget(self.badges_row_widget)
        self.sync_badges_row_visibility()

    def _build_detail_and_options(
        self,
        root: QVBoxLayout,
        spec: RomBuilderFeatureSpec,
        *,
        supports_options: bool,
        on_options_changed: Callable[[], None],
        on_options_pending_changed: Callable[[bool], None],
    ) -> None:
        indent = checkbox_text_indent(self.checkbox)
        if spec.description or (not spec.available and spec.unavailable_reason):
            desc_parts = [p for p in (spec.description, spec.unavailable_reason) if p]
            self.desc_label: QLabel | None = QLabel(" \u2013 ".join(desc_parts), self)
            self.desc_label.setProperty("role", "muted")
            self.desc_label.setWordWrap(True)
            self.desc_label.setContentsMargins(indent, 0, 0, 0)
            root.addWidget(self.desc_label)
        else:
            self.desc_label = None

        self._fit_detail_wrap = QWidget(self)
        fit_wrap_lay = QVBoxLayout(self._fit_detail_wrap)
        fit_wrap_lay.setContentsMargins(indent, 6, 0, 0)
        fit_wrap_lay.setSpacing(0)
        self.fit_hint_detail = CalloutBanner(
            "warn", theme=self._theme, compact=True, parent=self._fit_detail_wrap
        )
        set_ui_id(
            self.fit_hint_detail,
            f"dialog.rom_builder.feature.{spec.feature_id}.fit_hint_detail",
        )
        fit_wrap_lay.addWidget(self.fit_hint_detail)
        self._fit_detail_wrap.setVisible(False)
        self.fit_hint_detail.setVisible(False)
        root.addWidget(self._fit_detail_wrap)

        self._options_wrap: QWidget | None = None
        self.options_panel: FeatureOptionsPanel | None = None
        if supports_options and spec.options:
            self._options_wrap = QWidget(self)
            opt_wrap_lay = QVBoxLayout(self._options_wrap)
            opt_wrap_lay.setContentsMargins(indent, 6, 0, 2)
            opt_wrap_lay.setSpacing(0)
            self.options_panel = FeatureOptionsPanel(
                spec.feature_id, spec.options, theme=self._theme, parent=self._options_wrap
            )
            self.options_panel.options_changed.connect(on_options_changed)
            self.options_panel.pending_changed.connect(on_options_pending_changed)
            opt_wrap_lay.addWidget(self.options_panel)
            self._options_wrap.setVisible(False)
            self.options_panel.setVisible(False)
            root.addWidget(self._options_wrap)

    def apply_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        for badge in (
            self.installed_badge,
            self.dep_badge,
            self.hw_untested_badge,
            self.conflict_badge,
            self.fit_hint_btn,
        ):
            badge.set_theme(theme)
        self.fit_hint_detail.apply_theme(theme)
        if self.options_panel is not None:
            self.options_panel.apply_theme(theme)

    def sync_badges_row_visibility(self) -> None:
        any_vis = any(
            not w.isHidden()
            for w in (
                self.installed_badge,
                self.dep_badge,
                self.hw_untested_badge,
                self.conflict_badge,
                self.fit_hint_btn,
            )
        )
        self.badges_row_widget.setVisible(any_vis)

    def set_options_visible(self, *, visible: bool, enabled: bool) -> None:
        if self.options_panel is None or self._options_wrap is None:
            return
        self._options_wrap.setVisible(visible)
        self.options_panel.setVisible(visible)
        self.options_panel.setEnabled(enabled)

    def set_fit_hint(self, hint: RomBuilderFeatureFitHint | None) -> None:
        if hint is None or hint.fits:
            self._fit_detail_text = ""
            self.fit_hint_btn.setVisible(False)
            self._fit_detail_wrap.setVisible(False)
            self.fit_hint_detail.setVisible(False)
            self.sync_badges_row_visibility()
            return
        detail = _format_fit_hint_detail(self.spec.label, hint)
        self._fit_detail_text = detail
        self.fit_hint_btn.setToolTip(detail)
        self.fit_hint_btn.setVisible(True)
        self.fit_hint_detail.set_content(detail, severity="warn")
        self.sync_badges_row_visibility()

    def toggle_fit_hint_detail(self) -> str:
        if not self._fit_detail_text:
            return ""
        show = self.fit_hint_detail.isHidden()
        self._fit_detail_wrap.setVisible(show)
        self.fit_hint_detail.setVisible(show)
        return self._fit_detail_text


class FeatureListPanel(QWidget):
    """Layout-aware feature list with auto-dependency resolution and conflict guards."""

    selection_changed = Signal()
    option_pending_changed = Signal(bool)
    fit_hint_clicked = Signal(str, str)

    def __init__(
        self,
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._specs: dict[str, RomBuilderFeatureSpec] = {}
        self._spec_order: list[str] = []
        self._rows: dict[str, _FeatureRowWidget] = {}
        self._user_selected: set[str] = set()
        self._auto_required: set[str] = set()
        self._plan_auto_deps: set[str] = set()
        self._interactive = True
        self._was_option_pending = False
        self.setObjectName("RomBuilderFeatureListPanel")
        set_ui_id(self, "dialog.rom_builder.feature_list")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self.empty_label = QLabel(
            "Select a supported .bin ROM image to browse available features.",
            self,
        )
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        root.addWidget(self.empty_label)

        self._rows_host = QWidget(self)
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(6)
        root.addWidget(self._rows_host)
        root.addStretch(1)

    def clear(self) -> None:
        self.cancel_pending_option_changes()
        self._specs.clear()
        self._spec_order.clear()
        self._rows.clear()
        self._user_selected.clear()
        self._auto_required.clear()
        self._plan_auto_deps.clear()
        _clear_vbox(self._rows_layout)
        self.empty_label.setVisible(True)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        for row in self._rows.values():
            row.apply_theme(theme)

    def set_interactive_enabled(self, *, enabled: bool) -> None:
        self._interactive = bool(enabled)
        self._sync_row_states()

    def set_features(
        self,
        features: tuple[RomBuilderFeatureSpec, ...],
        *,
        preselect_installed: bool = False,
        supports_options: bool = True,
    ) -> None:
        self.clear()
        if not features:
            return
        self.empty_label.setVisible(False)
        for spec in features:
            self._specs[spec.feature_id] = spec
            self._spec_order.append(spec.feature_id)

        groups: dict[str, list[RomBuilderFeatureSpec]] = {}
        for spec in features:
            cat = spec.category.strip()
            groups.setdefault(cat, []).append(spec)
        show_headers = any(bool(cat) for cat in groups)

        primary_cats = [
            (cat, items) for cat, items in groups.items() if not _is_trailing_category(cat, items)
        ]
        trailing_cats = [
            (cat, items) for cat, items in groups.items() if _is_trailing_category(cat, items)
        ]
        ordered_groups = [*primary_cats, *trailing_cats]

        for grp_idx, (cat, items) in enumerate(ordered_groups):
            if show_headers:
                hdr = QLabel(cat or "General", self._rows_host)
                hdr.setProperty("role", "muted")
                hdr.setContentsMargins(0, 8 if grp_idx > 0 else 0, 0, 2)
                f = hdr.font()
                f.setBold(True)
                hdr.setFont(f)
                self._rows_layout.addWidget(hdr)
            for spec in items:
                row = _FeatureRowWidget(
                    spec,
                    theme=self._theme,
                    supports_options=supports_options,
                    on_toggled=self._on_feature_toggled,
                    on_options_changed=self._on_options_changed,
                    on_options_pending_changed=self._on_options_pending_changed,
                    on_fit_hint_clicked=self._on_fit_hint_clicked,
                    parent=self._rows_host,
                )
                self._rows[spec.feature_id] = row
                self._rows_layout.addWidget(row)

        initial: list[str] = []
        if preselect_installed:
            initial = [s.feature_id for s in features if s.installed and s.available]
        else:
            initial = [s.feature_id for s in features if s.default_selected and s.available]
        for fid in initial:
            if not self._conflicts_with_selected(fid, self._effective_selected()):
                self._user_selected.add(fid)
                self._recompute_dependencies()
        self._recompute_dependencies()
        self._sync_row_states()

    def _conflicts_for(self, feature_id: str) -> set[str]:
        conflicts: set[str] = set()
        spec = self._specs.get(feature_id)
        if spec is not None:
            conflicts.update(spec.conflicts_with)
        for other_id, other in self._specs.items():
            if feature_id in other.conflicts_with:
                conflicts.add(other_id)
        return conflicts

    def _conflicts_with_selected(self, feature_id: str, selected: set[str]) -> list[str]:
        closure = {feature_id} | self._transitive_requires({feature_id})
        others = selected - closure
        if not others:
            return []
        conflict_ids: set[str] = set()
        for member in closure:
            conflict_ids.update(self._conflicts_for(member))
        return [fid for fid in self._spec_order if fid in others and fid in conflict_ids]

    def _transitive_requires(self, root_ids: set[str]) -> set[str]:
        resolved: set[str] = set()
        stack = list(root_ids)
        while stack:
            cur = stack.pop()
            spec = self._specs.get(cur)
            if spec is None:
                continue
            for req in spec.requires:
                req_spec = self._specs.get(req)
                if req_spec is None or not req_spec.available or req in resolved:
                    continue
                resolved.add(req)
                stack.append(req)
        return resolved - root_ids

    def _recompute_dependencies(self) -> None:
        self._auto_required = self._transitive_requires(self._user_selected)

    def _effective_selected(self) -> set[str]:
        return self._user_selected | self._auto_required

    def _dependents_of(self, target_id: str) -> set[str]:
        dependents: set[str] = set()
        changed = True
        needles = {target_id}
        while changed:
            changed = False
            for fid, spec in self._specs.items():
                if fid in dependents:
                    continue
                if any(req in needles for req in spec.requires):
                    dependents.add(fid)
                    needles.add(fid)
                    changed = True
        return dependents

    def _on_feature_toggled(self, feature_id: str, checked: bool) -> None:  # noqa: FBT001
        if checked:
            self._user_selected.add(feature_id)
        else:
            self._user_selected.discard(feature_id)
            for dep_owner in self._dependents_of(feature_id):
                self._user_selected.discard(dep_owner)
        self._recompute_dependencies()
        active = self._effective_selected() | self._plan_auto_deps
        for fid, row in self._rows.items():
            if fid not in active and row.options_panel is not None:
                row.options_panel.cancel_pending_changes(reset_emitted=True)
        self._sync_row_states()
        self.selection_changed.emit()

    def _on_options_changed(self) -> None:
        self.selection_changed.emit()

    def _on_options_pending_changed(self, _pending: bool) -> None:  # noqa: FBT001
        now = self.has_pending_option_changes()
        if now != self._was_option_pending:
            self._was_option_pending = now
            self.option_pending_changed.emit(now)

    def _on_fit_hint_clicked(self, feature_id: str) -> None:
        row = self._rows.get(feature_id)
        if row is None:
            return
        detail = row.toggle_fit_hint_detail()
        if detail:
            self.fit_hint_clicked.emit(feature_id, detail)

    def _sync_row_states(self) -> None:
        selected = self._effective_selected()
        active_with_plan = selected | self._plan_auto_deps
        for fid in self._spec_order:
            row = self._rows[fid]
            spec = row.spec
            is_sel = fid in selected
            is_plan_only_auto = (fid in self._plan_auto_deps) and (not is_sel)
            shown_checked = is_sel or is_plan_only_auto
            with QSignalBlocker(row.checkbox):
                row.checkbox.setChecked(shown_checked)

            conflicts = self._conflicts_with_selected(fid, active_with_plan - {fid})
            if conflicts:
                names = ", ".join(self._specs[c].label for c in conflicts if c in self._specs)
                row.conflict_badge.setText(f"Conflicts: {names}")
                row.conflict_badge.setToolTip(
                    f"Cannot be combined with currently selected feature(s): {names}."
                )
                row.conflict_badge.setVisible(True)
            else:
                row.conflict_badge.setVisible(False)

            is_auto = (fid in self._auto_required) or (fid in self._plan_auto_deps)
            if is_auto and shown_checked:
                requirers = [
                    self._specs[oid].label
                    for oid in self._spec_order
                    if oid in selected and fid in self._specs[oid].requires
                ]
                row.dep_badge.setText("Auto-required")
                row.dep_badge.setToolTip(
                    f"Automatically required by: {', '.join(requirers)}"
                    if requirers
                    else "Automatically enabled dependency."
                )
                row.dep_badge.setVisible(True)
            else:
                row.dep_badge.setVisible(False)

            can_toggle = (
                self._interactive
                and spec.available
                and (not is_plan_only_auto)
                and (is_sel or not conflicts)
            )
            row.checkbox.setEnabled(can_toggle)
            row.sync_badges_row_visibility()
            row.set_options_visible(
                visible=shown_checked,
                enabled=self._interactive and shown_checked,
            )

    def apply_plan(self, plan: RomBuilderPlan | None) -> None:
        self._plan_auto_deps = set(plan.auto_enabled_dependencies) if plan is not None else set()
        active_with_plan = self._effective_selected() | self._plan_auto_deps
        hints = plan.feature_fit_hints if plan is not None else {}
        for fid, row in self._rows.items():
            if row.options_panel is not None:
                if fid not in active_with_plan:
                    row.options_panel.cancel_pending_changes(reset_emitted=True)
                row.options_panel.apply_plan(plan)
            conflicts = self._conflicts_with_selected(fid, active_with_plan - {fid})
            if fid in active_with_plan or not row.spec.available or conflicts:
                row.set_fit_hint(None)
            else:
                row.set_fit_hint(hints.get(fid))
        self._sync_row_states()

    def has_pending_option_changes(self) -> bool:
        return any(
            row.options_panel is not None and row.options_panel.has_pending_changes()
            for row in self._rows.values()
        )

    def flush_pending_option_changes(self) -> None:
        selected = self._effective_selected() | self._plan_auto_deps
        for fid in self._spec_order:
            if fid not in selected:
                continue
            row = self._rows[fid]
            if row.options_panel is not None:
                row.options_panel.flush_pending_changes()

    def sync_emitted_option_states(self) -> None:
        selected = self._effective_selected() | self._plan_auto_deps
        for fid in self._spec_order:
            if fid not in selected:
                continue
            row = self._rows[fid]
            if row.options_panel is not None:
                row.options_panel.sync_emitted_states()

    def cancel_pending_option_changes(self) -> None:
        for row in self._rows.values():
            if row.options_panel is not None:
                row.options_panel.cancel_pending_changes()

    def selected_features(self) -> tuple[str, ...]:
        selected = self._effective_selected()
        return tuple(fid for fid in self._spec_order if fid in selected)

    def feature_options(self) -> dict[str, dict[str, OptionScalar]]:
        selected = self._effective_selected() | self._plan_auto_deps
        out: dict[str, dict[str, OptionScalar]] = {}
        for fid in self._spec_order:
            if fid not in selected:
                continue
            row = self._rows[fid]
            if row.options_panel is not None:
                vals = row.options_panel.values()
                if vals:
                    out[fid] = vals
        return out

    def set_feature_selected(self, feature_id: str, *, selected: bool) -> None:
        row = self._rows.get(feature_id)
        if row is None or not row.spec.available:
            return
        self._on_feature_toggled(feature_id, selected)

    def set_option_value(
        self,
        feature_id: str,
        option_id: str,
        value: OptionScalar | None,
    ) -> bool:
        row = self._rows.get(feature_id)
        if row is None or row.options_panel is None:
            return False
        return row.options_panel.set_value(option_id, value)

    def row_for_feature(self, feature_id: str) -> _FeatureRowWidget | None:
        return self._rows.get(feature_id)
