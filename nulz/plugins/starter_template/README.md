# Starter Example Plugin (`example.starter`)

Minimal template demonstrating a `nulz` Plugin API v1.0 extension using `nulz_studio_sdk` (`uv add --dev nulz-studio-sdk`):

- `plugin.toml`: manifest declaring `id`, `version`, `api_version = "1.0"`,
  `entrypoint = "plugin:create_plugin"`, `default_enabled`, and `capabilities`.
- `plugin.py`: strictly toolkit-free core registrations (`EventRuleProvider`,
  `PresetProvider`) plus optional Qt UI contribution (`StatusPillSpec` +
  `ctx.add_cleanup()`).

## Verify Contract

```bash
uv run python -c "
from nulz_studio_sdk import verify_plugin_contract
report = verify_plugin_contract('nulz/plugins/starter_template')
print(report)
assert report.passed
"
```

## Package & Install

Zip the contents of this directory so `plugin.toml` sits at archive root, then
install it from **Tools -> Plugins... -> Install .zip...** (or **Install Folder...**)
or pass `--plugin-dir <parent-dir>` on the command line.
