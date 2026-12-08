import { SIGNED_OUT_ERROR } from './readiness';

/**
 * What a person is told to do when a provider is not signed in where an agent
 * runs, worded for where that is.
 *
 * The providers' own messages say "sign in on the execution machine with
 * `codex login`", with tips about keyrings and environment variables. On
 * Switch Cloud nobody can run a command there, and on a person's own computer
 * the message reaches a chat, where "execution machine" means little. Both
 * point at Settings → AI providers in Switch Console, which lists every
 * device's providers and signs them in.
 */

/** Settings → AI providers in Switch Console, as a link Switch makes clickable in a room. */
export const AI_PROVIDERS_LINK = 'switchdash://open/settings?tab=clis-models';

/** The names Switch Console shows for each provider, for the sentences below. */
const PROVIDER_NAMES: Readonly<Record<string, string>> = {
  antigravity: 'Antigravity',
  claude: 'Claude Code',
  cline: 'Cline',
  codex: 'Codex',
  copilot: 'GitHub Copilot',
  cursor: 'Cursor',
  'deepseek-harness': 'DeepSeek Harness',
  droid: 'Factory Droid',
  goose: 'Goose',
  junie: 'Junie',
  kiro: 'Kiro',
  'mistral-vibe': 'Mistral Vibe',
  opencode: 'OpenCode',
  pi: 'Pi',
  qwen: 'Qwen Code',
};

export function providerName(provider: string): string {
  return PROVIDER_NAMES[provider] ?? provider;
}

/** A provider's sign-in status on Switch Cloud, as Console and the dashboard show it beside the provider. */
export function notSignedInOnCloud(provider: string): string {
  return `${providerName(provider)} isn't signed in on Switch Cloud. Sign in from Settings → AI providers in Switch Console.`;
}

/**
 * Why a session could not start, said in a room: the provider is not signed
 * in where the agent runs, and where to sign it in. `loginCommand` is offered
 * as well off Switch Cloud, where the person can run it.
 */
export function notSignedInForRoom(
  provider: string,
  where: { cloud: true } | { cloud: false; loginCommand: string }
): string {
  const name = providerName(provider);
  return where.cloud
    ? `${name} isn't signed in on Switch Cloud. Sign in from Settings → AI providers in Switch Console: ${AI_PROVIDERS_LINK}`
    : `${name} isn't signed in on the computer I run on. Sign in from Settings → AI providers in Switch Console (${AI_PROVIDERS_LINK}), or run \`${where.loginCommand}\` on that computer.`;
}

/**
 * Terminal colour and cursor codes, as a CLI's log lines carry them: they
 * show as `[2m…[0m` in a chat.
 */
// eslint-disable-next-line no-control-regex
const ANSI_ESCAPES = /\u001b\[[0-9;?]*[ -/]*[@-~]/g;

/** `text` without terminal colour codes. */
export function withoutTerminalCodes(text: string): string {
  return text.replace(ANSI_ESCAPES, '');
}

/**
 * Why a session host stopped, as `failure.json` records it: Console shows it,
 * and off Switch Cloud the room is told it. A provider that is not signed in
 * is said in the same words for every provider, with where to sign it in,
 * rather than the CLI's own advice ("sign in on the execution machine with
 * codex login", keyrings) and whatever its log printed after. Anything else
 * is kept, without the terminal colour codes a CLI's log carries.
 * `hosted` is null when the host stopped before it knew its provider.
 */
export function startFailure(
  error: unknown,
  hosted: { provider: string; loginCommand: string } | null,
  onCloud: boolean
): { message: string; signedOut: boolean } {
  const message = error instanceof Error ? error.message : String(error);
  const signedOut =
    hosted !== null &&
    ((error instanceof Error && error.name === 'NotSignedInError') ||
      SIGNED_OUT_ERROR.test(message.split('\n', 1)[0] ?? ''));
  if (!signedOut || !hosted) return { message: withoutTerminalCodes(message), signedOut: false };
  return {
    message: onCloud
      ? notSignedInOnCloud(hosted.provider)
      : notSignedInForRoom(hosted.provider, { cloud: false, loginCommand: hosted.loginCommand }),
    signedOut: true,
  };
}
