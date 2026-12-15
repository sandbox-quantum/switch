import { spawnSync } from 'node:child_process';
import { homedir, tmpdir } from 'node:os';
import { checkAcpSignIn } from '../acp/acp-adapter';
import { PROVIDER_ENV_VARS } from '../host/agent-env';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createMistralVibeAdapter, mistralVibeAcp } from './mistral-vibe-acp';

/**
 * The provider variables a session host passes on (a Mistral key, `VIBE_HOME`,
 * the key of a provider Vibe's config names), passed on here too because the
 * harness gives the CLI a minimal environment.
 */
const env = Object.fromEntries(
  PROVIDER_ENV_VARS.flatMap((key) => (process.env[key] ? [[key, process.env[key]!]] : []))
);

describeConformance('mistral-vibe', {
  createAdapter: async () => createMistralVibeAdapter(),
  unavailableReason: async () => {
    const probe = spawnSync('vibe-acp', ['--version'], { encoding: 'utf8' });
    if (probe.error || probe.status !== 0) return 'the vibe-acp binary is not on PATH';
    const signIn = await checkAcpSignIn(mistralVibeAcp, {
      binaryPath: 'vibe-acp',
      cwd: tmpdir(),
      env: { PATH: process.env.PATH ?? '', HOME: homedir(), ...env },
    });
    return signIn.status === 'authenticated' ? null : signIn.message;
  },
  mcpServers: { echo: echoMcpServerSpec() },
  env,
});
