"""The creation quotas' defaults, for a test's stand-in config."""

from switch_core.config import SwitchConfig

QUOTA_DEFAULTS = {
    name: field.default
    for name, field in SwitchConfig.model_fields.items()
    if name.startswith("quota_")
}
