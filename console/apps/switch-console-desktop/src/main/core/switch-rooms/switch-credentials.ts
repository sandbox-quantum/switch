export interface SwitchAgentCredentials {
  agentId: string;
  apiEndpoint: string;
  token: string;
}

/**
 * Minimal logger the credential reader needs. Injected rather than imported so
 * the reader can run in the remote sidecar bundle, which must not pull in the
 * Electron-bound main-process file logger.
 */
export interface CredentialsLogger {
  warn(...input: unknown[]): void;
}

interface ClaudeSettingsEnv {
  SWITCH_API_ENDPOINT?: unknown;
  SWITCH_AGENT_ID?: unknown;
  SWITCH_API_TOKEN?: unknown;
}

function asNonEmptyString(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

/**
 * Parse Switch agent credentials from the raw text of a settings file, or `null`
 * for an absent one. Transport-agnostic (no filesystem): callers read the file
 * locally or over SFTP and pass its text.
 * Returns null when the file is absent, the text is unparseable, or any of the
 * three values is missing — but only warns for text it could not parse, since an
 * absent file is an ordinary "this agent isn't provisioned here" answer.
 */
export function parseSwitchAgentCredentials(
  raw: string | null,
  log: CredentialsLogger
): SwitchAgentCredentials | null {
  if (raw === null) return null;

  let env: ClaudeSettingsEnv | undefined;
  try {
    env = (JSON.parse(raw) as { env?: ClaudeSettingsEnv })?.env;
  } catch (error) {
    log.warn('switch-rooms: failed to parse Claude settings file for credentials', {
      error: error instanceof Error ? error.message : String(error),
    });
    return null;
  }

  if (!env) return null;

  const agentId = asNonEmptyString(env.SWITCH_AGENT_ID);
  const apiEndpoint = asNonEmptyString(env.SWITCH_API_ENDPOINT);
  const token = asNonEmptyString(env.SWITCH_API_TOKEN);
  if (!agentId || !apiEndpoint || !token) return null;

  return { agentId, apiEndpoint, token };
}
