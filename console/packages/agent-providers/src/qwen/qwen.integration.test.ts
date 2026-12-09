import { spawnSync } from 'node:child_process';
import { checkAcpSignIn } from '../acp/acp-adapter';
import { PROVIDER_ENV_VARS } from '../host/agent-env';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createQwenAdapter, qwenAcp } from './qwen-acp';

/**
 * The provider variables a session host passes on, passed on here too because
 * the harness gives the CLI a minimal environment: Qwen signs in with whichever
 * its settings name (an OpenAI-compatible, Anthropic or Gemini key, DashScope,
 * a Coding Plan).
 */
const env = Object.fromEntries(
  PROVIDER_ENV_VARS.flatMap((key) => (process.env[key] ? [[key, process.env[key]!]] : []))
);

describeConformance('qwen', {
  createAdapter: async () => createQwenAdapter(),
  unavailableReason: async () => {
    const probe = spawnSync('qwen', ['--version'], { encoding: 'utf8' });
    if (probe.error || probe.status !== 0) return 'the qwen binary is not on PATH';
    const signIn = await checkAcpSignIn(qwenAcp, {
      binaryPath: 'qwen',
      cwd: process.cwd(),
      env: { PATH: process.env.PATH ?? '', HOME: process.env.HOME ?? '', ...env },
    });
    return signIn.status === 'authenticated' ? null : `qwen is not signed in: ${signIn.message}`;
  },
  // The model ids depend on the provider Qwen is set up with, so the suite
  // uses the configured one unless QWEN_CONFORMANCE_MODEL names another.
  ...(process.env.QWEN_CONFORMANCE_MODEL
    ? { model: { id: process.env.QWEN_CONFORMANCE_MODEL } }
    : {}),
  mcpServers: { echo: echoMcpServerSpec() },
  env,
});
