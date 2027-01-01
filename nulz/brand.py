"""Single machine owner of product identity and distribution branding constants."""

from __future__ import annotations

PRODUCT_NAME = "nulz studio"
PRODUCT_SHORT_NAME = "nulz"
PRODUCT_SLUG = "nulz"
GITHUB_REPO = "nulz-org/studio"
GITHUB_URL = f"https://github.com/{GITHUB_REPO}"
DOCS_URL = f"{GITHUB_URL}/tree/master/docs"
LICENSE_URL = f"{GITHUB_URL}/blob/master/LICENSE"
WEBSITE_URL = "https://nulz.org/studio/"
SUPPORT_URL = "https://nulz.org/support/?from=studio"
BUNDLE_IDENTIFIER = "org.nulz.app"
PLUGIN_ENTRYPOINT_GROUP = "nulz.plugins"
PLUGIN_DIR_NAME = "plugins"
PLUGIN_CATALOG_ASSET_NAME = "plugin-catalog.json"
PLUGIN_CATALOG_REMOTE_URL = (
    f"https://github.com/{GITHUB_REPO}/releases/latest/download/{PLUGIN_CATALOG_ASSET_NAME}"
)
MCP_DASHBOARD_SERVER_NAME = "nulz"
TELEMETRY_HOST = "https://ingest.nulz.org"
TELEMETRY_PUBLIC_API_KEY = "phc_oArJrbCFKxJt3pZG6gXwLjVC352aeeAmkREGu8xeEkSj"
