"""Built-in Nissan TCM plugin container.

Provides a single plugin boundary (``plugin_id="nissan_tcm"``) for Nissan
transmission control modules. Currently supports:

- ``RE5R05A (Bosch MPC555 K-Line)`` – read-only 448 KiB flash dumper via
  ISO 14230 KWP2000 (J2534 / Scanmatik SM2 Pro and Serial K-Line).
"""

from __future__ import annotations

from tools.can_dashboard.plugins.api import PLUGIN_API_VERSION, PluginManifest
from tools.can_dashboard.plugins.host import PluginContext
from tools.can_dashboard.plugins.nissan_tcm.re5r05a_mpc555 import (
    MPC555_ROM_SIZE,
    NISSAN_TCM_MPC555_PROVIDER_ID,
    NissanTcmMpc555Config,
    NissanTcmMpc555FlashProvider,
    crc16_xmodem,
    mpc555_app_sum16,
    verify_mpc555_image_checksums,
)

NISSAN_TCM_PLUGIN_ID = "nissan_tcm"
NISSAN_TCM_PLUGIN_VERSION = "1.0.0"


class NissanTcmPlugin:
    """Built-in Nissan TCM plugin registering supported TCM flasher backends."""

    manifest = PluginManifest(
        plugin_id=NISSAN_TCM_PLUGIN_ID,
        name="Nissan TCM",
        version=NISSAN_TCM_PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "Nissan automatic transmission control module (TCM) support. "
            "Currently implements read-only K-Line dump for RE5R05A (Bosch MPC555)."
        ),
        capabilities=("flash",),
        builtin=True,
        source="builtin",
    )

    def __init__(self, mpc555_config: NissanTcmMpc555Config | None = None) -> None:
        self._mpc555_config = mpc555_config

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_flash(NissanTcmMpc555FlashProvider(config=self._mpc555_config))


__all__ = [
    "MPC555_ROM_SIZE",
    "NISSAN_TCM_MPC555_PROVIDER_ID",
    "NISSAN_TCM_PLUGIN_ID",
    "NISSAN_TCM_PLUGIN_VERSION",
    "NissanTcmMpc555Config",
    "NissanTcmMpc555FlashProvider",
    "NissanTcmPlugin",
    "crc16_xmodem",
    "mpc555_app_sum16",
    "verify_mpc555_image_checksums",
]
