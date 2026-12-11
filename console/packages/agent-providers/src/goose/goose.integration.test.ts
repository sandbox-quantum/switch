import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { checkAcpSignIn } from '../acp/acp-adapter';
import { AGENT_ENV_VARS } from '../host/agent-env';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createGooseAdapter, gooseAcp } from './goose-adapter';

/**
 * The harness hands the CLI a minimal environment, so what a host would pass
 * Goose is passed through from the shell: the model providers' keys and cloud
 * credentials (AWS's for Bedrock, say) and Goose's own variables. A headless
 * machine has no keyring to read the provider's key from, so the keyring is
 * off either way.
 */
const INHERITED = new Set([...AGENT_ENV_VARS, ...(gooseAcp.inheritEnv ?? [])]);
const env: Record<string, string> = {
  ...Object.fromEntries(
    Object.entries(process.env).filter(
      (entry): entry is [string, string] =>
        entry[1] !== undefined && (INHERITED.has(entry[0]) || entry[0].endsWith('_API_KEY'))
    )
  ),
  GOOSE_DISABLE_KEYRING: '1',
};

describeConformance('goose', {
  createAdapter: async () => createGooseAdapter(),
  skip: {
    'user-input':
      'Goose asks through ACP form elicitation; the generic ACP client does not advertise it (hooks set userInput: false). Verified on 1.57.0 (2026-11-04) and in 1.62.0 (2026-12-09).',
  },
  unavailableReason: async () => {
    const probe = spawnSync('goose', ['--version'], { encoding: 'utf8' });
    if (probe.error || probe.status !== 0) return 'the goose binary is not on PATH';
    const signIn = await checkAcpSignIn(gooseAcp, {
      binaryPath: 'goose',
      cwd: tmpdir(),
      env: { PATH: process.env.PATH ?? '', HOME: process.env.HOME ?? '', ...env },
    });
    return signIn.status === 'authenticated'
      ? null
      : `goose's sign-in check says ${signIn.status}: ${signIn.message}`;
  },
  mcpServers: { echo: echoMcpServerSpec() },
  env,
});
