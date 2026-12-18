"""Switch's official WhatsApp app, as the connections to it share it.

A business connects its WhatsApp number to the official app through Meta's
Embedded Signup, which grants a token for that business alone; the token is the
connection's and lives in its bridge row. The app's secret is not: it signs
every webhook Meta sends the app and proves every Graph call made with any of
those tokens, so it is the deployment's, held here, and handed to each
connection as it starts. Rotating it is changing one setting, not rewriting
every connection.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.whatsapp.adapter import WhatsAppAdapter


@dataclass(frozen=True)
class WhatsAppSharedApp:
    app_id: str
    app_secret: str = field(repr=False)

    def attach_if_whatsapp(self, adapter: PlatformAdapter) -> None:
        """Hand a starting connection to the official app this app.

        Registered as a bridge-starting listener, so it runs before the bridge
        does anything, and a connection never starts without its client.
        """
        if isinstance(adapter, WhatsAppAdapter) and adapter.serves_shared_app:
            adapter.attach_shared_app(self)
