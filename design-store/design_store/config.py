import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_VIEW_TTL_S = 3600
DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class Settings:
    # The plug-in's registration in Switch: its id, and the secret Switch
    # signs passes with and the store signs change notices with.
    plugin_id: str
    plugin_secret: bytes
    # Where Switch is, for change notices.
    switch_url: str
    data_dir: Path
    # The origins allowed to show a design in a frame (the playground's).
    frame_ancestors: tuple[str, ...]
    view_ttl_s: int
    max_upload_bytes: int


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"{name} is not set. Register the plug-in with Switch "
            "(`just plugin-register design-store/plugin.json`) and put what it "
            "prints in design-store/.env."
        )
    return value


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    ancestors = tuple(
        origin.strip()
        for origin in _required(env, "DESIGN_STORE_FRAME_ANCESTORS").split(",")
        if origin.strip()
    )
    return Settings(
        plugin_id=_required(env, "DESIGN_STORE_PLUGIN_ID"),
        plugin_secret=_required(env, "DESIGN_STORE_PLUGIN_SECRET").encode(),
        switch_url=_required(env, "DESIGN_STORE_SWITCH_URL").rstrip("/"),
        data_dir=Path(_required(env, "DESIGN_STORE_DATA_DIR")),
        frame_ancestors=ancestors,
        view_ttl_s=int(env.get("DESIGN_STORE_VIEW_TTL_S", DEFAULT_VIEW_TTL_S)),
        max_upload_bytes=int(
            env.get("DESIGN_STORE_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES)
        ),
    )
