"""RomRaider ``logger.xml`` loading, clearing, autoload, and unit sync for controller."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from nulz import units as dashboard_units
from nulz._controller_host import _ControllerHost
from nulz.protocols import (
    LoggerXmlDefinition,
    RomRaiderLoggerXmlProvider,
)

if TYPE_CHECKING:
    from nulz.protocols import ProtocolParameter, ProtocolSession


class _ControllerLoggerXmlMixin(_ControllerHost):
    """Lifecycle management for universal RomRaider ``logger.xml`` definitions."""

    def _init_logger_xml_state(self) -> None:
        self._logger_xml_channel_defs: dict[str, ProtocolParameter] = {}
        self._logger_xml_def: LoggerXmlDefinition | None = None
        self._logger_xml_load_error: str = ""
        self._logger_xml_projection: tuple[str | None, str, str] = (
            None,
            "ssm",
            dashboard_units.DEFAULT_UNIT_SYSTEM,
        )

    @property
    def logger_xml_definition(self) -> LoggerXmlDefinition | None:
        return self._logger_xml_def

    @property
    def logger_xml_error(self) -> str:
        return self._logger_xml_load_error

    def _reconcile_ready_session_logger_def(
        self,
        session: ProtocolSession,
        channel_defs: tuple[ProtocolParameter, ...],
        *,
        uses_controller_logger_def: bool = True,
    ) -> tuple[ProtocolParameter, ...]:
        """Sync a newly ready protocol session if ``logger.xml`` changed while connecting."""
        if not uses_controller_logger_def:
            return channel_defs
        setter = getattr(session, "set_logger_def", None)
        if not callable(setter):
            return channel_defs
        if getattr(session, "logger_def", None) is self._logger_xml_def:
            return channel_defs
        setter(self._logger_xml_def)
        return tuple(session.channel_defs())

    def _sync_active_sessions_logger_def(
        self,
        defn: LoggerXmlDefinition | None,
    ) -> tuple[set[str], set[str]]:
        with self._protocol_sessions_lock:
            session_items = tuple((sid, entry[0]) for sid, entry in self._protocol_sessions.items())
        removed_keys: set[str] = set()
        removed_lps: set[str] = set()
        for sid, session in session_items:
            meta = self._protocol_session_meta.get(sid)
            if meta is not None and not meta.uses_controller_logger_def:
                continue
            setter = getattr(session, "set_logger_def", None)
            if not callable(setter):
                continue
            prev_keys = set(self._protocol_keys.get(sid, ()))
            prev_lps = set(self._protocol_logparams.get(sid, ()))
            if meta is not None:
                for ch in meta.channel_defs:
                    prev_keys.add(ch.key)
                    if ch.logparam is not None and ch.logparam:
                        prev_lps.add(ch.logparam)
            setter(defn)
            new_defs = tuple(session.channel_defs())
            new_keys = {ch.key for ch in new_defs}
            new_lps = {ch.logparam for ch in new_defs if ch.logparam is not None and ch.logparam}
            with self._protocol_sessions_lock:
                still_attached = sid in self._protocol_sessions
            if still_attached:
                self._protocol_keys[sid] = new_keys
                self._protocol_logparams[sid] = new_lps
                if meta is not None:
                    meta.channel_defs = new_defs
            removed_keys.update(prev_keys - new_keys)
            removed_lps.update(prev_lps - new_lps)
        return removed_keys, removed_lps

    def _reproject_logger_xml_channel_defs(self, unit_system: str) -> None:
        defn = self._logger_xml_def
        if defn is None:
            return
        ecu_id, protocol_prefix, _prev_unit = self._logger_xml_projection
        norm_unit = dashboard_units.normalize_unit_system(unit_system)
        params = defn.parameters_for_ecu(
            ecu_id=ecu_id,
            protocol_prefix=protocol_prefix,
            unit_system=norm_unit,
            allow_unfiltered=True,
        )
        self._logger_xml_projection = (ecu_id, protocol_prefix, norm_unit)
        self._logger_xml_channel_defs = {ch.key: ch for ch in params}

    def _can_reproject_offline_logger_xml(self) -> bool:
        if self._logger_xml_def is None:
            return False
        if self._has_active_initialized_protocol_session():
            return True
        proto_vals = self.model.protocol_values
        if not proto_vals:
            return True
        return all(k not in proto_vals for k in self._logger_xml_channel_defs)

    def _sync_offline_logger_xml_units_if_needed(self) -> bool:
        """Non-recursively align offline ``logger.xml`` defs with ``settings.unit_system``."""
        if self._logger_xml_def is None:
            return False
        target_unit = dashboard_units.normalize_unit_system(
            getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        )
        if self._logger_xml_projection[2] == target_unit:
            return False
        if not self._can_reproject_offline_logger_xml():
            return False
        self._reproject_logger_xml_channel_defs(target_unit)
        return True

    def load_logger_xml(
        self,
        source: str | Path | LoggerXmlDefinition,
        *,
        ecu_id: str | None = None,
        protocol_id: str = "SSM",
        protocol_prefix: str = "ssm",
        unit_system: str | None = None,
    ) -> LoggerXmlDefinition:
        """Load a RomRaider ``logger_*.xml`` definition and refresh catalog / live sessions."""
        if isinstance(source, LoggerXmlDefinition):
            defn = source
        else:
            defn = RomRaiderLoggerXmlProvider().load_file(source, protocol_id=protocol_id)
        prev_offline_keys = set(self._logger_xml_channel_defs.keys())
        prev_offline_lps = {
            ch.logparam
            for ch in self._logger_xml_channel_defs.values()
            if ch.logparam is not None and ch.logparam
        }
        eff_unit_system = dashboard_units.normalize_unit_system(
            unit_system
            if unit_system is not None
            else getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        )
        self._logger_xml_def = defn
        self._logger_xml_load_error = ""
        self._logger_xml_projection = (ecu_id, protocol_prefix, eff_unit_system)
        self._reproject_logger_xml_channel_defs(eff_unit_system)
        dropped_keys, dropped_lps = self._sync_active_sessions_logger_def(defn)
        new_offline_keys = set(self._logger_xml_channel_defs.keys())
        new_offline_lps = {
            ch.logparam
            for ch in self._logger_xml_channel_defs.values()
            if ch.logparam is not None and ch.logparam
        }
        dropped_keys |= prev_offline_keys - new_offline_keys
        dropped_lps |= prev_offline_lps - new_offline_lps
        if dropped_keys or dropped_lps:
            self._clear_stale_protocol_channels(
                dropped_keys,
                dropped_lps,
                allow_full_clear=False,
            )
        self._rebuild_protocol_channel_defs(sync_offline_units=False)
        self._rebuild_external_runtime()
        return defn

    def clear_logger_xml(self) -> bool:
        """Unload any loaded RomRaider ``logger.xml`` definition and refresh live/offline state."""
        had_state = (
            self._logger_xml_def is not None
            or bool(self._logger_xml_channel_defs)
            or bool(self._logger_xml_load_error)
        )
        removed_keys = set(self._logger_xml_channel_defs.keys())
        removed_lps = {
            ch.logparam
            for ch in self._logger_xml_channel_defs.values()
            if ch.logparam is not None and ch.logparam
        }
        self._logger_xml_def = None
        self._logger_xml_load_error = ""
        self._logger_xml_projection = (None, "ssm", dashboard_units.DEFAULT_UNIT_SYSTEM)
        self._logger_xml_channel_defs.clear()
        sess_removed_keys, sess_removed_lps = self._sync_active_sessions_logger_def(None)
        removed_keys |= sess_removed_keys
        removed_lps |= sess_removed_lps
        if removed_keys or removed_lps:
            self._clear_stale_protocol_channels(
                removed_keys,
                removed_lps,
                allow_full_clear=False,
            )
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        return had_state

    def _refresh_logger_xml_units(self) -> None:
        """Re-project offline ``logger.xml`` channels when unit system changes safely."""
        if not self._sync_offline_logger_xml_units_if_needed():
            return
        if not self._has_active_initialized_protocol_session():
            self._rebuild_protocol_channel_defs(sync_offline_units=False)

    def _autoload_configured_logger_xml(self) -> None:
        """Autoload persisted ``settings.logger_xml_path`` with graceful non-fatal error notice."""
        raw_path = str(getattr(self.settings, "logger_xml_path", "") or "").strip()
        if not raw_path:
            return
        path = Path(raw_path).expanduser()
        if not path.is_file():
            self._logger_xml_load_error = f"File not found: {path}"
            msg = f"RomRaider logger.xml not found: {path}"
            self.log.warning("configured %s", msg)
            self._emit_notice(kind="settings", severity="warning", detail=msg)
            return
        try:
            defn = self.load_logger_xml(path)
        except (OSError, ValueError) as exc:
            self._logger_xml_load_error = str(exc)
            msg = f"Failed to load RomRaider logger.xml ({path.name}): {exc}"
            self.log.warning("%s", msg)
            self._emit_notice(kind="settings", severity="warning", detail=msg)
            return
        self.log.info(
            "autoloaded RomRaider logger.xml from %s (%d params, %d extended, %d switches, "
            "%d DTCs)",
            path,
            len(defn.parameters),
            len(defn.ecu_params),
            len(defn.switches),
            len(defn.dtcodes),
        )
