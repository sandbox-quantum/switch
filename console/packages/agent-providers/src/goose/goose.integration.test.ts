import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { checkAcpSignIn } from '../acp/acp-adapter';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createGooseAdapter, gooseAcp } from './goose-adapter';

// The harness hands the CLI a minimal environment, so a provider and model set
// in the shell (GOOSE_PROVIDER, GOOSE_MODEL) and that provider's key would not
// reach it. Without them Goose reads its own config. A headless machine has no
// keyring to read the provider's key from, so the keyring is off either way.
const env: Record<string, string> = {
  ...Object.fromEntries(
    Object.entries(process.env).filter(
      (entry): entry is [string, string] =>
        entry[1] !== undefined &&
        ((gooseAcp.inheritEnv ?? []).includes(entry[0]) || entry[0].endsWith('_API_KEY'))
    )
  ),
  GOOSE_DISABLE_KEYRING: '1',
};

describeConformance('goose', {
  createAdapter: async () => createGooseAdapter(),
  skip: {
    'user-input':
      'Goose 1.57.0 asks through ACP form elicitation; the generic ACP client does not advertise it (hooks set userInput: false). Verified 2026-11-04.',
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
