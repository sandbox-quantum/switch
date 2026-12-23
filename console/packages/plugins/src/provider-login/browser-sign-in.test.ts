import { execFileSync } from 'node:child_process';
import { chmod, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  browserSignInCli,
  type BrowserSignInProvider,
  kiroLoginArgs,
  type SignInPage,
  startBrowserSignIn,
} from './browser-sign-in';

const TOKEN = `sk-ant-oat01-${'a'.repeat(40)}AA`;

/** Stands in for `claude setup-token`: a link, a prompt, and a token once a code is typed. */
const FAKE_CLAUDE = `#!/bin/sh
[ -t 0 ] || { echo "not a terminal"; exit 3; }
printf 'Opening https://claude.ai/oauth/authorize?redirect_uri=http%%3A%%2F%%2Flocalhost%%3A49775%%2Fcallback&x=0\\n'
printf "Browser didn't open? Use the URL below\\n"
printf '\\033]8;id=1;https://claude.ai/oauth/authorize?code=true&x=1\\007https://claude.ai/oauth/authorize?code=true&x=1\\033]8;;\\007\\n'
printf ' Paste code here if prompted > '
read code
[ "$code" = "good#code" ] || { echo "OAuth error: invalid code"; echo "Press Enter to retry"; read again; exit 1; }
printf '\\nYour OAuth token (valid for 1 year):\\n\\n${TOKEN}\\n'
`;

/** Stands in for `codex login --device-auth`: a page, a code, then auth.json. */
const FAKE_CODEX = `#!/bin/sh
printf 'Open this link\\n   \\033[94mhttps://auth.openai.com/codex/device\\033[0m\\n'
printf '2. Enter this one-time code\\n   \\033[94mABCD-EFGHI\\033[0m\\n'
[ "$FAKE_CODEX_FAIL" = 1 ] && { echo "Error: device code expired"; exit 1; }
sleep 0.2
printf '{"tokens":{"id_token":"x"}}' > "$CODEX_HOME/auth.json"
`;

/** Stands in for `opencode auth login` with ChatGPT's device code: a page, a code, then auth.json. */
const FAKE_OPENCODE = `#!/bin/sh
[ "$*" = "auth login --pure --provider openai --method ChatGPT Pro/Plus (headless)" ] || { echo "bad args: $*"; exit 2; }
printf '\\342\\224\\214  Add credential\\n\\342\\224\\202\\n\\342\\227\\217  Go to: https://auth.openai.com/codex/device\\n\\342\\224\\202\\n\\342\\227\\217  Enter code: 4W8Z-KL1KB\\n'
printf '\\033[999D\\033[J  Waiting for authorization'
[ "$FAKE_FAIL" = 1 ] && { printf '\\n  Failed to authorize\\n'; exit 0; }
mkdir -p "$XDG_DATA_HOME/opencode"
printf '{"openai":{"type":"oauth","refresh":"r","access":"a","expires":1}}' > "$XDG_DATA_HOME/opencode/auth.json"
`;

/** Stands in for `agent login`: a page, polled until signed in; it keeps the login itself. */
const FAKE_CURSOR = `#!/bin/sh
[ "$NO_OPEN_BROWSER" = 1 ] || { echo "would open a browser"; exit 2; }
echo "Waiting for browser authentication..."
echo "Open a browser and navigate to this link: https://cursor.com/loginDeepControl?challenge=c&uuid=u&mode=login&redirectTarget=cli"
sleep 0.2
[ "$FAKE_FAIL" = 1 ] && { echo "Login failed: expired"; exit 1; }
if [ "$FAKE_WRITE" = 1 ]; then
  [ "$AGENT_CLI_CREDENTIAL_STORE" = file ] || { echo "would use a keyring"; exit 2; }
  [ -z "$XDG_CONFIG_HOME" ] || { echo "an XDG folder of the machine's"; exit 2; }
  mkdir -p "$HOME/.config/cursor" "$HOME/.cursor"
  printf '{"accessToken":"at","refreshToken":"rt"}' > "$HOME/.config/cursor/auth.json"
  [ "$FAKE_TEAM" = 1 ] && printf '{"version":1,"permissions":{"allow":[]},"authInfo":{"teamId":42,"activeTeamId":42}}' > "$HOME/.cursor/cli-config.json"
fi
echo "Login successful!"
`;

/**
 * Stands in for Grok Build's `grok login --device-code`, as 1.0.106 prints it
 * where it can't open a browser: an xAI page with the code in its address,
 * the code again to confirm there, then a wait; it keeps the login itself.
 */
const FAKE_GROK = `#!/bin/sh
[ "$*" = "login --device-code" ] || { echo "bad args: $*"; exit 2; }
[ -z "$XAI_API_KEY" ] || { echo "signed in with a key instead"; exit 2; }
printf '\\nTo sign in, open this URL in your browser:\\n\\n  https://accounts.x.ai/oauth2/device?user_code=ABCD-EFGH\\n\\n'
printf '  (Could not open browser automatically \\342\\200\\224 open the URL above manually.)\\n\\n'
printf 'Confirm this code in your browser:\\n\\n  ABCD-EFGH\\n\\n'
printf "\\033[90mOnly continue with a code you requested. Don't share it with anyone.\\033[0m\\n\\nWaiting for authorization...\\n"
sleep 0.2
[ "$FAKE_FAIL" = 1 ] && { echo "Error: device code expired"; exit 1; }
echo "Signed in."
`;

/** Stands in for `agy acp --login`: a Google page, a pasted code read as a line; it keeps the login itself. */
const FAKE_AGY = `#!/bin/sh
[ "$*" = "acp --login" ] || { echo "bad args: $*"; exit 2; }
printf 'Open this link in a browser to log in with Google:\\n\\n  https://accounts.google.com/o/oauth2/auth?client_id=x&redirect_uri=https%%3A%%2F%%2Fantigravity.google%%2Foauth-callback\\n\\n'
printf 'Then paste the authorization code, or the full URL of the page you land on, and press Enter:\\n'
read code
[ "$code" = "4/good" ] || { echo "couldn't log in: token exchange failed: invalid_grant"; exit 1; }
if [ "$FAKE_WRITE" = 1 ]; then
  mkdir -p "$HOME/.gemini/antigravity-cli"
  printf '{"refresh_token":"rt"}' > "$HOME/.gemini/antigravity-cli/antigravity-oauth-token"
fi
echo "Authenticated as someone"
`;

/**
 * Stands in for `kiro-cli login --use-device-flow`: the page and code 3.10.0
 * prints, its spinner, then it keeps the login itself. Like Kiro, it refuses
 * to start while a KIRO_API_KEY is set.
 */
const FAKE_KIRO = `#!/bin/sh
[ "$*" = "login --use-device-flow" ] || { echo "bad args: $*"; exit 2; }
[ -z "$KIRO_API_KEY" ] || { echo "error: Already authenticated via KIRO_API_KEY. To logout unset KIRO_API_KEY"; exit 1; }
printf '\\nConfirm the following code in the browser\\nCode: WXYZ-ABCD\\n\\n'
printf 'Open this URL: https://view.awsapps.com/start/#/device?user_code=WXYZ-ABCD\\n'
printf '\\033[?25l Logging in...'
sleep 0.2
[ "$FAKE_FAIL" = 1 ] && { printf '\\nerror: the device code expired\\n'; exit 1; }
printf '\\nLogged in successfully\\n'
`;

/**
 * Stands in for Kiro 3.10.0's social device sign-in, `kiro-cli login --social
 * google --use-device-flow`, in the words its binary holds for it; the code's
 * shape is not one a device code usually has. It writes the arguments it got.
 */
const FAKE_KIRO_SOCIAL = `#!/bin/sh
printf '%s\\n' "$*" > "$(dirname "$0")/kiro-args"
printf 'Starting social device flow login for Google\\n'
printf 'To sign in with Google, visit:\\nhttps://app.kiro.dev/signin/device\\nAnd confirm the code: K7Q2M9\\n'
sleep 0.2
printf 'Signed in with Google\\n'
`;

/**
 * Stands in for `copilot login --device-code` (1.0.124): GitHub's page and a
 * code, then the token in `config.json` when its settings allow plain text.
 */
const FAKE_COPILOT = `#!/bin/sh
[ "$*" = "login --device-code" ] || { echo "bad args: $*"; exit 2; }
[ -z "$GH_TOKEN$GITHUB_TOKEN$COPILOT_GITHUB_TOKEN" ] || { echo "a token of the machine's"; exit 2; }
if [ -n "$FAKE_REFUSE_ONCE" ] && [ ! -e "$FAKE_REFUSE_ONCE" ]; then
  : > "$FAKE_REFUSE_ONCE"
  echo "Login failed: Error: Failed to request device code: Bad Request"
  exit 1
fi
echo "To authenticate, visit https://github.com/login/device and enter code ABCD-1234"
echo "Waiting for authorization..."
sleep 0.2
if ! grep -q '"storeTokenPlaintext":true' "$COPILOT_HOME/settings.json"; then
  echo "Login succeeded, but the token was not saved. Install a system keychain or rerun login and accept plaintext storage."
  exit 0
fi
[ "$FAKE_FAIL" = 1 ] && { echo "Login failed: Error: expired_token"; exit 1; }
cat > "$COPILOT_HOME/config.json" <<'JSON'
// User settings belong in settings.json.
// This file is managed automatically.
{
  "authTokens": { "https://github.com:octocat": { "token": "token-placeholder" } },
  "loggedInUsers": [{ "host": "https://github.com", "login": "octocat", "kind": "githubDotCom" }],
  "lastLoggedInUser": { "host": "https://github.com", "login": "octocat" }
}
JSON
echo "Signed in successfully as octocat."
`;

let dir: string;

beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), 'browser-sign-in-test-'));
});

afterEach(async () => {
  delete process.env.FAKE_CODEX_FAIL;
  delete process.env.FAKE_FAIL;
  delete process.env.FAKE_REFUSE_ONCE;
  await rm(dir, { recursive: true, force: true });
});

async function fake(name: string, script: string): Promise<string> {
  const path = join(dir, name);
  await writeFile(path, script);
  await chmod(path, 0o755);
  return path;
}

function start(
  provider: BrowserSignInProvider,
  binaryPath: string,
  timeoutMs = 20_000,
  options: { keepLoginFiles?: boolean; env?: Record<string, string> } = {}
) {
  const pages: SignInPage[] = [];
  const signIn = startBrowserSignIn({
    provider,
    binaryPath,
    timeoutMs,
    signal: new AbortController().signal,
    onPage: (page) => pages.push(page),
    ...options,
  });
  return { signIn, pages };
}

async function until(check: () => boolean): Promise<void> {
  for (let i = 0; i < 800 && !check(); i++) await new Promise((r) => setTimeout(r, 25));
  expect(check()).toBe(true);
}

const unix = process.platform === 'linux' || process.platform === 'darwin';

// Starting a CLI under a terminal is slow on a loaded machine.
describe.runIf(unix)('startBrowserSignIn', { timeout: 30_000 }, () => {
  it('signs Claude Code in under a terminal: the link, the pasted code, the token', async () => {
    const { signIn, pages } = start('claude', await fake('claude', FAKE_CLAUDE));
    await until(() => pages.at(-1)?.needsCode === true);
    expect(pages.at(-1)).toEqual({
      url: 'https://claude.ai/oauth/authorize?code=true&x=1',
      userCode: null,
      needsCode: true,
    });
    signIn.enterCode('  good#code ');
    await expect(signIn.done).resolves.toEqual({ kind: 'setup-token', credential: TOKEN });
  });

  it("fails with the CLI's last lines, the code typed left out, when it gives no token", async () => {
    const { signIn, pages } = start('claude', await fake('claude', FAKE_CLAUDE));
    await until(() => pages.length > 0);
    signIn.enterCode('bad-code');
    const error = await signIn.done.then(
      () => null,
      (caught: Error) => caught
    );
    expect(error?.message).toContain('did not take the code: OAuth error: invalid code');
    expect(error?.message).not.toContain('bad-code');
  });

  it('signs Codex in by device code and reads the auth.json it wrote', async () => {
    const { signIn, pages } = start('codex', await fake('codex', FAKE_CODEX));
    await expect(signIn.done).resolves.toEqual({
      kind: 'auth-json',
      credential: '{"tokens":{"id_token":"x"}}',
    });
    expect(pages).toEqual([
      { url: 'https://auth.openai.com/codex/device', userCode: 'ABCD-EFGHI', needsCode: false },
    ]);
  });

  it("signs Pi and Cline in to ChatGPT with Codex's sign-in, ending with its auth.json", async () => {
    for (const provider of ['pi', 'cline'] as const) {
      expect(browserSignInCli(provider)).toBe('codex');
      const { signIn, pages } = start(provider, await fake('codex', FAKE_CODEX));
      await expect(signIn.done).resolves.toEqual({
        kind: 'auth-json',
        credential: '{"tokens":{"id_token":"x"}}',
      });
      expect(pages).toEqual([
        { url: 'https://auth.openai.com/codex/device', userCode: 'ABCD-EFGHI', needsCode: false },
      ]);
    }
    expect(browserSignInCli('claude')).toBe('claude');
  });

  it('fails when Codex ends without signing in', async () => {
    process.env.FAKE_CODEX_FAIL = '1';
    const { signIn } = start('codex', await fake('codex', FAKE_CODEX));
    await expect(signIn.done).rejects.toThrow(/without signing in[\s\S]*device code expired/);
  });

  it("reads Copilot's own failure words for Copilot alone: Codex saying them is not run again", async () => {
    const count = join(dir, 'runs');
    const codex = `#!/bin/sh
echo run >> "${count}"
echo "Login failed: Error: Failed to request device code: Bad Request"
exit 1
`;
    const { signIn } = start('codex', await fake('codex', codex));
    await expect(signIn.done).rejects.toThrow(/without signing in[\s\S]*Bad Request/);
    expect(execFileSync('cat', [count], { encoding: 'utf8' }).trim().split('\n')).toEqual(['run']);
  });

  it('signs OpenCode in to ChatGPT by device code and reads the auth.json it wrote', async () => {
    const { signIn, pages } = start('opencode', await fake('opencode', FAKE_OPENCODE));
    await expect(signIn.done).resolves.toEqual({
      kind: 'auth-json',
      credential: '{"openai":{"type":"oauth","refresh":"r","access":"a","expires":1}}',
    });
    expect(pages).toEqual([
      { url: 'https://auth.openai.com/codex/device', userCode: '4W8Z-KL1KB', needsCode: false },
    ]);
  });

  it('fails when OpenCode ends saying nothing but saving no sign-in', async () => {
    process.env.FAKE_FAIL = '1';
    const { signIn } = start('opencode', await fake('opencode', FAKE_OPENCODE));
    await expect(signIn.done).rejects.toThrow(/wrote no sign-in file/);
  });

  it('signs Copilot in by device code with a home of its own, and ends with the token it kept there', async () => {
    process.env.GH_TOKEN = 'a-token-of-the-machines';
    try {
      const { signIn, pages } = start('copilot', await fake('copilot', FAKE_COPILOT));
      await expect(signIn.done).resolves.toEqual({
        kind: 'api-key',
        credential: 'token-placeholder',
      });
      expect(pages).toEqual([
        { url: 'https://github.com/login/device', userCode: 'ABCD-1234', needsCode: false },
      ]);
    } finally {
      delete process.env.GH_TOKEN;
    }
  });

  it('ends in the token on a Switch Cloud box too, where nothing of it is kept in files', async () => {
    const { signIn } = start('copilot', await fake('copilot', FAKE_COPILOT), 20_000, {
      keepLoginFiles: true,
    });
    await expect(signIn.done).resolves.toEqual({
      kind: 'api-key',
      credential: 'token-placeholder',
    });
  });

  it('asks GitHub for a device code once more when it refuses the first request', async () => {
    process.env.FAKE_REFUSE_ONCE = join(dir, 'refused-once');
    const { signIn, pages } = start('copilot', await fake('copilot', FAKE_COPILOT));
    await expect(signIn.done).resolves.toMatchObject({ kind: 'api-key' });
    expect(pages.map((page) => page.userCode)).toEqual(['ABCD-1234']);
  });

  it('fails when Copilot ends without signing in', async () => {
    process.env.FAKE_FAIL = '1';
    const { signIn } = start('copilot', await fake('copilot', FAKE_COPILOT));
    await expect(signIn.done).rejects.toThrow(/without signing in[\s\S]*expired_token/);
  });

  it('fails, saying so, when Copilot signs in but keeps no token', async () => {
    const notSaved = FAKE_COPILOT.replace(
      'if ! grep -q \'"storeTokenPlaintext":true\' "$COPILOT_HOME/settings.json"; then',
      'if true; then'
    );
    const { signIn } = start('copilot', await fake('copilot', notSaved));
    await expect(signIn.done).rejects.toThrow(/signed in but kept no token[\s\S]*not saved/);
  });

  it('says in short when Meta turns a Muse sign-in down for want of a payment method', async () => {
    // As `muse login` 1.4.28 was seen to end on an account with none: signed in, then logged out.
    const fakeMuse = `#!/bin/sh
[ "$*" = "login" ] || { echo "bad args: $*"; exit 2; }
echo "Open https://www.meta.ai/device and enter code ABCD-1234"
sleep 0.2
echo "Muse Code requires a payment method — subscribe at https://accountscenter.meta.com/muse_code/?ep=no_payg, then log in again"
exit 1
`;
    const { signIn } = start('muse', await fake('muse', fakeMuse));
    await expect(signIn.done).rejects.toThrow(
      'Meta needs a payment method on this account for Muse Code. Add one at https://accountscenter.meta.com/muse_code/?ep=no_payg, then sign in again.'
    );
  });

  it('signs Cursor in on the machine itself: its page, then the CLI keeps the login', async () => {
    const { signIn, pages } = start('cursor', await fake('agent', FAKE_CURSOR));
    await expect(signIn.done).resolves.toEqual({ kind: 'kept-on-machine' });
    expect(pages).toEqual([
      {
        url: 'https://cursor.com/loginDeepControl?challenge=c&uuid=u&mode=login&redirectTarget=cli',
        userCode: null,
        needsCode: false,
      },
    ]);
  });

  it('ends a Cursor sign-in with the login file it wrote in a home of its own, when asked', async () => {
    const { signIn } = start('cursor', await fake('agent', FAKE_CURSOR), 20_000, {
      keepLoginFiles: true,
      env: { FAKE_WRITE: '1' },
    });
    await expect(signIn.done).resolves.toEqual({
      kind: 'login-files',
      files: { '.config/cursor/auth.json': '{"accessToken":"at","refreshToken":"rt"}' },
    });
  });

  it('keeps the account and team the Cursor sign-in chose, and none of its other settings', async () => {
    const { signIn } = start('cursor', await fake('agent', FAKE_CURSOR), 20_000, {
      keepLoginFiles: true,
      env: { FAKE_WRITE: '1', FAKE_TEAM: '1' },
    });
    await expect(signIn.done).resolves.toEqual({
      kind: 'login-files',
      files: {
        '.config/cursor/auth.json': '{"accessToken":"at","refreshToken":"rt"}',
        '.cursor/cli-config.json': '{"authInfo":{"teamId":42,"activeTeamId":42}}',
      },
    });
  });

  it('fails a Cursor sign-in asked for its login file when it wrote none', async () => {
    const { signIn } = start('cursor', await fake('agent', FAKE_CURSOR), 20_000, {
      keepLoginFiles: true,
    });
    await expect(signIn.done).rejects.toThrow(
      /agent login signed in but wrote no login at ~\/\.config\/cursor\/auth\.json/
    );
  });

  it('fails when Cursor ends without signing in', async () => {
    process.env.FAKE_FAIL = '1';
    const { signIn } = start('cursor', await fake('agent', FAKE_CURSOR));
    await expect(signIn.done).rejects.toThrow(/agent login ended \(exit 1\)[\s\S]*expired/);
  });

  describe('with grok_build on', () => {
    beforeEach(() => {
      setGrokBuildEnabled(true);
    });
    afterEach(() => {
      setGrokBuildEnabled(false);
    });

    it('signs Grok Build in on the machine itself by device code: its page and code, then its own login', async () => {
      process.env.XAI_API_KEY = 'xai-inherited';
      try {
        const { signIn, pages } = start('cursor', await fake('grok', FAKE_GROK));
        await expect(signIn.done).resolves.toEqual({ kind: 'kept-on-machine' });
        expect(pages).toEqual([
          {
            url: 'https://accounts.x.ai/oauth2/device?user_code=ABCD-EFGH',
            userCode: 'ABCD-EFGH',
            needsCode: false,
          },
        ]);
      } finally {
        delete process.env.XAI_API_KEY;
      }
    });

    it('fails when Grok Build ends without signing in', async () => {
      process.env.FAKE_FAIL = '1';
      const { signIn } = start('cursor', await fake('grok', FAKE_GROK));
      await expect(signIn.done).rejects.toThrow(/grok login ended \(exit 1\)[\s\S]*expired/);
    });

    it("refuses to keep Grok Build's login files, which a box's agents don't read yet", async () => {
      const { signIn } = start('cursor', await fake('grok', FAKE_GROK), 20_000, {
        keepLoginFiles: true,
      });
      await expect(signIn.done).rejects.toThrow(/xAI API key/);
    });
  });

  it('signs a CLI named grok in as Cursor’s CLI with grok_build off, as before', async () => {
    const { signIn, pages } = start('cursor', await fake('grok', FAKE_CURSOR));
    await expect(signIn.done).resolves.toEqual({ kind: 'kept-on-machine' });
    expect(pages.at(-1)?.needsCode).toBe(false);
  });

  it('signs Kiro in on the machine itself by device flow, with no KIRO_API_KEY in the way', async () => {
    const before = process.env.KIRO_API_KEY;
    process.env.KIRO_API_KEY = 'synthetic-key';
    try {
      const { signIn, pages } = start('kiro', await fake('kiro-cli', FAKE_KIRO));
      await expect(signIn.done).resolves.toEqual({ kind: 'kept-on-machine' });
      expect(pages).toEqual([
        {
          url: 'https://view.awsapps.com/start/#/device?user_code=WXYZ-ABCD',
          userCode: 'WXYZ-ABCD',
          needsCode: false,
        },
      ]);
    } finally {
      if (before === undefined) delete process.env.KIRO_API_KEY;
      else process.env.KIRO_API_KEY = before;
    }
  });

  it('signs Kiro in with the account chosen: Google by its social device flow', async () => {
    const binary = await fake('kiro-cli', FAKE_KIRO_SOCIAL);
    const pages: SignInPage[] = [];
    const signIn = startBrowserSignIn({
      provider: 'kiro',
      binaryPath: binary,
      timeoutMs: 20_000,
      signal: new AbortController().signal,
      onPage: (page) => pages.push(page),
      kiro: { via: 'google' },
    });
    await expect(signIn.done).resolves.toEqual({ kind: 'kept-on-machine' });
    expect(pages.at(-1)).toEqual({
      url: 'https://app.kiro.dev/signin/device',
      userCode: 'K7Q2M9',
      needsCode: false,
    });
    expect(execFileSync('cat', [join(binary, '..', 'kiro-args')], { encoding: 'utf8' })).toBe(
      'login --social google --use-device-flow\n'
    );
  });

  it('gives kiro-cli login the flags of each account it offers, by device flow', () => {
    expect(kiroLoginArgs(undefined)).toEqual(['login', '--use-device-flow']);
    expect(kiroLoginArgs({ via: 'builder-id' })).toEqual([
      'login',
      '--license',
      'free',
      '--use-device-flow',
    ]);
    expect(kiroLoginArgs({ via: 'github' })).toEqual([
      'login',
      '--social',
      'github',
      '--use-device-flow',
    ]);
    expect(
      kiroLoginArgs({
        via: 'identity-center',
        startUrl: ' https://example-org.awsapps.com/start ',
        region: 'eu-west-1',
      })
    ).toEqual([
      'login',
      '--license',
      'pro',
      '--identity-provider',
      'https://example-org.awsapps.com/start',
      '--region',
      'eu-west-1',
      '--use-device-flow',
    ]);
    const idc = (startUrl: string, region: string) => () =>
      kiroLoginArgs({ via: 'identity-center', startUrl, region });
    expect(idc('http://example-org.awsapps.com/start', 'eu-west-1')).toThrow(/https/);
    expect(idc('not a url', 'eu-west-1')).toThrow(/not a web address/);
    expect(idc('https://example-org.awsapps.com/start', '')).toThrow(/region/);
    expect(idc('https://example-org.awsapps.com/start', 'eu-west-1; rm')).toThrow(/region/);
  });

  it('refuses a Kiro Identity Center sign-in it would start with a bad region, running nothing', async () => {
    const binary = await fake('kiro-cli', FAKE_KIRO_SOCIAL);
    const signIn = startBrowserSignIn({
      provider: 'kiro',
      binaryPath: binary,
      timeoutMs: 20_000,
      signal: new AbortController().signal,
      onPage: () => {},
      kiro: {
        via: 'identity-center',
        startUrl: 'https://example-org.awsapps.com/start',
        region: 'x',
      },
    });
    await expect(signIn.done).rejects.toThrow(/not an AWS region/);
  });

  it('fails when Kiro ends without signing in', async () => {
    process.env.FAKE_FAIL = '1';
    const { signIn } = start('kiro', await fake('kiro-cli', FAKE_KIRO));
    await expect(signIn.done).rejects.toThrow(
      /kiro-cli login --use-device-flow ended \(exit 1\)[\s\S]*device code expired/
    );
  });

  it('signs Antigravity in on the machine itself with the code pasted back as a line', async () => {
    const { signIn, pages } = start('antigravity', await fake('agy', FAKE_AGY));
    await until(() => pages.at(-1)?.needsCode === true);
    expect(pages.at(-1)).toEqual({
      url: 'https://accounts.google.com/o/oauth2/auth?client_id=x&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback',
      userCode: null,
      needsCode: true,
    });
    signIn.enterCode('4/good');
    await expect(signIn.done).resolves.toEqual({ kind: 'kept-on-machine' });
  });

  it('ends an Antigravity sign-in with the token file it wrote in a home of its own, when asked', async () => {
    const { signIn, pages } = start('antigravity', await fake('agy', FAKE_AGY), 20_000, {
      keepLoginFiles: true,
      env: { FAKE_WRITE: '1' },
    });
    await until(() => pages.at(-1)?.needsCode === true);
    signIn.enterCode('4/good');
    await expect(signIn.done).resolves.toEqual({
      kind: 'login-files',
      files: { '.gemini/antigravity-cli/antigravity-oauth-token': '{"refresh_token":"rt"}' },
    });
  });

  it("fails with agy's words, the code left out, when it refuses the code", async () => {
    const { signIn, pages } = start('antigravity', await fake('agy', FAKE_AGY));
    await until(() => pages.length > 0);
    signIn.enterCode('4/bad-code');
    const error = await signIn.done.then(
      () => null,
      (caught: Error) => caught
    );
    expect(error?.message).toContain('invalid_grant');
    expect(error?.message).not.toContain('4/bad-code');
  });

  it('refuses the retired Antigravity ACP wrapper, which agy never reads a sign-in from', async () => {
    const { signIn } = start('antigravity', await fake('antigravity-acp', FAKE_AGY));
    await expect(signIn.done).rejects.toThrow(/needs Google's agy CLI/);
  });

  it('kills a CLI that ignores being told to end', async () => {
    const stubborn = await fake(
      'opencode',
      `#!/bin/sh\ntrap '' TERM\necho "Go to: https://auth.openai.com/codex/device"\necho "Enter code: ABCD-EFGHI"\nwhile :; do sleep 1; done\n`
    );
    const { signIn, pages } = start('opencode', stubborn);
    await until(() => pages.length > 0);
    signIn.cancel('stop');
    await expect(signIn.done).rejects.toThrow('stop');
    // shortcut: proves the group gets SIGKILL by `pgrep`, which assumes no other test runs this path.
    await until(() => {
      try {
        execFileSync('pgrep', ['-f', stubborn]);
        return false;
      } catch {
        return true;
      }
    });
  });

  it('ends a sign-in that is cancelled or runs out of time', async () => {
    const waiting = start('claude', await fake('claude', FAKE_CLAUDE));
    await until(() => waiting.pages.length > 0);
    waiting.signIn.cancel('The sign-in was cancelled.');
    await expect(waiting.signIn.done).rejects.toThrow('The sign-in was cancelled.');
    expect(() => waiting.signIn.enterCode('good#code')).toThrow(/already ended/);

    const slow = start('claude', await fake('claude', FAKE_CLAUDE), 500);
    await expect(slow.signIn.done).rejects.toThrow(/not finished within/);
  });

  it('refuses a code that is not one line', async () => {
    const { signIn, pages } = start('claude', await fake('claude', FAKE_CLAUDE));
    await until(() => pages.length > 0);
    expect(() => signIn.enterCode('a\nb')).toThrow(/not one line/);
    signIn.cancel('done');
    await signIn.done.catch(() => {});
  });

  it('does not interpret shell metacharacters in binaryPath under a terminal', async () => {
    const trickyPath = await fake("claude' ; exit 9 ; '", FAKE_CLAUDE);
    const { signIn, pages } = start('claude', trickyPath);
    await until(() => pages.at(-1)?.needsCode === true);
    signIn.enterCode('good#code');
    await expect(signIn.done).resolves.toEqual({ kind: 'setup-token', credential: TOKEN });

    await fake(
      'script',
      '#!/usr/bin/env python3\nimport os, pty, sys\nos._exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[3:])))\n'
    );
    const originalPlatform = process.platform;
    Object.defineProperty(process, 'platform', { value: 'darwin' });
    try {
      const darwinClaude = await fake("darwin-claude' ; exit 9 ; '", FAKE_CLAUDE);
      const darwinRun = start('claude', darwinClaude, 20_000, {
        env: { PATH: `${dir}:${process.env.PATH ?? ''}` },
      });
      await until(() => darwinRun.pages.at(-1)?.needsCode === true);
      darwinRun.signIn.enterCode('good#code');
      await expect(darwinRun.signIn.done).resolves.toEqual({
        kind: 'setup-token',
        credential: TOKEN,
      });
    } finally {
      Object.defineProperty(process, 'platform', { value: originalPlatform });
    }
  });
});
