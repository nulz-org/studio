"""nulz - universal multi-ECU telemetry, ROM calibration, flashing, and AI/MCP workbench."""

from nulz.brand import (
    BUNDLE_IDENTIFIER,
    DOCS_URL,
    GITHUB_REPO,
    GITHUB_URL,
    LICENSE_URL,
    MCP_DASHBOARD_SERVER_NAME,
    PLUGIN_CATALOG_ASSET_NAME,
    PLUGIN_CATALOG_REMOTE_URL,
    PLUGIN_DIR_NAME,
    PLUGIN_ENTRYPOINT_GROUP,
    PRODUCT_NAME,
    PRODUCT_SHORT_NAME,
    PRODUCT_SLUG,
    SUPPORT_URL,
    TELEMETRY_HOST,
    TELEMETRY_PUBLIC_API_KEY,
    WEBSITE_URL,
)
from nulz.version import resolve_version

__version__ = resolve_version()

__all__ = [
    "BUNDLE_IDENTIFIER",
    "DOCS_URL",
    "GITHUB_REPO",
    "GITHUB_URL",
    "LICENSE_URL",
    "MCP_DASHBOARD_SERVER_NAME",
    "PLUGIN_CATALOG_ASSET_NAME",
    "PLUGIN_CATALOG_REMOTE_URL",
    "PLUGIN_DIR_NAME",
    "PLUGIN_ENTRYPOINT_GROUP",
    "PRODUCT_NAME",
    "PRODUCT_SHORT_NAME",
    "PRODUCT_SLUG",
    "SUPPORT_URL",
    "TELEMETRY_HOST",
    "TELEMETRY_PUBLIC_API_KEY",
    "WEBSITE_URL",
    "__version__",
]
