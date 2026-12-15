import type { CommandId } from '@shared/commands';
import type {
  AddServerChoiceName,
  AddServerStepName,
} from '@shared/core/switch-servers/add-server-steps';
import type { ViewIdName } from '@shared/core/views/view-ids';

/**
 * What the interface may report, as the call sites see it.
 *
 * The catalogue in the main process is still the definition of these events;
 * this is the same shape stated where the renderer can reach it, since the two
 * processes share no types. The main process asserts that they agree, so the
 * pair cannot drift — a property added on one side without the other fails the
 * build.
 *
 * Every value is a closed literal. A `string` here would defeat the check on the
 * other side, which is the only thing standing between a value that crossed a
 * process boundary and a payload.
 */
export type RendererTelemetryEvents = {
  /** A screen was opened. */
  view_opened: { view_id: ViewIdName };
  /**
   * A command was run, and how it was reached.
   *
   * No `menu` here: the application menu talks to the interface over its own
   * channels and never reaches a command, so a menu value would be one that can
   * never occur — a gap in a dashboard that looks like a finding.
   */
  command_executed: {
    command_id: CommandId;
    invoked_by: 'palette' | 'shortcut';
  };
  /**
   * A `switch://` link was opened. `resolved` says whether this install actually
   * had the session or room the link named, which is the question worth asking;
   * `cold_start` distinguishes a link that launched the app from one handed to a
   * running window, because they fail differently.
   */
  deeplink_opened: { resolved: boolean; cold_start: boolean };
  /**
   * The add-server wizard reached a step. Where people stop is the question.
   *
   * `first_run` separates the two places the same steps are drawn: the wizard
   * in a dialog, and the full-window pages a fresh install opens on. Giving up
   * before you have any server at all is a different answer from giving up
   * adding your second, and one funnel covering both could not tell them apart.
   */
  add_server_step: {
    step: AddServerStepName;
    choice: AddServerChoiceName;
    first_run: boolean;
    /** A rehearsal of the first-run pages, not someone's first run (`onboardingStore.rehearsal`). */
    rehearsal: boolean;
  };
  /**
   * A page of the first-run flow opened. The last page an install reaches is
   * where it stopped; `path` is how it is running Switch, once chosen.
   */
  onboarding_page: {
    page:
      | 'welcome'
      | 'how_to_run'
      | 'local_setup'
      | 'server_address'
      | 'sign_in'
      | 'choose_workspace'
      | 'create_workspace'
      | 'meet_buddy'
      | 'provider_setup'
      | 'license'
      | 'team_survey';
    path: 'none' | 'cloud' | 'local' | 'external';
    rehearsal: boolean;
  };
  /**
   * Something done on the way through the first run, and whether it worked:
   * the intro, how the flow ended, choosing between signing in and signing
   * up, the workspace list, and the wizard steps a cloud server adds. Creating
   * and joining a workspace are reported from the main process
   * (`workspace_created`, `workspace_joined`), with why they failed.
   */
  onboarding_action: {
    action:
      | 'intro_played'
      | 'intro_skipped'
      | 'intro_failed'
      | 'finished'
      | 'finished_with_buddy'
      | 'finished_without_buddy'
      | 'finished_buddy_not_offered'
      | 'finish_later'
      | 'back_to_app'
      | 'buddy_open_failed'
      | 'sign_in_chosen'
      | 'sign_up_chosen'
      | 'workspaces_load_failed'
      | 'workspaces_retry'
      | 'workspace_opened'
      | 'workspace_opened_automatically'
      | 'sent_to_create_workspace'
      | 'connections_skipped'
      | 'agent_step_closed'
      | 'license_accepted'
      | 'survey_answered';
    outcome: 'success' | 'failure';
    rehearsal: boolean;
  };
  /**
   * Something done on the way to switch-buddy, and with which provider: the
   * buttons, whether the server's offer could be read, this computer being
   * turned on or failing, signing a provider in and how that ended, and what
   * checking again found.
   */
  buddy_step: {
    action:
      | 'start'
      | 'start_queued'
      | 'start_dropped'
      | 'skip'
      | 'back'
      | 'setup_opened'
      | 'install'
      | 'sign_in'
      | 'sign_in_succeeded'
      | 'sign_in_failed'
      | 'sign_in_cancelled'
      | 'sign_in_code_sent'
      | 'check_again'
      | 'check_again_found'
      | 'check_again_none'
      | 'check_again_failed'
      | 'create_failed'
      | 'opened_existing'
      | 'intro_opened'
      | 'intro_dismissed'
      | 'flags_failed'
      | 'flags_retry'
      | 'not_offered'
      | 'computer_consent_shown'
      | 'computer_turned_on'
      | 'computer_cancelled'
      | 'computer_retry'
      | 'computer_failed'
      | 'providers_gave_up'
      | 'no_provider_ready';
    provider:
      | 'claude'
      | 'codex'
      | 'opencode'
      | 'cursor'
      | 'antigravity'
      | 'deepseek-harness'
      | 'pi'
      | 'copilot'
      | 'kiro'
      | 'mistral-vibe'
      | 'goose'
      | 'qwen'
      | 'droid'
      | 'cline'
      | 'junie'
      | 'hermes'
      | 'muse'
      | 'none';
    rehearsal: boolean;
  };
  /**
   * Something done on a server's Home: a suggestion clicked (which one), Connect
   * to AI pressed, or a message sent to switch-buddy from its box. Never the
   * message.
   */
  home_action: {
    action: 'chip' | 'connect_ai' | 'start_buddy' | 'message';
    chip:
      | 'connect_chat_app'
      | 'first_agent'
      | 'team_room'
      | 'new_room'
      | 'new_agent'
      | 'room_instructions'
      | 'none';
  };
  /** A screen failed and the error boundary caught it. */
  renderer_crashed: Record<never, never>;
};

export type RendererTelemetryEventName = keyof RendererTelemetryEvents;
