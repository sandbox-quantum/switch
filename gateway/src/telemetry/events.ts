/** Every event the dashboard may report, and every value each property may
 * take: the dashboard's copy of the server's web catalogue
 * (`core/switch_core/telemetry/web_catalogue.py`), which checks each event it
 * is sent and refuses anything not declared there. `test_web_catalogue.py`
 * holds the two equal, reading the block between the markers below, so keep
 * it plain: identifier keys, double-quoted strings, one list per property.
 *
 * Never an id, a name or anything a person typed: a page is reported by its
 * route (`page_viewed.page`, written `"route"` below because its values are
 * the dashboard's routes), everything else by a value from these lists. */

// catalogue:start
export const WEB_EVENTS = {
  page_viewed: {
    page: ["route"],
  },
  onboarding_page: {
    page: [
      "sign_in",
      "sign_up",
      "password",
      "license_read",
      "choose_workspace",
      "create_workspace",
      "accept_invite",
      "team_survey",
      "license",
      "meet_buddy",
      "provider_setup",
      "provider_login",
      "setting_up",
      "welcome_chat"
    ],
    path: ["cloud", "local", "none"]
  },
  onboarding_action: {
    action: [
      "sign_in",
      "sign_up",
      "oidc_started",
      "mode_switched",
      "workspace_created",
      "invite_opened",
      "invitation_accepted",
      "invitation_declined",
      "workspace_opened",
      "invite_link_entered",
      "survey_answered",
      "license_accepted",
      "sent_to_get_started",
      "finish_later",
      "start_over",
      "session_load_failed"
    ],
    outcome: ["success", "failure"],
    failure_reason: [
      "none",
      "invalid_credentials",
      "rate_limited",
      "disabled",
      "country",
      "email_taken",
      "refused",
      "conflict",
      "invite_invalid",
      "invalid_input",
      "server_error",
      "timeout",
      "network",
      "other"
    ]
  },
  buddy_step: {
    action: [
      "start",
      "skip",
      "setup_opened",
      "opened_existing",
      "create_failed",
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
      "long_setup"
    ],
    provider: [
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
      "hermes",
      "none"
    ],
    path: ["cloud", "local", "none"],
    login_kind: [
      "setup_token",
      "api_key",
      "auth_json",
      "this_computer",
      "vertex",
      "browser",
      "already_signed_in",
      "none"
    ],
    opened_from: ["get_started", "pending_entry"],
    failure_reason: [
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
      "invalid_login",
      "server_error",
      "timeout",
      "network",
      "other"
    ]
  },
  buddy_setup_card: {
    action: [
      "shown",
      "platform_chosen",
      "stayed_in_switch",
      "connect_opened",
      "link_opened",
      "chat_created",
      "retry",
      "refused",
      "opened_app",
      "connect_another"
    ],
    step: [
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
      "done"
    ],
    platform: ["slack", "teams", "discord", "telegram", "none"]
  },
  home_action: {
    action: ["chip", "connect_ai", "start_buddy", "message", "finish_getting_started"],
    chip: [
      "connect_chat_app",
      "first_agent",
      "team_room",
      "new_room",
      "new_agent",
      "room_instructions",
      "none"
    ]
  }
} as const;
// catalogue:end

type Catalogue = typeof WEB_EVENTS;

export type WebEventName = keyof Catalogue;

/** What an event carries: each property one of its listed values, except a
 * page's route, which is any of the dashboard's routes (`pageRoute`). */
export type WebEventProperties<E extends WebEventName> = {
  -readonly [P in keyof Catalogue[E]]: E extends "page_viewed"
    ? string
    : Catalogue[E][P] extends readonly (infer V)[]
      ? V
      : never;
};

export type OnboardingPage = WebEventProperties<"onboarding_page">["page"];
export type DevicePath = WebEventProperties<"onboarding_page">["path"];
export type OnboardingAction = WebEventProperties<"onboarding_action">["action"];
export type FailureReason = WebEventProperties<"onboarding_action">["failure_reason"];
export type BuddyAction = WebEventProperties<"buddy_step">["action"];
export type BuddyProvider = WebEventProperties<"buddy_step">["provider"];
export type LoginKindReported = WebEventProperties<"buddy_step">["login_kind"];
export type BuddyFailure = WebEventProperties<"buddy_step">["failure_reason"];
export type BuddySource = WebEventProperties<"buddy_step">["opened_from"];
export type SetupCardAction = WebEventProperties<"buddy_setup_card">["action"];
export type SetupCardStep = WebEventProperties<"buddy_setup_card">["step"];
export type SetupCardPlatform = WebEventProperties<"buddy_setup_card">["platform"];
export type HomeChip = WebEventProperties<"home_action">["chip"];

/** Whether `value` is one of `property`'s values on `event`: for a value read
 * off something wider than the catalogue (a provider id, a card's step). */
export function isListed<E extends WebEventName, P extends keyof Catalogue[E]>(
  event: E,
  property: P,
  value: string,
): value is WebEventProperties<E>[P] & string {
  const values = WEB_EVENTS[event][property] as readonly string[];
  return values.includes(value);
}
