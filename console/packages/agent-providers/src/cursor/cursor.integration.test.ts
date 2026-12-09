import { spawnSync } from 'node:child_process';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createCursorAdapter } from './cursor-adapter';

/** Grok Build's `grok` where it is installed, else Cursor's `agent`, as the provider looks for them. */
const binaryPath = ['grok', 'agent'].find(
  (name) => spawnSync(name, ['--version'], { encoding: 'utf8' }).status === 0
);

describeConformance('cursor', {
  createAdapter: async () => createCursorAdapter(binaryPath ? { binaryPath } : {}),
  unavailableReason: async () =>
    binaryPath ? null : 'neither Grok Build (grok) nor the Cursor agent CLI is available',
  skip: {
    'user-input':
      'Installed Cursor default model does not expose AskQuestion in agent or plan mode; protocol handlers are covered with wire-level tests and prose questions with Mattermost.',
  },
  mcpServers: { echo: echoMcpServerSpec() },
  // The harness hands the CLI a minimal environment, so a key in the shell
  // would not reach it and the CLI would fall back to a browser sign-in.
  env: Object.fromEntries(
    ['XAI_API_KEY', 'CURSOR_API_KEY'].flatMap((name) => {
      const value = process.env[name];
      return value ? [[name, value]] : [];
    })
  ),
});
