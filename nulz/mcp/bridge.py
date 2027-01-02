"""WorkbenchBridge contract, CAN TX confirmation gate, and HeadlessWorkbenchBridge."""

from __future__ import annotations

import contextlib
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar

from nulz import settings as dashboard_settings
from nulz.mcp.bus_arbiter import CanTxGate
from nulz.mcp.bus_sessions import close_bus_sessions
from nulz.mcp.errors import BridgeClosedError, McpToolError
from nulz.rom.def_manager import DefinitionManager, DefinitionSourceEntry
from nulz.rom.defs import (
    RomDefinitionPack,
    default_definition_pack_path,
    load_definition_pack,
)
from nulz.rom.engine import RomSession
from nulz.rom.tracker import RomLiveTracker

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.controller import DashboardController
    from nulz.raw_bus import RawBusMonitor
    from nulz.rom.live_tuning import LiveTuningManagerProtocol
    from nulz.workspace import SessionPreset, Workspace

T = TypeVar("T")


# UDS / KWP / OEM programming services that may reset, unlock, or write ECU memory.
# Session-level TX ID auto-approval is permanently disabled whenever any of these
# service IDs appears in a proposed transmit batch.
DANGEROUS_UDS_SIDS: dict[int, str] = {
    0x11: "ECUReset",
    0x27: "SecurityAccess",
    0x2E: "WriteDataByIdentifier",
    0x34: "RequestDownload",
    0x36: "TransferData",
    0x37: "RequestTransferExit",
    0x3D: "WriteMemoryByAddress",
    0xA0: "OEM/Programming",
}


@dataclass(frozen=True)
class CanTxFrameSpec:
    """Validated CAN or non-CAN raw bus frame ready for confirmation and transmission."""

    can_id: int
    data: bytes
    is_extended_id: bool = False
    is_remote_frame: bool = False
    delay_ms: float = 0.0
    target_label: str = ""
    meta_label: str = ""

    def id_hex(self) -> str:
        if self.target_label:
            return self.target_label
        return f"0x{self.can_id:08X}" if self.is_extended_id else f"0x{self.can_id:03X}"

    def data_hex(self) -> str:
        return self.data.hex(" ").upper()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "can_id": self.id_hex(),
            "can_id_int": self.can_id,
            "data_hex": self.data_hex(),
            "dlc": len(self.data),
            "is_extended_id": self.is_extended_id,
            "is_remote_frame": self.is_remote_frame,
            "delay_ms": self.delay_ms,
        }
        if self.target_label:
            out["target_label"] = self.target_label
        if self.meta_label:
            out["meta_label"] = self.meta_label
        return out


def detect_dangerous_sids(
    frames: Sequence[CanTxFrameSpec],
) -> tuple[tuple[int, int, str], ...]:
    """Inspect CAN payloads for dangerous UDS/flashing service IDs.

    Checks ISO-TP Single Frame (PCI 0x0n -> byte[1]), ISO-TP First Frame
    (PCI 0x1n -> byte[2]), and raw byte[0] so non-ISO-TP frames cannot bypass.
    """
    hits: list[tuple[int, int, str]] = []
    seen: set[tuple[int, int]] = set()
    for frame in frames:
        if frame.is_remote_frame or not frame.data:
            continue
        data = frame.data
        candidates: list[int] = []
        pci_type = (data[0] >> 4) & 0x0F
        if pci_type == 0 and 1 <= (data[0] & 0x0F) <= 7 and len(data) >= 2:
            candidates.append(data[1])
        elif pci_type == 1 and len(data) >= 3:
            candidates.append(data[2])
        candidates.append(data[0])
        for sid in candidates:
            name = DANGEROUS_UDS_SIDS.get(sid)
            if name is not None and (frame.can_id, sid) not in seen:
                seen.add((frame.can_id, sid))
                hits.append((frame.can_id, sid, name))
    return tuple(hits)


@dataclass(frozen=True)
class CanTxConfirmationRequest:
    """Operator confirmation payload for CAN or non-CAN raw bus TX and link actions."""

    kind: Literal["send_frames", "control_connection"]
    action: str
    rationale: str
    interface: str
    bitrate: int
    ack_mode: bool
    frames: tuple[CanTxFrameSpec, ...] = ()
    tx_ids: tuple[int, ...] = ()
    dangerous_sids: tuple[tuple[int, int, str], ...] = ()
    allow_session_grant: bool = True
    source_generation: int | None = None
    bus_type: str = "can"
    protocol: str = ""
    bus_details: tuple[tuple[str, str], ...] = ()

    @property
    def is_can(self) -> bool:
        return (self.bus_type or "can").strip().lower() == "can"

    def bus_label(self) -> str:
        norm = (self.bus_type or "can").strip().lower()
        if norm == "can":
            return "CAN"
        if norm == "kline":
            return "K-Line"
        if norm == "lin":
            return "LIN"
        return norm.upper() or "Bus"

    def header_title(self) -> str:
        return f"Confirm Bus Transmit: {self.action}"

    def meta_summary(self) -> str:
        if self.is_can:
            mode_str = "active/ACK" if self.ack_mode else "listen-only"
            return f"CAN · {self.interface} · {self.bitrate} bit/s · {mode_str}"
        mode_str = "active TX" if self.ack_mode else "passive"
        parts = [self.bus_label(), self.interface]
        if self.bitrate > 0:
            parts.append(f"{self.bitrate} baud")
        parts.append(mode_str)
        return " · ".join(parts)

    def details_summary(self) -> str:
        from nulz.mcp.bus_arbiter import format_bus_details_summary  # noqa: PLC0415

        return format_bus_details_summary(self)

    def session_grant_label(self) -> str:
        return "Allow TX ID(s) in Session" if self.is_can else "Allow Target(s) in Session"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind,
            "action": self.action,
            "rationale": self.rationale,
            "interface": self.interface,
            "bitrate": self.bitrate,
            "ack_mode": self.ack_mode,
            "frames": [frame.to_dict() for frame in self.frames],
            "tx_ids": [f"0x{cid:X}" for cid in self.tx_ids],
            "dangerous_sids": [
                {"can_id": f"0x{cid:X}", "sid": f"0x{sid:02X}", "service": name}
                for cid, sid, name in self.dangerous_sids
            ],
            "allow_session_grant": self.allow_session_grant,
            "source_generation": self.source_generation,
            "bus_type": self.bus_type,
        }
        if self.protocol:
            out["protocol"] = self.protocol
        if self.bus_details:
            out["bus_details"] = [[k, v] for k, v in self.bus_details]
        return out


@dataclass(frozen=True)
class CanTxApprovalDecision:
    """Result of an operator CAN TX confirmation prompt."""

    decision: Literal["deny", "approve_once", "approve_session_ids"] = "deny"
    note: str = ""


@dataclass(frozen=True)
class RomEditConfirmationRequest:
    """Optional confirmation payload when ``agent.rom_edit_policy == 'confirm'``."""

    table_id: str
    table_name: str
    op: str
    rationale: str
    changed_cells: int
    preview: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class UiFocusSnapshot:
    """Live operator UI focus and selection visible to both embedded and external MCP agents."""

    active_tab_id: str | None = None
    active_tab_name: str | None = None
    focused_widget_id: str | None = None
    focused_widget_type: str | None = None
    active_rom_table_id: str | None = None
    selected_rom_cells: tuple[tuple[int, int], ...] = ()
    visible_docks: tuple[str, ...] = ()
    theme: str = "dark"
    rom_compare_view: str = "current"
    health_footer_expanded: bool = False
    fps_overlay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_tab_id": self.active_tab_id,
            "active_tab_name": self.active_tab_name,
            "focused_widget_id": self.focused_widget_id,
            "focused_widget_type": self.focused_widget_type,
            "active_rom_table_id": self.active_rom_table_id,
            "selected_rom_cells": [list(cell) for cell in self.selected_rom_cells],
            "visible_docks": list(self.visible_docks),
            "theme": self.theme,
            "rom_compare_view": self.rom_compare_view,
            "health_footer_expanded": self.health_footer_expanded,
            "fps_overlay": self.fps_overlay,
        }


class WorkbenchBridge(Protocol):
    """Thread-safe bridge from background MCP threads onto the workbench owner."""

    def invoke(self, fn: Callable[[], T], *, timeout_s: float = 15.0) -> T:
        """Execute ``fn`` on the workbench owner thread and return its result."""
        ...

    def controller(self) -> DashboardController: ...

    def workspace(self) -> Workspace: ...

    def rom_session(self) -> RomSession | None: ...

    def rom_tracker(self) -> RomLiveTracker | None: ...

    def live_tuning_manager(self) -> LiveTuningManagerProtocol | None: ...

    def raw_bus_monitor(self) -> RawBusMonitor: ...

    def ui_focus(self) -> UiFocusSnapshot: ...

    def can_tx_gate(self) -> CanTxGate: ...

    def is_flashing_active(self) -> bool: ...

    def is_service_action_active(self) -> bool: ...

    def confirm_can_tx(self, request: CanTxConfirmationRequest) -> CanTxApprovalDecision: ...

    def confirm_rom_edit(self, request: RomEditConfirmationRequest) -> bool: ...

    def commit_workspace(self, workspace: Workspace, *, notice: str | None = None) -> None: ...

    def apply_preset(self, preset: SessionPreset) -> None: ...

    def store_settings(self, **changes: object) -> None: ...

    def load_definition_pack(self, path: Path) -> RomDefinitionPack: ...

    def open_rom(self, rom_path: Path, *, defs_path: Path | None = None) -> RomSession: ...

    def load_compare_rom(self, path: Path) -> list[str]: ...

    def clear_compare_rom(self) -> None: ...

    def notify_rom_edited(
        self,
        *,
        summary: str = "",
        table_id: str | None = None,
        cells: Sequence[tuple[int, int]] = (),
        can_undo: bool = False,
    ) -> None: ...

    def notify_rom_exported(self, path: Path, *, summary: str = "") -> None: ...

    def open_rom_table_widget(
        self,
        table_id: str,
        *,
        select_cells: Sequence[tuple[int, int]] = (),
        force_new: bool = False,
    ) -> str | None: ...

    def set_rom_compare_view(self, mode: str) -> None: ...

    def focus_widget(self, widget_id: str) -> bool: ...

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:  # noqa: FBT001
        ...

    def set_ui_flags(
        self,
        *,
        theme: str | None = None,
        health_footer_expanded: bool | None = None,
        fps_overlay: bool | None = None,
    ) -> None: ...

    def capture_image(
        self,
        target: str,
        *,
        widget_id: str | None = None,
        dock_id: str | None = None,
        max_edge: int = 1600,
    ) -> tuple[bytes, int, int]: ...

    def artifacts_dir(self) -> Path: ...

    def sync_source_mode(  # noqa: PLR0913
        self,
        *,
        channel: str | None = None,
        can_id: int | None = None,
        ack: bool | None = None,
        demo: bool | None = None,
        provider_id: str | None = None,
        interface: str | None = None,
        bitrate: int | None = None,
        transport_options: Mapping[str, object] | None = None,
        connect_mode: str | None = None,
        connect_target_id: str | None = None,
    ) -> None: ...


def bus_exclusive_block_reason(bridge: WorkbenchBridge) -> str | None:
    """Return a block reason when ECU flashing or a service function owns the CAN bus."""
    if bridge.is_flashing_active():
        return "Blocked while ECU flashing is active."
    svc_fn = getattr(bridge, "is_service_action_active", None)
    if callable(svc_fn) and svc_fn():
        return "Blocked while a service function is active."
    ctrl = bridge.controller()
    if getattr(ctrl, "bus_exclusive_active", False):
        return "Blocked while an exclusive bus operation is active."
    return None


class HeadlessWorkbenchBridge:
    """Direct synchronous WorkbenchBridge for toolkit-free unit and integration tests."""

    def __init__(  # noqa: PLR0913
        self,
        controller: DashboardController,
        *,
        workspace: Workspace | None = None,
        rom_session: RomSession | None = None,
        rom_tracker: RomLiveTracker | None = None,
        live_tuning: LiveTuningManagerProtocol | None = None,
        rom_pack: RomDefinitionPack | None = None,
        ui_focus: UiFocusSnapshot | None = None,
        can_tx_confirmer: Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None = None,
        rom_edit_confirmer: Callable[[RomEditConfirmationRequest], bool] | None = None,
        image_capturer: (
            Callable[[str, str | None, str | None, int], tuple[bytes, int, int]] | None
        ) = None,
        artifacts_dir: Path | None = None,
    ) -> None:
        self._controller = controller
        self._workspace = workspace
        self._rom_pack = rom_pack
        self._rom_session = rom_session
        self._rom_tracker = rom_tracker
        self._live_tuning = live_tuning
        self._ui_focus = ui_focus or UiFocusSnapshot(theme=controller.settings.theme)
        self._can_tx_gate = CanTxGate()
        self._source_stop_cb = self._on_source_stop
        if hasattr(controller, "add_source_stop_listener"):
            controller.add_source_stop_listener(self._source_stop_cb)
        self._can_tx_confirmer = can_tx_confirmer
        self._session_can_tx_confirmer: (
            Callable[[str, CanTxConfirmationRequest], CanTxApprovalDecision | None] | None
        ) = None
        self._rom_edit_confirmer = rom_edit_confirmer
        self._image_capturer = image_capturer
        self._artifacts_dir = Path(artifacts_dir) if artifacts_dir is not None else None
        self._temp_artifacts: tempfile.TemporaryDirectory[str] | None = None
        self._closed = False
        self._flashing_active = False
        self._service_action_active = False
        self.rom_edit_notifications: list[dict[str, Any]] = []
        self.notices: list[str] = []

    def set_rom_session(self, session: RomSession | None) -> None:
        self._rom_session = session
        if self._rom_tracker is not None:
            self._rom_tracker.set_session(session)

    def set_rom_tracker(self, tracker: RomLiveTracker | None) -> None:
        self._rom_tracker = tracker

    def set_live_tuning_manager(self, manager: LiveTuningManagerProtocol | None) -> None:
        self._live_tuning = manager

    def set_workspace(self, workspace: Workspace) -> None:
        self._workspace = workspace

    def set_ui_focus(self, focus: UiFocusSnapshot) -> None:
        self._ui_focus = focus

    def set_can_tx_confirmer(
        self,
        confirmer: Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None,
    ) -> None:
        self._can_tx_confirmer = confirmer

    def set_session_can_tx_confirmer(
        self,
        confirmer: Callable[[str, CanTxConfirmationRequest], CanTxApprovalDecision | None] | None,
    ) -> None:
        self._session_can_tx_confirmer = confirmer

    def confirm_can_tx_for_session(
        self,
        session_id: str,
        request: CanTxConfirmationRequest,
    ) -> CanTxApprovalDecision | None:
        if self.is_flashing_active():
            return CanTxApprovalDecision("deny", "Blocked while ECU flashing is active.")
        if self.is_service_action_active():
            return CanTxApprovalDecision("deny", "Blocked while a service function is active.")
        if self._session_can_tx_confirmer is None:
            return None
        return self._session_can_tx_confirmer(session_id, request)

    def set_rom_edit_confirmer(
        self,
        confirmer: Callable[[RomEditConfirmationRequest], bool] | None,
    ) -> None:
        self._rom_edit_confirmer = confirmer

    def _on_source_stop(self) -> None:
        self._can_tx_gate.revoke_session_grants(bus_type="can")
        if self._controller.closing:
            self._can_tx_gate.revoke_session_grants()
            close_bus_sessions(self)

    def set_flashing_active(self, active: bool) -> None:  # noqa: FBT001
        self._flashing_active = bool(active)
        if self._flashing_active:
            close_bus_sessions(self)

    def is_flashing_active(self) -> bool:
        return bool(self._flashing_active)

    def set_service_action_active(self, active: bool) -> None:  # noqa: FBT001
        self._service_action_active = bool(active)
        if self._service_action_active:
            self._can_tx_gate.revoke_session_grants()
            close_bus_sessions(self)

    def is_service_action_active(self) -> bool:
        return bool(self._service_action_active)

    def close(self) -> None:
        self._closed = True
        close_bus_sessions(self)
        if hasattr(self._controller, "remove_source_stop_listener"):
            self._controller.remove_source_stop_listener(self._source_stop_cb)
        if self._temp_artifacts is not None:
            with contextlib.suppress(OSError):
                self._temp_artifacts.cleanup()
            self._temp_artifacts = None

    def invoke(self, fn: Callable[[], T], *, timeout_s: float = 15.0) -> T:
        del timeout_s
        if self._closed or self._controller.closing:
            raise BridgeClosedError("Dashboard bridge is closed.")
        return fn()

    def controller(self) -> DashboardController:
        return self._controller

    def workspace(self) -> Workspace:
        if self._workspace is not None:
            return self._workspace
        return dashboard_settings.effective_workspace(self._controller.settings)

    def rom_session(self) -> RomSession | None:
        return self._rom_session

    def rom_tracker(self) -> RomLiveTracker | None:
        return self._rom_tracker

    def live_tuning_manager(self) -> LiveTuningManagerProtocol | None:
        return self._live_tuning

    def raw_bus_monitor(self) -> RawBusMonitor:
        return self._controller.raw_bus_monitor

    def can_tx_gate(self) -> CanTxGate:
        return self._can_tx_gate

    def confirm_can_tx(self, request: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        if self.is_flashing_active():
            return CanTxApprovalDecision("deny", "Blocked while ECU flashing is active.")
        if self.is_service_action_active():
            return CanTxApprovalDecision("deny", "Blocked while a service function is active.")
        if self._can_tx_confirmer is None:
            return CanTxApprovalDecision(
                decision="deny",
                note="No operator confirmer configured in headless mode.",
            )
        return self._can_tx_confirmer(request)

    def confirm_rom_edit(self, request: RomEditConfirmationRequest) -> bool:
        if self._rom_edit_confirmer is None:
            return False
        return bool(self._rom_edit_confirmer(request))

    def ui_focus(self) -> UiFocusSnapshot:
        focus = self._ui_focus
        ws = self.workspace()
        active_tab = ws.active_tab
        return UiFocusSnapshot(
            active_tab_id=(active_tab.id if active_tab is not None else focus.active_tab_id),
            active_tab_name=(active_tab.name if active_tab is not None else focus.active_tab_name),
            focused_widget_id=focus.focused_widget_id,
            focused_widget_type=focus.focused_widget_type,
            active_rom_table_id=focus.active_rom_table_id,
            selected_rom_cells=focus.selected_rom_cells,
            visible_docks=focus.visible_docks,
            theme=self._controller.settings.theme,
            rom_compare_view=focus.rom_compare_view,
            health_footer_expanded=focus.health_footer_expanded,
            fps_overlay=bool(self._controller.settings.show_fps_overlay),
        )

    def commit_workspace(self, workspace: Workspace, *, notice: str | None = None) -> None:
        self._workspace = workspace
        self._controller.store_settings(workspace=workspace)
        if notice is not None and notice:
            self.notices.append(notice)

    def apply_preset(self, preset: SessionPreset) -> None:
        self._controller.apply_catalog_source_for_preset(preset)
        self._workspace = preset.workspace
        self._controller.store_settings(
            workspace=preset.workspace,
            active_preset_id=preset.id,
            active_preset_name=preset.name,
        )
        self._controller.apply_preset_demo_source(preset.id)
        self.notices.append(f"Loaded session \u00b7 {preset.name}")

    def store_settings(self, **changes: object) -> None:
        self._controller.store_settings(**changes)

    def load_definition_pack(self, path: Path) -> RomDefinitionPack:
        self._rom_pack = load_definition_pack(Path(path).resolve())
        return self._rom_pack

    def _ensure_rom_pack(self, defs_path: Path | None) -> RomDefinitionPack:
        if defs_path is not None:
            return self.load_definition_pack(defs_path)
        if self._rom_pack is not None:
            return self._rom_pack
        candidates: list[Path] = []
        default_pack = default_definition_pack_path()
        if default_pack is not None:
            candidates.append(default_pack)
        host = getattr(self._controller, "plugin_host", None)
        bundled_fn = getattr(host, "bundled_rom_definition_paths", None)
        if callable(bundled_fn):
            for p in bundled_fn():
                if p not in candidates:
                    candidates.append(p)
        if not candidates:
            raise McpToolError("No ROM definition pack loaded; pass defs_path.")
        if len(candidates) == 1:
            return self.load_definition_pack(candidates[0])
        dm = DefinitionManager(
            [DefinitionSourceEntry(path=str(p), enabled=True) for p in candidates],
            registry=host.rom_formats if host is not None else None,
            checksum_registry=getattr(host, "checksums", None),
        )
        pack, _statuses = dm.load_all()
        if not pack.roms:
            raise McpToolError("No ROM definition pack loaded; pass defs_path.")
        self._rom_pack = pack
        return pack

    def open_rom(self, rom_path: Path, *, defs_path: Path | None = None) -> RomSession:
        pack = self._ensure_rom_pack(defs_path)
        host = getattr(self._controller, "plugin_host", None)
        session = RomSession.open_image(
            Path(rom_path).resolve(),
            pack,
            checksum_registry=getattr(host, "checksums", None),
            resolver_registry=getattr(host, "rom_image_resolvers", None),
            overlay_registry=getattr(host, "rom_overlay_providers", None),
        )
        self._rom_session = session
        if self._rom_tracker is None:
            self._rom_tracker = RomLiveTracker(session)
        else:
            self._rom_tracker.set_session(session)
        return session

    def load_compare_rom(self, path: Path) -> list[str]:
        if self._rom_session is None:
            raise McpToolError("Open a primary ROM before loading a compare ROM.")
        host = getattr(self._controller, "plugin_host", None)
        return self._rom_session.load_compare(
            Path(path).resolve(),
            pack=self._rom_pack,
            checksum_registry=getattr(host, "checksums", None),
            resolver_registry=getattr(host, "rom_image_resolvers", None),
            overlay_registry=getattr(host, "rom_overlay_providers", None),
        )

    def clear_compare_rom(self) -> None:
        if self._rom_session is not None:
            self._rom_session.clear_compare()
        self._ui_focus = replace(self._ui_focus, rom_compare_view="current")

    def notify_rom_edited(
        self,
        *,
        summary: str = "",
        table_id: str | None = None,
        cells: Sequence[tuple[int, int]] = (),
        can_undo: bool = False,
    ) -> None:
        self.rom_edit_notifications.append(
            {
                "summary": summary,
                "table_id": table_id,
                "cells": [list(c) for c in cells],
                "can_undo": bool(can_undo),
            }
        )
        if table_id is not None and table_id:
            self._ui_focus = replace(
                self._ui_focus,
                active_rom_table_id=table_id,
                selected_rom_cells=tuple((int(r), int(c)) for r, c in cells)
                if cells
                else self._ui_focus.selected_rom_cells,
            )

    def notify_rom_exported(self, path: Path, *, summary: str = "") -> None:
        self.rom_edit_notifications.append(
            {
                "summary": summary or f"Exported ROM · {path.name}",
                "exported_path": str(path),
            }
        )

    def open_rom_table_widget(
        self,
        table_id: str,
        *,
        select_cells: Sequence[tuple[int, int]] = (),
        force_new: bool = False,
    ) -> str | None:
        del force_new
        if self._rom_session is None:
            raise McpToolError("No ROM session is currently loaded.")
        tbl = self._rom_session.table(table_id)
        if self._rom_tracker is not None and (tbl.is_3d or tbl.is_2d):
            self._rom_tracker.watch_table(table_id)
        self._ui_focus = replace(
            self._ui_focus,
            active_rom_table_id=table_id,
            selected_rom_cells=tuple((int(r), int(c)) for r, c in select_cells),
        )
        return None

    def set_rom_compare_view(self, mode: str) -> None:
        if mode not in ("current", "compare", "delta", "pct_diff"):
            raise McpToolError(f"Unsupported ROM compare view: {mode!r}")
        self._ui_focus = replace(self._ui_focus, rom_compare_view=mode)

    def focus_widget(self, widget_id: str) -> bool:
        ws = self.workspace()
        for tab in ws.tabs:
            for w in tab.widgets:
                if w.id == widget_id:
                    if ws.active_tab_id != tab.id:
                        self.commit_workspace(replace(ws, active_tab_id=tab.id))
                    self._ui_focus = replace(
                        self._ui_focus,
                        active_tab_id=tab.id,
                        active_tab_name=tab.name,
                        focused_widget_id=w.id,
                        focused_widget_type=w.type,
                    )
                    return True
        return False

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:  # noqa: FBT001
        current = list(self._ui_focus.visible_docks)
        if visible and dock_id not in current:
            current.append(dock_id)
        elif not visible and dock_id in current:
            current.remove(dock_id)
        self._ui_focus = replace(self._ui_focus, visible_docks=tuple(current))
        return True

    def set_ui_flags(
        self,
        *,
        theme: str | None = None,
        health_footer_expanded: bool | None = None,
        fps_overlay: bool | None = None,
    ) -> None:
        updates: dict[str, object] = {}
        if theme is not None:
            updates["theme"] = dashboard_settings.normalize_theme(theme)
        if fps_overlay is not None:
            updates["show_fps_overlay"] = bool(fps_overlay)
        if updates:
            self._controller.store_settings(**updates)
        if health_footer_expanded is not None:
            self._ui_focus = replace(
                self._ui_focus,
                health_footer_expanded=bool(health_footer_expanded),
            )

    def capture_image(
        self,
        target: str,
        *,
        widget_id: str | None = None,
        dock_id: str | None = None,
        max_edge: int = 1600,
    ) -> tuple[bytes, int, int]:
        if self._image_capturer is not None:
            return self._image_capturer(target, widget_id, dock_id, max_edge)
        raise McpToolError("capture_workbench_image requires an active Qt UI window.")

    def artifacts_dir(self) -> Path:
        if self._artifacts_dir is None:
            self._temp_artifacts = tempfile.TemporaryDirectory(prefix="nulz-mcp-artifacts-")
            self._artifacts_dir = Path(self._temp_artifacts.name)
        self._artifacts_dir.mkdir(parents=True, exist_ok=True)
        return self._artifacts_dir

    def sync_source_mode(  # noqa: PLR0913
        self,
        *,
        channel: str | None = None,
        can_id: int | None = None,
        ack: bool | None = None,
        demo: bool | None = None,
        provider_id: str | None = None,
        interface: str | None = None,
        bitrate: int | None = None,
        transport_options: Mapping[str, object] | None = None,
        connect_mode: str | None = None,
        connect_target_id: str | None = None,
    ) -> None:
        del (
            channel,
            can_id,
            ack,
            demo,
            provider_id,
            interface,
            bitrate,
            transport_options,
            connect_mode,
            connect_target_id,
        )
