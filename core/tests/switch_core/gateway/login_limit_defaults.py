"""The sign-in and sign-up limits' settings and the password check bound's at
their defaults, for a test's stand-in config (`gateway/login_limits.py` and
`gateway/auth.py` read them on every sign-in)."""

from __future__ import annotations

from switch_core.config import SwitchConfig

LOGIN_LIMIT_DEFAULTS = {
    name: SwitchConfig.model_fields[name].default
    for name in (
        "gateway_login_max_failures",
        "gateway_login_max_failures_per_address",
        "gateway_login_failure_window_minutes",
        "gateway_login_lock_minutes",
        "gateway_signup_max_per_hour_per_address",
        "gateway_password_checks_at_once",
        "gateway_password_check_wait_seconds",
    )
}
