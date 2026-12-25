"""Explicit whitelist for vulture dead-code detection.

Keep this file minimal: list only Qt event/slot overrides, plugin entry points,
public callback/keyword parameter names, and dynamic hooks invoked indirectly.
"""

# Public keyword parameter name on LiveTuningManagerProtocol.disarm (nulz_studio_sdk/live_tuning.py).
lock_keep_ram

# Public Protocol parameter name on DemoSourceProvider.step (nulz_studio_sdk/api_runtime.py).
dt_s
