import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks } from '../acp/hooks';
import { checkCopilotSignIn, COPILOT_LOGIN, verifyCopilotSignIn } from './sign-in';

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
  launch: ({ binaryPath, env }) => ({ command: binaryPath, args: ['--acp', '--stdio'], env }),
  loginCommand: COPILOT_LOGIN,
  // The variables `copilot help environment` lists for signing in and for a
  // custom model provider, and GH_HOST, the GitHub host Copilot signs in to
  // when COPILOT_GH_HOST names none. GH_TOKEN and GITHUB_TOKEN, which Copilot
  // also reads, stay on the machine: they are usually a git or gh token, and
  // would outrank the saved login.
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
    'COPILOT_PROVIDER_HEADERS',
    'COPILOT_PROVIDER_MAX_OUTPUT_TOKENS',
    'COPILOT_PROVIDER_MAX_PROMPT_TOKENS',
    'COPILOT_PROVIDER_MODEL_ID',
    'COPILOT_PROVIDER_TRANSPORT',
    'COPILOT_PROVIDER_TYPE',
    'COPILOT_PROVIDER_WIRE_API',
    'COPILOT_PROVIDER_WIRE_MODEL',
    'GH_HOST',
  ],
  // `initialize` lists `copilot-login` whether or not Copilot is signed in,
  // and with a custom provider too, so the handshake cannot tell.
  checkSignIn: checkCopilotSignIn,
  // A token in the environment is taken as given and one in the keychain
  // can't be read, so a given or rechecked login is tried with a prompt.
  verifySignIn: verifyCopilotSignIn,
  // Copilot's session modes are workflows (agent, plan, autopilot) and an ACP
  // session starts in agent mode, so none is set: Switch answers its
  // permission requests by the runtime mode, and auto mode asks the way
  // approval-required does.
  //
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
