import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks } from '../acp/hooks';
import type { AcpConfigOption } from '../acp/protocol';
import type { RuntimeMode } from '../adapter';
import { cliVersionAtLeast } from '../cli-flag';
import { explainCopilotFailure } from './org-policy';
import { checkCopilotSignIn, COPILOT_LOGIN, verifyCopilotSignIn } from './sign-in';
import { withGitHubTokenExpiry } from './token-expiry';

/**
 * The `allow_all` session option to set for a runtime mode. It is Copilot's
 * permission level: Manual (`off`) asks before every tool, path and URL
 * request; Assisted (`auto`) has an LLM review approve the requests it judges
 * safe and ask about the rest; Allow All (`on`) approves everything. Auto mode
 * is Assisted. Every other mode is Manual, so Copilot asks and the runtime
 * mode answers, full access included. A session that offers no `allow_all`
 * keeps its own level, which asks, except in auto mode, which then has no
 * review to run with and does not start.
 */
export function copilotPermissions(
  runtimeMode: RuntimeMode,
  options: AcpConfigOption[]
): Record<string, string> {
  const option = options.find((candidate) => candidate.id === 'allow_all');
  const choices = (option?.options ?? []).flatMap((choice) =>
    'value' in choice ? [choice] : choice.options
  );
  if (runtimeMode === 'auto') {
    const assisted = choices.find(
      (choice) => choice.value === 'auto' || /^assisted$/i.test(choice.name)
    );
    if (!assisted)
      throw new Error(
        "Copilot CLI offers no Assisted permissions in this session, so auto mode has no review to run with. An organization policy can turn Assisted off, and an older Copilot CLI may not have it. Turn auto mode off for this agent, or ask your organization's Copilot admin to allow Assisted permissions."
      );
    return { allow_all: assisted.value };
  }
  const manual = choices.find((choice) => choice.value === 'off');
  return option && manual && option.currentValue !== manual.value
    ? { allow_all: manual.value }
    : {};
}

/** GitHub Copilot CLI's `copilot --acp`. */
export const copilotAcp: AcpProviderHooks = {
  provider: 'copilot',
  label: 'Copilot CLI',
  defaultBinary: 'copilot',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: ({ binaryPath, env, skillsDir }) => ({
    command: binaryPath,
    args: ['--acp', '--stdio'],
    // Copilot loads skills from the folders COPILOT_SKILLS_DIRS adds, after
    // the repository's and the person's own (first found wins).
    env: skillsDir
      ? {
          ...env,
          COPILOT_SKILLS_DIRS: [env.COPILOT_SKILLS_DIRS, skillsDir].filter(Boolean).join(','),
        }
      : env,
  }),
  nativeSkillsDir: true,
  nativeSkillsLiveChecked: true,
  // COPILOT_SKILLS_DIRS is split at commas, so a folder with one in its path
  // would be misread, and a Copilot older than 1.0.107 (the first release
  // whose changelog names the variable) may ignore it: the context lists the
  // skills instead.
  nativeSkillsDirUsable: async (env, binaryPath, skillsDir) =>
    !skillsDir.includes(',') &&
    (await cliVersionAtLeast(binaryPath, ['--version'], '1.0.107', env)),
  loginCommand: COPILOT_LOGIN,
  deviceLoginCommand: `${COPILOT_LOGIN} --device-code`,
  // The variables `copilot help environment` lists for signing in, for a
  // custom model provider and for its providers file, the GHES model
  // provider's (COPILOT_PROVIDER_GHES_HOST and _TOKEN, used offline), and
  // GH_HOST, the GitHub host Copilot signs in to when COPILOT_GH_HOST names
  // none. GH_CONFIG_DIR is where the GitHub CLI
  // keeps the sign-in Copilot falls back to (`gh auth token`). GH_TOKEN and
  // GITHUB_TOKEN, which Copilot also reads, stay on the machine: they are
  // usually a git or gh token, and would outrank the saved login.
  selfUpdateOffEnv: { COPILOT_AUTO_UPDATE: 'false' },
  inheritEnv: [
    'COPILOT_GITHUB_TOKEN',
    'COPILOT_GH_HOST',
    'COPILOT_HOME',
    'COPILOT_MODEL',
    'COPILOT_OFFLINE',
    'COPILOT_PROVIDER_API_KEY',
    'COPILOT_PROVIDER_API_KEY_COMMAND',
    'COPILOT_PROVIDER_AZURE_API_VERSION',
    'COPILOT_PROVIDER_BASE_URL',
    'COPILOT_PROVIDER_BEARER_TOKEN',
    'COPILOT_PROVIDER_GHES_HOST',
    'COPILOT_PROVIDER_GHES_TOKEN',
    'COPILOT_PROVIDER_HEADERS',
    'COPILOT_PROVIDER_MAX_OUTPUT_TOKENS',
    'COPILOT_PROVIDER_MAX_PROMPT_TOKENS',
    'COPILOT_PROVIDER_MODEL_ID',
    'COPILOT_PROVIDER_TRANSPORT',
    'COPILOT_PROVIDER_TYPE',
    'COPILOT_PROVIDER_VISION',
    'COPILOT_PROVIDER_WIRE_API',
    'COPILOT_PROVIDER_WIRE_MODEL',
    'COPILOT_PROVIDERS_CONFIG',
    'GH_CONFIG_DIR',
    'GH_HOST',
  ],
  // `initialize` lists `copilot-login` whether or not Copilot is signed in,
  // and with a custom provider too, so the handshake cannot tell. The check
  // reads the files Copilot signs in from instead: its own, its providers
  // file, and the GitHub CLI's.
  checkSignIn: checkCopilotSignIn,
  // A token in the environment is taken as given and one in the keychain
  // can't be read, so a given or rechecked login is tried with a prompt; a
  // given token that signs in has its expiry asked of GitHub.
  verifySignIn: async (input) => withGitHubTokenExpiry(await verifyCopilotSignIn(input), input.env),
  // Copilot's session modes are workflows (agent, plan, autopilot) and an ACP
  // session starts in agent mode, so none is set. Its permission level is the
  // `allow_all` session option: auto mode is its Assisted review, and Switch
  // answers what reaches it by the runtime mode.
  sessionConfigOptions: copilotPermissions,
  // A Business or Enterprise policy can turn off the CLI, MCP servers, a
  // model or Allow All for a seat; the room then says to ask the org's admin.
  explainFailure: explainCopilotFailure,
  // It asks no trust of a folder over ACP: a session in a new folder runs
  // its first turn without one (1.0.124), so no trust service is needed.
  // A tool on an MCP server is announced as `<server>-<tool>` and its
  // permission request names only `<tool>`; nothing else names the server.
  // The servers in Copilot's own configuration are named the same way, so a
  // request is placed on a session server only when the two names agree
  // exactly. An announcement on its own is shown as an MCP tool when it
  // starts with a session server's name. Commands and edits, whose titles the
  // model writes, are never taken for one.
  mcpServerOf: ({ kind, title }, servers, request) => {
    if (kind !== 'other' || !title) return undefined;
    return [...servers].find(
      (name) =>
        title.startsWith(`${name}-`) && (!request || title.slice(name.length + 1) === request.title)
    );
  },
  // The task tool starts a subagent, and is the only one whose input names an agent type.
  itemType: (toolCall) =>
    typeof toolCall.rawInput?.agent_type === 'string' ? 'subagent' : undefined,
};

export function createCopilotAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(copilotAcp, options);
}
