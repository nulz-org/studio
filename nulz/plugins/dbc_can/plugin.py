"""Optional DBC CAN Protocol plugin built strictly on Plugin API v1.0."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.extensions import MenuContribution, MenuItemSpec
from nulz.plugins.api import PLUGIN_API_VERSION, PluginManifest
from nulz.plugins.dbc_can.protocol import DbcCanProtocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.plugins.host import PluginContext, UiPluginContext

DBC_CAN_PLUGIN_ID = "dbc_can"
DBC_CAN_PLUGIN_VERSION = "1.0.0"


class DbcCanPlugin:
    """Optional plugin decoding arbitrary CAN bus signals from standard ``.dbc`` files."""

    manifest = PluginManifest(
        plugin_id=DBC_CAN_PLUGIN_ID,
        name="DBC CAN Signal Decoder",
        version=DBC_CAN_PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "Decodes Intel/Motorola signed/unsigned CAN signals from standard .dbc files "
            "into ChannelCatalog, live plots, and MLG/CSV recordings."
        ),
        author="Workbench",
        capabilities=("protocol", "menu"),
        builtin=True,
        source="builtin",
    )

    def __init__(self, *, dbc_paths: Sequence[Path | str] = ()) -> None:
        self.protocol = DbcCanProtocol(dbc_paths=dbc_paths)

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_protocol(self.protocol)

    def _attach_live_tap(
        self,
        window: Any,  # noqa: ANN401
    ) -> None:
        controller = getattr(window, "controller", None)
        if controller is None or not hasattr(controller, "register_can_protocol_tap"):
            return
        params = self.protocol.supported_parameters()
        if not params:
            if hasattr(controller, "unregister_can_protocol_tap"):
                controller.unregister_can_protocol_tap(DBC_CAN_PLUGIN_ID)
            return

        def _decode_live_frame(
            frame: Any,  # noqa: ANN401
            now: float,
        ) -> Any:  # noqa: ANN401
            if getattr(frame, "is_error_frame", False) or getattr(frame, "is_remote_frame", False):
                return None
            return self.protocol.decode_frame(
                int(frame.arbitration_id),
                bytes(frame.data),
                is_extended_id=bool(getattr(frame, "is_extended_id", False)),
                timestamp=now,
            )

        controller.register_can_protocol_tap(
            DBC_CAN_PLUGIN_ID,
            _decode_live_frame,
            params,
        )

    def register_ui(self, ctx: UiPluginContext) -> None:
        window = ctx.window

        def _cleanup_ui() -> None:
            controller = getattr(window, "controller", None)
            if controller is not None and hasattr(controller, "unregister_can_protocol_tap"):
                controller.unregister_can_protocol_tap(DBC_CAN_PLUGIN_ID)
            self.protocol.clear_dbc()

        ctx.add_cleanup(_cleanup_ui)
        self._attach_live_tap(window)

        def _open_dbc_file() -> None:
            from PySide6.QtWidgets import QMessageBox  # noqa: PLC0415

            dialogs = getattr(ctx, "dialogs", None)
            if dialogs is None:
                from nulz.qt_ui.services import resolve_dialog_service  # noqa: PLC0415

                dialogs = resolve_dialog_service(window)
            start_dir = window.dialog_dir("defs") if hasattr(window, "dialog_dir") else ""
            chosen, _ = dialogs.open_file(
                window,
                "Load CAN DBC File",
                start_dir,
                "CAN DBC Files (*.dbc);;All files (*)",
            )
            if not chosen:
                return
            if hasattr(window, "remember_dialog_dir"):
                window.remember_dialog_dir("defs", chosen)
            try:
                parsed = self.protocol.load_dbc(chosen)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(window, "DBC Load Error", f"Failed to load DBC file:\n{exc}")
                return
            self._attach_live_tap(window)
            sync_fn = getattr(window, "_sync_workspace_ui", None)
            if callable(sync_fn):
                sync_fn()
            if hasattr(window, "toasts"):
                sig_count = sum(len(m.signals) for m in parsed.messages())
                window.toasts.push(
                    f"Loaded DBC {Path(chosen).name} "
                    f"({len(parsed.messages())} msgs, {sig_count} signals)"
                )

        ctx.register_menu(
            MenuContribution(
                menu_id="tools",
                title="Tools",
                items=(
                    MenuItemSpec(
                        item_id="dbc.load_file",
                        action_id="dbc.load_file",
                        label="Load DBC File (.dbc)...",
                        order=45,
                        handler=_open_dbc_file,
                    ),
                ),
            )
        )


def create_plugin(*, dbc_paths: Sequence[Path | str] = ()) -> DbcCanPlugin:
    return DbcCanPlugin(dbc_paths=dbc_paths)


__all__ = [
    "DBC_CAN_PLUGIN_ID",
    "DBC_CAN_PLUGIN_VERSION",
    "DbcCanPlugin",
    "create_plugin",
]
