"""nulz - universal multi-ECU telemetry, ROM calibration, flashing, and AI/MCP workbench."""

from nulz.brand import (
    BUNDLE_IDENTIFIER,
    GITHUB_REPO,
    MCP_DASHBOARD_SERVER_NAME,
    PLUGIN_CATALOG_ASSET_NAME,
    PLUGIN_CATALOG_REMOTE_URL,
    PLUGIN_DIR_NAME,
    PLUGIN_ENTRYPOINT_GROUP,
    PRODUCT_NAME,
    PRODUCT_SHORT_NAME,
    PRODUCT_SLUG,
    TELEMETRY_API_KEY,
    TELEMETRY_HOST,
)
from nulz.version import resolve_version

__version__ = resolve_version()

__all__ = [
    "BUNDLE_IDENTIFIER",
    "GITHUB_REPO",
    "MCP_DASHBOARD_SERVER_NAME",
    "PLUGIN_CATALOG_ASSET_NAME",
    "PLUGIN_CATALOG_REMOTE_URL",
    "PLUGIN_DIR_NAME",
    "PLUGIN_ENTRYPOINT_GROUP",
    "PRODUCT_NAME",
    "PRODUCT_SHORT_NAME",
    "PRODUCT_SLUG",
    "TELEMETRY_API_KEY",
    "TELEMETRY_HOST",
    "__version__",
]
