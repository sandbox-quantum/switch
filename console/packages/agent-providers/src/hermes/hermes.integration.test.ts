import { spawnSync } from 'node:child_process';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createHermesAdapter } from './hermes-acp';

/**
 * Passed through from the shell, since the harness hands the CLI a minimal
 * environment. Hermes runs on the provider its `config.yaml` names, with the
 * key from its `.env` or one of these; `HERMES_HOME` picks another home than
 * ~/.hermes. On Windows, Python also needs the system variables.
 */
const KEYS = [
  ...(process.platform === 'win32'
    ? ['SystemRoot', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'PATHEXT', 'COMSPEC']
    : []),
  'HERMES_HOME',
  'OPENROUTER_API_KEY',
  'ANTHROPIC_API_KEY',
  'OPENAI_API_KEY',
  'OPENAI_BASE_URL',
  'GEMINI_API_KEY',
  'DEEPSEEK_API_KEY',
];

describeConformance('hermes', {
  createAdapter: async () => createHermesAdapter(),
  unavailableReason: async () => {
    const probe = spawnSync('hermes', ['acp', '--check'], {
      encoding: 'utf8',
      shell: process.platform === 'win32',
    });
    return probe.error || probe.status !== 0
      ? 'the Hermes CLI, with its ACP extra, is not on PATH'
      : null;
  },
  skip: {
    'approval-required':
      'Hermes asks only before the commands its own patterns flag, and `echo … > file` is not one: it runs unasked in every mode (Hermes 1.0.0, 2026-12-09). Edit approvals are covered by the unit tests.',
    'approval-declined':
      'Hermes asks only before the commands its own patterns flag, and `echo … > file` is not one: it runs unasked in every mode (Hermes 1.0.0, 2026-12-09). Edit approvals are covered by the unit tests.',
    'user-input':
      "Hermes' ACP toolset (`hermes-acp`) leaves out its `clarify` tool, so the model has no way to ask (Hermes 1.0.0, 2026-12-09).",
  },
  mcpServers: { echo: echoMcpServerSpec() },
  // `HERMES_TEST_MODEL=custom:qwen3-8b-64k`, say; the configured default otherwise.
  ...(process.env.HERMES_TEST_MODEL ? { model: { id: process.env.HERMES_TEST_MODEL } } : {}),
  // A local model spends minutes on Hermes' first prompt.
  ...(process.env.HERMES_TEST_TIMEOUT_MS
    ? { timeoutMs: Number(process.env.HERMES_TEST_TIMEOUT_MS) }
    : {}),
  env: Object.fromEntries(
    KEYS.filter((key) => process.env[key]).map((key) => [key, process.env[key]!])
  ),
});
