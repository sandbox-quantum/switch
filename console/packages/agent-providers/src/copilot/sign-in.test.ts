import { mkdir, mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, expect, it } from 'vitest';
import { writeNodeCli } from '../testing/node-cli';
import { COPILOT_TEST_PROMPT, verifyCopilotSignIn } from './sign-in';

const FIXTURES = join(import.meta.dirname, '../testing/fixtures/sign-in/copilot/1.0.124');

let dir: string;
beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), 'copilot-sign-in-'));
});
afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
});

/** A `copilot` that records how it was run and prints a captured answer. */
async function copilot(answer: string, exitCode: number): Promise<string> {
  return await writeNodeCli(
    dir,
    'copilot',
    `const fs = require('node:fs');
fs.writeFileSync(${JSON.stringify(join(dir, 'ran.json'))}, JSON.stringify({ args: process.argv.slice(2), update: process.env.COPILOT_AUTO_UPDATE }));
const out = ${JSON.stringify(await readFile(join(FIXTURES, `${answer}.stdout`), 'utf8'))};
const id = JSON.parse(out.trim().split('\\n').at(-1)).sessionId;
fs.mkdirSync(require('node:path').join(process.env.COPILOT_HOME, 'session-state', id), { recursive: true });
process.stdout.write(out);
process.exit(${exitCode});`
  );
}

it('sends one prompt with no tools, no instructions of the folder and no update, and reads the answer', async () => {
  const home = join(dir, 'copilot-home');
  await mkdir(home);
  const binaryPath = await copilot('prompt-byok-ok', 0);
  expect(
    await verifyCopilotSignIn({
      binaryPath,
      cwd: dir,
      env: { PATH: process.env.PATH ?? '', COPILOT_HOME: home },
    })
  ).toMatchObject({ status: 'authenticated', message: 'Signed in, and answered a test prompt.' });
  const ran = JSON.parse(await readFile(join(dir, 'ran.json'), 'utf8')) as {
    args: string[];
    update: string;
  };
  expect(ran.update).toBe('false');
  expect(ran.args).toEqual([
    '-p',
    COPILOT_TEST_PROMPT,
    '--output-format',
    'json',
    '--available-tools',
    '--no-custom-instructions',
    '--disable-builtin-mcps',
    '--no-auto-update',
    '--no-ask-user',
    '--log-level',
    'none',
  ]);
  // The session Copilot keeps of the prompt is removed.
  await expect(stat(join(home, 'session-state'))).resolves.toBeTruthy();
  await expect(
    stat(join(home, 'session-state', '70936d34-30a0-4682-81af-799530483f4e'))
  ).rejects.toThrow();
});

it('reads a prompt its model provider refused, from a run that exited 1', async () => {
  const home = join(dir, 'copilot-home');
  await mkdir(home);
  const binaryPath = await copilot('prompt-byok-bad-key', 1);
  expect(
    await verifyCopilotSignIn({
      binaryPath,
      cwd: dir,
      env: { PATH: process.env.PATH ?? '', COPILOT_HOME: home },
    })
  ).toMatchObject({ status: 'unauthenticated' });
});
