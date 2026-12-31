"""Settings persistence and user preference toggle helpers for controller."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nulz import settings as dashboard_settings
from nulz import units as dashboard_units
from nulz._controller_host import _ControllerHost
from nulz.controller_types import HERO_HISTORY_LIMIT
from nulz.inbox import Origin
from nulz.runtime import AsyncSettingsWriter

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class _ControllerSettingsMixin(_ControllerHost):
    """Settings persistence, plugin settings store, and user preference toggles."""

    def _bind_plugin_settings_store(self) -> None:
        def _get(plugin_id: str) -> dict[str, Any]:
            current = self.settings.plugin_settings.get(plugin_id, {})
            return dict(current)

        def _set(plugin_id: str, data: Mapping[str, Any]) -> None:
            merged = dict(self.settings.plugin_settings)
            merged[plugin_id] = dict(data)
            cleaned = dashboard_settings.normalize_plugin_settings(merged)
            self.store_settings(plugin_settings=cleaned)

        self.plugin_host.set_plugin_settings_store(_get, _set)

    def _ensure_settings_writer(self) -> AsyncSettingsWriter:
        if self._settings_writer is None:
            self._next_instance_id += 1
            origin = Origin("settings", self._next_instance_id)
            port = self.inbox.producer(origin)
            self._pending_resources.add(origin)
            self._settings_writer = AsyncSettingsWriter(port, clock=self.clock.monotonic)
        return self._settings_writer

    def _on_catalog_source_changed(self) -> None:
        """Hook overridden by ``_ControllerCatalogMixin`` to resync primary source."""

    def store_settings(self, **changes: Any) -> OSError | None:  # noqa: ANN401
        """Adopt changed settings and persist asynchronously when a file is configured."""
        if "update_channel" in changes:
            norm_ch = dashboard_settings.normalize_update_channel(changes["update_channel"])
            changes["update_channel"] = norm_ch
            if "update_channel_explicit" not in changes and norm_ch != self.settings.update_channel:
                changes["update_channel_explicit"] = True
        prev_unit_sys = getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        prev_ch_units = dict(getattr(self.settings, "channel_units", {}) or {})
        self.settings = replace(self.settings, **changes)
        new_unit_sys = getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        unit_sys_changed = new_unit_sys != prev_unit_sys
        units_changed = (
            unit_sys_changed
            or dict(getattr(self.settings, "channel_units", {}) or {}) != prev_ch_units
        )
        if unit_sys_changed:
            self._refresh_logger_xml_units()
        if units_changed:
            self.hero_history.clear()
            self.data_epoch += 1
        if "catalog_source" in changes:
            self._on_catalog_source_changed()
        if (
            "workspace" in changes
            or "plugin_settings" in changes
            or "catalog_source" in changes
            or units_changed
        ):
            self.sync_workspace_runtime(refresh_plugin_metadata=("plugin_settings" in changes))
        if self.settings_path is None:
            return None
        self._ensure_settings_writer().submit(self.settings_path, self.settings)
        return None

    def flush_settings(self, timeout: float = 2.0) -> bool:
        """Wait for any queued settings.json write to finish on disk."""
        writer = self._settings_writer
        if writer is None:
            return True
        return writer.wait_idle(timeout=timeout)

    def apply_hero_keys(self, keys: Sequence[str]) -> OSError | None:
        normalized = dashboard_settings.normalize_hero(keys, self.hero_catalog)
        error = self.store_settings(hero=normalized)
        self.hero_history = {
            key: self.hero_history.get(key, deque(maxlen=HERO_HISTORY_LIMIT)) for key in normalized
        }
        return error

    def toggle_theme(self) -> tuple[str, OSError | None]:
        name = "day" if self.settings.theme == "dark" else "dark"
        error = self.store_settings(theme=name)
        return name, error

    def set_unit_system(self, unit_system: str) -> OSError | None:
        """Switch global display unit system ('metric' | 'imperial') and refresh catalog."""
        norm = dashboard_units.normalize_unit_system(unit_system)
        if norm == self.settings.unit_system:
            return None
        return self.store_settings(unit_system=norm)

    def set_channel_unit(self, key: str, unit: str | None) -> OSError | None:
        """Override display unit for one channel (or clear when unit is None/empty)."""
        cleaned_key = str(key or "").strip()
        if not cleaned_key:
            return None
        updated = dict(self.settings.channel_units)
        cleaned_unit = str(unit or "").strip()
        if not cleaned_unit:
            if cleaned_key not in updated:
                return None
            del updated[cleaned_key]
        else:
            disp = dashboard_units.display_unit_label(cleaned_unit)
            if updated.get(cleaned_key) == disp:
                return None
            updated[cleaned_key] = disp
        return self.store_settings(channel_units=updated)

    def toggle_timer(self) -> OSError | None:
        return self.store_settings(timer=not self.settings.timer)

    def toggle_record_trc(self) -> tuple[bool, OSError | None]:
        enabled = not self.settings.record_trc
        error = self.store_settings(record_trc=enabled)
        writer = self.bus_recording.writer
        if writer is None or (writer.done.is_set() and writer.error is None):
            self._set_raw_record_status("TRC: idle" if enabled else "TRC: off")
        return enabled, error
