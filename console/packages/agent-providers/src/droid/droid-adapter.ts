import { existsSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks, AcpSignInInput } from '../acp/hooks';
import type { AcpToolCall } from '../acp/protocol';
import { execProvider } from '../provider-process';
import { readiness, signInWith, type ProviderReadiness, type SignInCheckInput } from '../readiness';

export const DROID_LOGIN = 'droid';

const AUTH_FILES = ['auth.v2.keyring', 'auth.v2.loginkeychain', 'auth.v2.file'] as const;

export function droidHome(env: Record<string, string | undefined>): string {
  const base =
    env.FACTORY_HOME_OVERRIDE?.trim() || env.HOME?.trim() || env.USERPROFILE?.trim() || homedir();
  return join(base, '.factory');
}

/**
 * Checks whether Factory Droid authentication credentials exist on disk in the .factory directory.
 * Inspects Linux keyring, macOS loginkeychain, and fallback auth file.
 */
export function hasFactoryAuth(env: Record<string, string | undefined>): boolean {
  const dir = droidHome(env);
  return AUTH_FILES.some((file) => {
    try {
      const p = join(dir, file);
      return existsSync(p) && statSync(p).size > 0;
    } catch {
      return false;
    }
  });
}

type DoctorAuth =
  | { kind: 'signed-in' }
  | { kind: 'signed-out' }
  | { kind: 'rejected'; detail: string }
  /** A FACTORY_API_KEY the auth checks alone could not try (they need `connectivity`). */
  | { kind: 'key-untried' }
  | { kind: 'unverified'; reason: string };

function credentialsFound(env: Record<string, string | undefined>): string {
  if (env.FACTORY_API_KEY?.trim()) return 'A Factory API key was given';
  if (hasFactoryAuth(env)) return 'Factory Droid credentials were found';
  return 'No Factory Droid credentials were found';
}

/**
 * Reads `droid doctor --json`: its `auth.verify` check, by the wording of
 * droid 1.5.0 to 1.30.0. Signed out it warns "no usable credentials found
 * (not logged in)". A FACTORY_API_KEY is only tried when connectivity is
 * checked too (1.30.0: "validation was inconclusive because connectivity was
 * not checked"), and then a refused one fails with "the Factory API rejected
 * it". Any other outcome is unverified, saying what doctor said.
 */
export function parseDroidDoctor(stdout: string): DoctorAuth {
  let report: { results?: Array<{ id: string; status: string; detail?: string }> };
  try {
    report = JSON.parse(stdout) as typeof report;
  } catch (error) {
    return {
      kind: 'unverified',
      reason: `droid doctor's output is not JSON (${error instanceof Error ? error.message : String(error)})`,
    };
  }
  const verify = report.results?.find((result) => result.id === 'auth.verify');
  if (!verify) {
    return { kind: 'unverified', reason: "droid doctor's report has no auth.verify check" };
  }
  if (verify.status === 'pass') return { kind: 'signed-in' };
  const detail = verify.detail ?? '';
  if (/not logged in|no usable credentials/i.test(detail)) return { kind: 'signed-out' };
  if (verify.status === 'fail' && /rejected/i.test(detail)) return { kind: 'rejected', detail };
  if (/inconclusive because connectivity was not checked/i.test(detail))
    return { kind: 'key-untried' };
  return {
    kind: 'unverified',
    reason: `droid doctor's auth check reported ${verify.status}: ${detail || 'no detail'}`,
  };
}

/**
 * Asks `droid doctor` whether the stored login or API key works, with the
 * checks named (`auth`, and `connectivity` too to try a key against
 * Factory's API, which costs no credits).
 */
async function doctorAuth(
  binaryPath: string,
  cwd: string,
  env: Record<string, string>,
  checks: string,
  timeout: number
): Promise<DoctorAuth> {
  let stdout: string;
  try {
    stdout = (
      await execProvider(binaryPath, ['doctor', '--checks', checks, '--json'], {
        cwd,
        env,
        timeout,
        maxBuffer: 2 * 1024 * 1024,
      })
    ).stdout;
  } catch (error) {
    // doctor exits 1 when any sub-check fails (an offline WorkOS probe, say)
    // but still writes the full report to stdout.
    const output = (error as { stdout?: unknown }).stdout;
    if (typeof output !== 'string' || !output.trim()) {
      return {
        kind: 'unverified',
        reason: `droid doctor failed: ${error instanceof Error ? error.message : String(error)}`,
      };
    }
    stdout = output;
  }
  return parseDroidDoctor(stdout);
}

function doctorReadiness(probe: DoctorAuth, env: Record<string, string>): ProviderReadiness {
  switch (probe.kind) {
    case 'signed-in':
      return readiness('authenticated', 'Signed in to Factory Droid.');
    case 'signed-out':
      return readiness('unauthenticated', signInWith(DROID_LOGIN));
    case 'rejected':
      return readiness(
        'unauthenticated',
        env.FACTORY_API_KEY?.trim()
          ? "Factory didn't accept the API key it was given. Give it a valid Factory API key."
          : `Factory Droid's sign-in does not work (${probe.detail}). Give it a new FACTORY_API_KEY, or run ${DROID_LOGIN} on this device to sign in.`
      );
    case 'key-untried':
      return readiness(
        'authenticated',
        'Signs in with the FACTORY_API_KEY it was given; Recheck tries it with Factory.'
      );
    case 'unverified':
      return readiness('unknown', `${credentialsFound(env)}, but ${probe.reason}`);
  }
}

/**
 * Tries the login against Factory's API: doctor's auth check with its
 * connectivity checks, which is what it needs to try a FACTORY_API_KEY. It
 * makes no model call, but takes several seconds of network probes, so it is
 * for a login given or rechecked, never a periodic check.
 */
export async function verifyDroidSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  const probe = await doctorAuth(
    input.binaryPath,
    input.cwd,
    input.env,
    'connectivity,auth',
    40000
  );
  return probe.kind === 'key-untried'
    ? readiness(
        'unknown',
        'droid doctor could not try the FACTORY_API_KEY with Factory, even with its connectivity checks.'
      )
    : doctorReadiness(probe, input.env);
}

export const droidAcp: AcpProviderHooks = {
  provider: 'droid',
  label: 'Factory Droid',
  defaultBinary: 'droid',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: ({ binaryPath, env }) => ({
    command: binaryPath,
    args: ['exec', '--output-format', 'acp'],
    env,
  }),
  loginCommand: DROID_LOGIN,
  terminalLogin: true,
  selfUpdateOffEnv: { FACTORY_DROID_AUTO_UPDATE_ENABLED: 'false' },
  inheritEnv: [
    'FACTORY_API_KEY',
    'FACTORY_HOME_OVERRIDE',
    'FACTORY_APPEND_SYSTEM_PROMPT',
    'DBUS_SESSION_BUS_ADDRESS',
    'XDG_RUNTIME_DIR',
  ],
  checkSignIn: async ({ binaryPath, cwd, env }: AcpSignInInput): Promise<ProviderReadiness> =>
    doctorReadiness(await doctorAuth(binaryPath, cwd, env, 'auth', 5000), env),
  verifySignIn: verifyDroidSignIn,
  authMethodId: (env) => (env.FACTORY_API_KEY?.trim() ? 'factory-api-key' : undefined),
  promptCapabilities: {
    image: true,
    embeddedContext: true,
  },
  sessionMode: (runtimeMode) => {
    switch (runtimeMode) {
      case 'full-access':
        return 'auto-high';
      case 'auto':
        return 'auto-medium';
      case 'auto-accept-edits':
        return 'auto-low';
      case 'approval-required':
      default:
        return 'normal';
    }
  },
  mcpServerOf: (toolCall: AcpToolCall): string | undefined => {
    // Verified live from Gate 2.4 echo MCP wire frames:
    // Droid emits toolCall._meta.factory.server and names tools as "${server}___${tool}".
    const meta = toolCall._meta as { factory?: { server?: string } } | undefined;
    if (typeof meta?.factory?.server === 'string') return meta.factory.server;
    const name = (toolCall as { name?: string }).name ?? toolCall.title;
    const match = name?.match(/^(.+?)___/);
    if (match) return match[1];
    return undefined;
  },
};

export function createDroidAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(droidAcp, options);
}
