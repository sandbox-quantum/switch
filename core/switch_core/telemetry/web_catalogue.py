"""Every event the web dashboard may report, and every property each carries.

The dashboard has no relay of its own: it posts its events to the server it
is served by (`POST /gateway/telemetry/events`), which checks them here and
sends them on as `switch_web.*`, attributed to the signed-in person. So the
same rules hold as for the server's own events (`telemetry/catalogue.py`): an
event or property not declared here is refused, and every value is a number,
a boolean or one of a closed set. A page is named by its route, never by its
URL, so no id in a URL can reach the wire.

The dashboard's copy is `gateway/src/telemetry/events.ts`;
`test_web_catalogue.py` holds the two equal. Where a step is the same as one
Switch Console reports (`onboarding_page`, `buddy_step`, `home_action`), the
event and its values carry Console's names, so the two funnels line up.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from switch_core.gateway.ui import PAGE_PATHS
from switch_core.telemetry.catalogue import (
    EmittedValue,
    PropertyType,
    TelemetryCatalogueError,
    check_properties,
    one_of,
)

WEB_EVENT_NAME_PREFIX = "switch_web"

# A route as the dashboard names it: its path with every parameter written
# `:id`, so `/chats/agents/:id` and never an agent's id. `other` is a page no
# route matched.
PAGE_ROUTE = one_of(
    *sorted({re.sub(r"\{[^}]+\}", ":id", path) for path in PAGE_PATHS}),
    "other",
)

# Every provider Console's `buddy_step` names, which are the agent runtimes
# Switch knows, by their provider ids.
PROVIDER = one_of(
    "claude",
    "codex",
    "opencode",
    "cursor",
    "antigravity",
    "deepseek-harness",
    "pi",
    "copilot",
    "kiro",
    "mistral-vibe",
    "goose",
    "qwen",
    "droid",
    "cline",
    "junie",
    "none",
)

# How a device runs switch-buddy: on the person's Switch Cloud device, on a
# device of their own, or not known yet.
DEVICE_PATH = one_of("cloud", "local", "none")

OUTCOME = one_of("success", "failure")

# Why something on the way in failed, from the server's answer: its status,
# or that there was none. `none` on success.
FAILURE_REASON = one_of(
    "none",
    # 401 on signing in.
    "invalid_credentials",
    # 429.
    "rate_limited",
    # Turned off on this server (403 on signing up or in with a password).
    "disabled",
    # Sign-up refused for where the request came from.
    "country",
    # 409 on signing up.
    "email_taken",
    # Any other 403.
    "refused",
    # Any other 409.
    "conflict",
    # An invitation that was revoked, expired, used or for someone else.
    "invite_invalid",
    # The page refused it before asking: a value missing or malformed.
    "invalid_input",
    # 5xx.
    "server_error",
    # The server did not answer in time.
    "timeout",
    # No answer at all.
    "network",
    "other",
)

WEB_CATALOGUE: dict[str, dict[str, PropertyType]] = {
    # A page of the dashboard opened: one per route change, never a reload of
    # the same page.
    "page_viewed": {"page": PAGE_ROUTE},
    # A page of the way in opened. The last one a person reaches is where
    # they stopped. `path` is how they will run switch-buddy, once the server
    # has said.
    "onboarding_page": {
        "page": one_of(
            # The sign-in page, in either mode, and its steps.
            "sign_in",
            "sign_up",
            "password",
            "license_read",
            # Not signed in to a workspace yet.
            "choose_workspace",
            "create_workspace",
            "accept_invite",
            # Before the dashboard: once each.
            "team_survey",
            "license",
            # Get started.
            "meet_buddy",
            "provider_setup",
            "provider_login",
            "setting_up",
            # switch-buddy's Welcome chat, opened from Get started.
            "welcome_chat",
        ),
        "path": DEVICE_PATH,
    },
    # Something done on the way in, and how it went.
    "onboarding_action": {
        "action": one_of(
            "sign_in",
            "sign_up",
            "oidc_started",
            "mode_switched",
            "workspace_created",
            # An invitation link opened: whether it could still be read.
            "invite_opened",
            "invitation_accepted",
            "invitation_declined",
            "workspace_opened",
            "invite_link_entered",
            "survey_answered",
            "license_accepted",
            # Sent to Get started by the dashboard on a first visit.
            "sent_to_get_started",
            "finish_later",
            "start_over",
            "session_load_failed",
        ),
        "outcome": OUTCOME,
        "failure_reason": FAILURE_REASON,
    },
    # A step on the way to switch-buddy in Get started. The actions Console
    # also has mean what they mean there; the rest are the web's own.
    "buddy_step": {
        "action": one_of(
            # Console's.
            "start",
            "skip",
            "setup_opened",
            "opened_existing",
            "create_failed",
            # The web's.
            "provider_selected",
            "choose_another",
            "back",
            "add_device",
            "device_picked",
            "use_console",
            "login_given",
            "login_failed",
            "device_ready",
            "device_failed",
            "device_retry",
            "created",
            "try_again",
            "long_setup",
        ),
        "provider": PROVIDER,
        "path": DEVICE_PATH,
        # How the provider was signed in: a login the person typed or chose a
        # file for, or one the device already had.
        "login_kind": one_of(
            "setup_token",
            "api_key",
            "auth_json",
            "this_computer",
            "vertex",
            "browser",
            "already_signed_in",
            "none",
        ),
        # Where Get started was opened from: on its own, or from a pending
        # switch-buddy entry (Home, Agents or Chats) asking it to start with a
        # provider already signed in (`/get-started?start=<provider>`). Not
        # `source`, which the service adds to every event.
        "opened_from": one_of("get_started", "pending_entry"),
        "failure_reason": one_of(
            "none",
            "https_required",
            "device_not_ready",
            "device_stopped_by_admin",
            "device_error",
            "login_timeout",
            "login_refused",
            "login_expired",
            "name_taken",
            "template_refused",
            # The login given could not be used: a file that is not a
            # sign-in file, a Vertex key missing what it needs.
            "invalid_login",
            "server_error",
            "timeout",
            "network",
            "other",
        ),
    },
    # The cards in switch-buddy's Welcome chat that move it onto a messaging
    # app. `step` is the card the action was taken on.
    "buddy_setup_card": {
        "action": one_of(
            "shown",
            "platform_chosen",
            "stayed_in_switch",
            "connect_opened",
            "link_opened",
            "chat_created",
            "retry",
            "refused",
            "opened_app",
            "connect_another",
        ),
        "step": one_of(
            "loading",
            "unknown",
            "choose",
            "connect",
            "link",
            "checklist",
            "guide",
            "resuming",
            "create",
            "refused",
            "done",
        ),
        "platform": one_of(
            "slack", "teams", "discord", "telegram", "google_chat", "none"
        ),
    },
    # Something done on Home, as Console reports it.
    "home_action": {
        "action": one_of(
            "chip", "connect_ai", "start_buddy", "message", "finish_getting_started"
        ),
        "chip": one_of(
            "connect_chat_app",
            "first_agent",
            "team_room",
            "new_room",
            "new_agent",
            "room_instructions",
            "none",
        ),
    },
}

# The most events one post may carry: a page's worth, sent together.
MAX_EVENTS_PER_POST = 25

# When the browser tab's visit began, in epoch milliseconds, on every web
# event of that visit: the attribute Switch Console sends its own visits as.
WEB_SESSION_ID_ATTRIBUTE = "flint.session_id"


def web_wire_name(event: str) -> str:
    return f"{WEB_EVENT_NAME_PREFIX}.{event}"


def validate_web(event: str, properties: Mapping[str, EmittedValue]) -> None:
    """Raise unless `properties` is exactly what the web event declares."""
    spec = WEB_CATALOGUE.get(event)
    if spec is None:
        raise TelemetryCatalogueError(
            f"{event!r} is not a web telemetry event. Add it to WEB_CATALOGUE "
            "in telemetry/web_catalogue.py and to gateway/src/telemetry/events.ts."
        )
    check_properties(event, spec, properties)
