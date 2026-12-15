import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  clearDiagnosticSections,
  getDiagnosticLogAttachment,
  redactDiagnosticLog,
  redactSecrets,
  registerDiagnosticSection,
} from './file-logger';

vi.mock('electron', () => ({
  app: {
    exit: vi.fn(),
    getPath: vi.fn(() => '/tmp/switch-console-test'),
    setAppLogsPath: vi.fn(),
  },
}));

/**
 * A Discord-bot-token-shaped fixture, assembled at runtime.
 *
 * Written as a literal it trips GitHub's push protection, which classifies the
 * shape as a Discord Bot Token regardless of the bytes being invented — fair
 * evidence that the rule under test is aimed at the right thing, but not a
 * reason to make the repo unpushable.
 */
const DISCORD_TOKEN_TAIL = 'abcdefghijklmnopqrstuvwxyz1';
const DISCORD_TOKEN_SHAPE = ['MTA5NjE4NzQ5NDI4Nzk0MjA5', 'GhIjKl', DISCORD_TOKEN_TAIL].join('.');

/**
 * A Telegram-bot-token-shaped fixture, assembled at runtime for the same reason
 * as the Discord one: `<bot id>:<hmac>` is matched on sight by push protection
 * and by gitleaks' own telegram-bot-api-token rule.
 */
const TELEGRAM_TOKEN_TAIL = 'AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw';
const TELEGRAM_TOKEN_SHAPE = ['110201543', TELEGRAM_TOKEN_TAIL].join(':');

/**
 * Shaped like a Switch agent key (`secrets.token_urlsafe(32)`: 43 characters
 * of base64url, no prefix) and plainly invented.
 */
const SWITCH_TOKEN_SHAPE = 'FAKEagentTOKENforLOGredactionTESTS0123456-_';

/** One log line as the writer builds it, with `data` holding the structured argument. */
const logLine = (data: unknown) => JSON.stringify({ level: 'info', message: 'x', data: [data] });

describe('redactDiagnosticLog', () => {
  it('redacts common secrets in free-form text', () => {
    const redacted = redactDiagnosticLog(
      [
        'authorization: Bearer abc123',
        'api_key=super-secret-key',
        'token: ghp_123456',
        'password=hunter2',
        'sk-abcdefghijklmnopqrstuvwxyz123456',
      ].join('\n')
    );

    expect(redacted).toContain('authorization: [REDACTED]');
    expect(redacted).toContain('api_key=[REDACTED]');
    expect(redacted).toContain('token: [REDACTED]');
    expect(redacted).toContain('password=[REDACTED]');
    expect(redacted).toContain('[REDACTED_OPENAI_KEY]');
  });

  it('redacts secrets embedded in JSON-quoted values', () => {
    const redacted = redactDiagnosticLog(
      JSON.stringify({
        password: 'hunter2',
        api_key: 'super-secret-key',
        authorization: 'Bearer xyz',
        access_token: 'abc',
      })
    );

    expect(redacted).not.toContain('hunter2');
    expect(redacted).not.toContain('super-secret-key');
    expect(redacted).not.toContain('Bearer xyz');
    expect(redacted).not.toContain('"abc"');
    expect(redacted).toContain('[REDACTED]');
  });

  it('redacts secrets embedded in escaped JSON-in-JSON strings', () => {
    const inner = JSON.stringify({ password: 'hunter2' });
    const outer = JSON.stringify({ message: inner });

    const redacted = redactDiagnosticLog(outer);

    expect(redacted).not.toContain('hunter2');
  });

  it('redacts JSON-quoted secrets containing escape sequences and escaped quotes', () => {
    const direct = JSON.stringify({
      password: 'secret\\123',
      private_key: 'line1\nline2\tindent',
      token: 'prefix"suffix',
      api_key: 'trailing\\',
      safe_field: 'keep-this-value',
    });

    const redactedDirect = redactSecrets(direct);
    expect(redactedDirect).not.toContain('secret');
    expect(redactedDirect).not.toContain('123');
    expect(redactedDirect).not.toContain('line1');
    expect(redactedDirect).not.toContain('line2');
    expect(redactedDirect).not.toContain('prefix');
    expect(redactedDirect).not.toContain('suffix');
    expect(redactedDirect).not.toContain('trailing');
    expect(redactedDirect).toContain('keep-this-value');
    expect(JSON.parse(redactedDirect)).toEqual({
      password: '[REDACTED]',
      private_key: '[REDACTED]',
      token: '[REDACTED]',
      api_key: '[REDACTED]',
      safe_field: 'keep-this-value',
    });

    const nested = JSON.stringify({ message: direct });
    const redactedNested = redactSecrets(nested);
    expect(redactedNested).not.toContain('secret');
    expect(redactedNested).not.toContain('123');
    expect(redactedNested).not.toContain('line1');
    expect(redactedNested).not.toContain('line2');
    expect(redactedNested).not.toContain('prefix');
    expect(redactedNested).not.toContain('suffix');
    expect(redactedNested).not.toContain('trailing');
    expect(redactedNested).toContain('keep-this-value');
  });

  it('redacts quoted key=value and key: value credentials', () => {
    const raw = [
      'password="my_secret"',
      'api_key="secret\\\\with\\\\backslash"',
      'access_token="prefix\\"suffix"',
      "token: 'single_quoted_secret'",
      "client_secret='escaped\\'single'",
      "{'password': 'dict_secret'}",
      'Authorization: Bearer "quoted_bearer_secret"',
      'Cookie: session="quoted_cookie_secret"; csrf=other_cookie',
    ].join('\n');

    const redactedRaw = redactSecrets(raw);
    expect(redactedRaw).not.toContain('my_secret');
    expect(redactedRaw).not.toContain('backslash');
    expect(redactedRaw).not.toContain('prefix');
    expect(redactedRaw).not.toContain('suffix');
    expect(redactedRaw).not.toContain('single_quoted_secret');
    expect(redactedRaw).not.toContain('escaped');
    expect(redactedRaw).not.toContain('dict_secret');
    expect(redactedRaw).not.toContain('quoted_bearer_secret');
    expect(redactedRaw).not.toContain('quoted_cookie_secret');
    expect(redactedRaw).not.toContain('other_cookie');

    const jsonWrapped = JSON.stringify({ message: raw });
    const redactedWrapped = redactSecrets(jsonWrapped);
    expect(redactedWrapped).not.toContain('my_secret');
    expect(redactedWrapped).not.toContain('backslash');
    expect(redactedWrapped).not.toContain('prefix');
    expect(redactedWrapped).not.toContain('suffix');
    expect(redactedWrapped).not.toContain('single_quoted_secret');
    expect(redactedWrapped).not.toContain('escaped');
    expect(redactedWrapped).not.toContain('dict_secret');
    expect(redactedWrapped).not.toContain('quoted_bearer_secret');
    expect(redactedWrapped).not.toContain('quoted_cookie_secret');
    expect(redactedWrapped).not.toContain('other_cookie');
  });

  it('redacts vendor-specific tokens', () => {
    const redacted = redactDiagnosticLog(
      [
        'ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
        'glpat-aaaaaaaaaaaaaaaaaaaa',
        'AKIAABCDEFGHIJKLMNOP',
        'sk_live_aaaaaaaaaaaaaaaaaaaa',
        'sk-ant-aaaaaaaaaaaaaaaaaaaaaaaa',
        'xoxb-redacted-example-token',
        'eyJabcdefgh.eyJabcdefgh.signaturebits',
        'npm_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
      ].join('\n')
    );

    expect(redacted).toContain('[REDACTED_GITHUB_TOKEN]');
    expect(redacted).toContain('[REDACTED_GITLAB_TOKEN]');
    expect(redacted).toContain('[REDACTED_AWS_KEY]');
    expect(redacted).toContain('[REDACTED_STRIPE_KEY]');
    expect(redacted).toContain('[REDACTED_ANTHROPIC_KEY]');
    expect(redacted).toContain('[REDACTED_SLACK_TOKEN]');
    expect(redacted).toContain('[REDACTED_JWT]');
    expect(redacted).toContain('[REDACTED_NPM_TOKEN]');
  });

  it('redacts credentials under qualified key names, not just bare ones', () => {
    // Real config keys are qualified. A bare word boundary before `token` does
    // not match `bot_token`, so these are exactly the spellings that used to
    // slip through — and exactly the ones a bridge config uses (CHOO-1784).
    const redacted = redactDiagnosticLog(
      [
        `bot_token=${DISCORD_TOKEN_SHAPE}`,
        '{"app_token":"xapp-1-A0123-456-secretvalue"}',
        'admin_password: hunter2',
        '{"encryption_private_key":"MIIEpAIBAAKCAQEA"}',
        'client-secret = shhhhhhhh',
      ].join('\n')
    );

    expect(redacted).not.toContain('hunter2');
    expect(redacted).not.toContain('shhhhhhhh');
    expect(redacted).not.toContain('MIIEpAIBAAKCAQEA');
    expect(redacted).not.toContain('secretvalue');
    expect(redacted).not.toContain(DISCORD_TOKEN_TAIL);
  });

  it('redacts a Slack app token and a Discord bot token', () => {
    const redacted = redactDiagnosticLog(
      ['xapp-1-A012BCDEFGH-1234567890123-abcdef', DISCORD_TOKEN_SHAPE].join('\n')
    );

    expect(redacted).toContain('[REDACTED_SLACK_TOKEN]');
    expect(redacted).toContain('[REDACTED_DISCORD_TOKEN]');
  });

  it('redacts a bare Telegram bot token', () => {
    // Structural, like Discord's: a Telegram token carries no vendor prefix, so
    // it has to be caught on shape alone or it reaches the log whenever it is
    // not sitting behind a `bot_token=` key.
    const redacted = redactDiagnosticLog(
      `polling failed for ${TELEGRAM_TOKEN_SHAPE} after 3 attempts`
    );

    expect(redacted).toContain('[REDACTED_TELEGRAM_TOKEN]');
    expect(redacted).not.toContain(TELEGRAM_TOKEN_TAIL);
  });

  it('redacts the token after a Bot auth scheme, not just Bearer', () => {
    // `Authorization: Bot <token>` is Discord's canonical header. Redacting the
    // scheme word and leaving the token behind is worse than useless.
    const redacted = redactDiagnosticLog('Authorization: Bot abcdefghijklmnop');

    expect(redacted).not.toContain('abcdefghijklmnop');
  });

  it.each([
    [
      'an agent token under SWITCH_API_TOKEN',
      logLine({ env: { SWITCH_API_TOKEN: SWITCH_TOKEN_SHAPE } }),
      SWITCH_TOKEN_SHAPE,
    ],
    [
      'an agent token under apiToken',
      logLine({ apiToken: SWITCH_TOKEN_SHAPE }),
      SWITCH_TOKEN_SHAPE,
    ],
    [
      'a bare agent token in a message',
      `{"message":"agent minted ${SWITCH_TOKEN_SHAPE}"}`,
      SWITCH_TOKEN_SHAPE,
    ],
    [
      'an agent token in a query string',
      `{"message":"GET http://h/x?api_token=${SWITCH_TOKEN_SHAPE}"}`,
      SWITCH_TOKEN_SHAPE,
    ],
    ['accessToken', logLine({ accessToken: 'ya29.A0FAKE-access-token-value' }), 'ya29.A0FAKE'],
    ['refreshToken', logLine({ refreshToken: '1//0gFAKErefreshtokenvalue' }), 'FAKErefresh'],
    ['idToken', logLine({ idToken: 'FAKE-id-token-value' }), 'FAKE-id-token'],
    ['sessionToken', logLine({ sessionToken: 'FAKE-session-token-value' }), 'FAKE-session'],
    ['clientSecret', logLine({ clientSecret: 'GOCSPX-FAKEclientsecretvalue' }), 'FAKEclientsecret'],
    ['apiKey', logLine({ apiKey: 'FAKE-api-key-value' }), 'FAKE-api-key'],
    ['privateKey', logLine({ privateKey: 'FAKE-private-key-value' }), 'FAKE-private-key'],
    ['private_key_id', logLine({ private_key_id: 'abc123FAKEkeyid' }), 'abc123FAKEkeyid'],
    ['access_token', logLine({ access_token: 'FAKE_snake_value_123456' }), 'FAKE_snake_value'],
    ['camelCase unquoted', 'refreshToken=FAKE-unquoted-refresh', 'FAKE-unquoted-refresh'],
    [
      'Authorization: Basic',
      '{"message":"sent Authorization: Basic dXNlcjpGQUtFcGFzc3dvcmQ="}',
      'dXNlcjpGQUtFcGFzc3dvcmQ',
    ],
    [
      'a Cookie header',
      '{"message":"Cookie: theme=dark; session=FAKEopaqueSessionValue"}',
      'FAKEopaqueSessionValue',
    ],
    ['a Set-Cookie header', 'Set-Cookie: switch_auth=FAKEopaque; HttpOnly; Path=/', 'FAKEopaque'],
    ['a cookie under a JSON key', logLine({ cookie: 'switch_auth=FAKEopaque' }), 'FAKEopaque'],
  ])('redacts %s, on disk and in the export', (_label, input, secret) => {
    expect(redactSecrets(input)).not.toContain(secret);
    expect(redactDiagnosticLog(input)).not.toContain(secret);
  });

  it('redacts every pair of a cookie header, not only the first', () => {
    const redacted = redactSecrets('Cookie: session=FAKEone; csrf=FAKEtwo');

    expect(redacted).toBe('Cookie: [REDACTED]');
  });

  it('names a bare agent token as one', () => {
    expect(redactSecrets(`token minted: ${SWITCH_TOKEN_SHAPE}.`)).not.toContain(SWITCH_TOKEN_SHAPE);
    expect(redactSecrets(`minted ${SWITCH_TOKEN_SHAPE}`)).toBe('minted [REDACTED_SWITCH_TOKEN]');
  });

  it.each([
    ['a UUID', '123e4567-e89b-12d3-a456-426614174000'],
    ['an event id', 'sw_0123456789abcdef0123456789abcdef'],
    ['a git commit', '0123456789abcdef0123456789abcdef01234567'],
    ['a SHA-256 digest', '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'],
    ['a padded base64 key', 'q0Lr3Zx9Wm2Kp7Vb4Nt6Ys8Hd1Fg5Jc0Qe9Ua3Ri7Ok='],
    ['an old event id', '$q0Lr3Zx9Wm2Kp7Vb4Nt6Ys8Hd1Fg5Jc0Qe9Ua3Ri7Ok'],
    ['a long name with no digit', 'registerSealingKeyWithTheServerAndWaitForIt'],
    ['a longer run', 'q0Lr3Zx9Wm2Kp7Vb4Nt6Ys8Hd1Fg5Jc0Qe9Ua3Ri7OkXyz'],
    ['a path', '/opt/switch/agent-controller/servers/abc/data'],
  ])('leaves %s alone', (_label, value) => {
    expect(redactSecrets(`saw ${value} here`)).toBe(`saw ${value} here`);
  });

  it('leaves an SSH key’s SHA256 fingerprint alone, on disk and in the export', () => {
    // 43 characters of base64 with no padding: a Switch token's shape after the prefix.
    const line = 'host key SHA256:q0Lr3Zx9Wm2Kp7Vb4Nt6Ys8Hd1Fg5Jc0Qe9Ua3Ri7Ok trusted';

    expect(redactSecrets(line)).toBe(line);
    expect(redactDiagnosticLog(line)).toBe(line);
  });

  it('leaves token counts alone', () => {
    const line = 'inputTokens: 123, maxTokens=4096, max_tokens: 2048, tokenCount=5';

    expect(redactSecrets(line)).toBe(line);
    expect(redactSecrets(logLine({ inputTokens: 123, outputTokens: 45 }))).toBe(
      logLine({ inputTokens: 123, outputTokens: 45 })
    );
  });

  it('leaves non-secret keys alone', () => {
    // The qualifier prefix must not turn every underscored key into a secret.
    const redacted = redactDiagnosticLog(
      ['workspace_id=T0123456', 'room_name: design-review', 'agent_id=agent-7'].join('\n')
    );

    expect(redacted).toContain('T0123456');
    expect(redacted).toContain('design-review');
    expect(redacted).toContain('agent-7');
  });

  it('redacts PEM private-key blocks', () => {
    const pem = [
      '-----BEGIN RSA PRIVATE KEY-----',
      'MIIEpAIBAAKCAQEAxyz...',
      '-----END RSA PRIVATE KEY-----',
    ].join('\n');

    expect(redactDiagnosticLog(pem)).toBe('[REDACTED_PEM_BLOCK]');
  });

  it('redacts credentials in non-HTTPS DSNs', () => {
    const redacted = redactDiagnosticLog(
      [
        'postgres://admin:s3cret@db.internal/app',
        'mongodb://user:pass@cluster.example.com',
        'redis://default:topsecret@cache.local:6379',
      ].join('\n')
    );

    expect(redacted).toContain('postgres://[REDACTED_CREDENTIALS]@');
    expect(redacted).toContain('mongodb://[REDACTED_CREDENTIALS]@');
    expect(redacted).toContain('redis://[REDACTED_CREDENTIALS]@');
    expect(redacted).not.toContain('s3cret');
    expect(redacted).not.toContain('topsecret');
  });

  it('redacts common PII while keeping useful path shape', () => {
    const redacted = redactDiagnosticLog(
      [
        'email person@example.com',
        'mac /Users/alice/locations/switch-console',
        'linux /home/bob/work/repo',
        'win C:\\Users\\carol\\repo',
        'ipv4 192.168.1.25',
        'ipv6 2001:0db8:85a3:0000:0000:8a2e:0370:7334',
        'macaddr aa:bb:cc:dd:ee:ff',
        'remote git@github.com',
        'url https://alice:secret@example.com/repo',
      ].join('\n')
    );

    expect(redacted).toContain('[REDACTED_EMAIL]');
    expect(redacted).toContain('/Users/[REDACTED_USER]/locations/switch-console');
    expect(redacted).toContain('/home/[REDACTED_USER]/work/repo');
    expect(redacted).toContain('C:\\Users\\[REDACTED_USER]\\repo');
    expect(redacted).toContain('ipv4 [REDACTED_IP]');
    expect(redacted).toContain('ipv6 [REDACTED_IP]');
    expect(redacted).toContain('macaddr [REDACTED_MAC]');
    expect(redacted).toContain('git@[REDACTED_HOST]');
    expect(redacted).toContain('https://[REDACTED_CREDENTIALS]@example.com/repo');
  });

  it('redacts user home paths in JSON-serialized log lines', () => {
    const serialized = JSON.stringify({
      message: 'Loading profile from C:\\Users\\Alice\\AppData\\Roaming',
      winHome: 'C:\\Users\\Alice',
      macHome: '/Users/alice',
      linuxHome: '/home/bob',
    });

    const redacted = redactDiagnosticLog(serialized);

    expect(redacted).not.toContain('Alice');
    expect(redacted).not.toContain('alice');
    expect(redacted).not.toContain('bob');
    expect(JSON.parse(redacted)).toEqual({
      message: 'Loading profile from C:\\Users\\[REDACTED_USER]\\AppData\\Roaming',
      winHome: 'C:\\Users\\[REDACTED_USER]',
      macHome: '/Users/[REDACTED_USER]',
      linuxHome: '/home/[REDACTED_USER]',
    });

    const nested = JSON.stringify({ payload: serialized });
    const redactedNested = redactDiagnosticLog(nested);
    expect(redactedNested).not.toContain('Alice');
    expect(redactedNested).not.toContain('alice');
    expect(redactedNested).not.toContain('bob');
  });
});

describe('redactSecrets (write path)', () => {
  it.each([
    ['bearer authorization', 'authorization: Bearer abc123', 'abc123'],
    ['api key', 'api_key=super-secret-key', 'super-secret-key'],
    ['github token', 'ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'ghp_a'],
    ['anthropic key', 'sk-ant-aaaaaaaaaaaaaaaaaaaaaaaa', 'sk-ant-a'],
    ['jwt', 'eyJabcdefgh.eyJabcdefgh.signaturebits', 'signaturebits'],
    ['json password', JSON.stringify({ password: 'hunter2' }), 'hunter2'],
  ])('never lets %s reach disk', (_label, input, secret) => {
    const written = redactSecrets(input);

    expect(written).not.toContain(secret);
    expect(written).toContain('REDACTED');
  });

  it('redacts PEM private-key blocks', () => {
    const pem = [
      '-----BEGIN RSA PRIVATE KEY-----',
      'MIIEpAIBAAKCAQEAxyz...',
      '-----END RSA PRIVATE KEY-----',
    ].join('\n');

    expect(redactSecrets(pem)).toBe('[REDACTED_PEM_BLOCK]');
  });

  it.each([
    ['ipv4 address', 'ssh to 192.168.1.25 refused', '192.168.1.25'],
    ['linux home path', 'worktree /home/bob/work/repo missing', '/home/bob/work/repo'],
    ['macos home path', 'worktree /Users/alice/repo missing', '/Users/alice/repo'],
    ['email address', 'signed in as person@example.com', 'person@example.com'],
  ])('keeps %s readable in the local file', (_label, input, retained) => {
    // The local log is the copy the user debugs from; scrubbing the address or
    // path here would delete the very detail a failure report is about. It is
    // removed by redactDiagnosticLog when content actually leaves the machine.
    expect(redactSecrets(input)).toContain(retained);
  });

  it('composes with the export pass, which then removes the rest', () => {
    const line = 'ssh to 192.168.1.25 with token ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';

    const onDisk = redactSecrets(line);
    const exported = redactDiagnosticLog(onDisk);

    expect(onDisk).toContain('192.168.1.25');
    expect(onDisk).not.toContain('ghp_a');
    expect(exported).toContain('[REDACTED_IP]');
    expect(exported).not.toContain('ghp_a');
  });
});

describe('diagnostic sections', () => {
  beforeEach(() => {
    clearDiagnosticSections();
  });

  it('includes a contributed section in the attachment', async () => {
    registerDiagnosticSection('sidecar', async () => 'sidecar said hello');

    const { content } = await getDiagnosticLogAttachment();

    expect(content).toContain('===== sidecar =====');
    expect(content).toContain('sidecar said hello');
  });

  it('redacts contributed sections like everything else', async () => {
    registerDiagnosticSection('sidecar', async () => 'connected from 192.168.1.25');

    const { content } = await getDiagnosticLogAttachment();

    // A section must not become a way around the export scrub.
    expect(content).toContain('[REDACTED_IP]');
    expect(content).not.toContain('192.168.1.25');
  });

  it('reports a failing section rather than omitting it', async () => {
    registerDiagnosticSection('sidecar', async () => {
      throw new Error('host unreachable');
    });

    const { content } = await getDiagnosticLogAttachment();

    // Silence would read as "there was nothing to report" — and an unreachable
    // host is frequently the thing being reported.
    expect(content).toContain('failed to collect');
    expect(content).toContain('host unreachable');
  });

  it('does not let one section block the others', async () => {
    registerDiagnosticSection('slow', () => new Promise<string>(() => {}));
    registerDiagnosticSection('fast', async () => 'collected fine');

    const { content } = await vi.waitFor(() => getDiagnosticLogAttachment(), { timeout: 10_000 });

    expect(content).toContain('collected fine');
    expect(content).toContain('timed out collecting');
  }, 15_000);

  it('omits an empty section entirely', async () => {
    registerDiagnosticSection('empty', async () => '   ');

    const { content } = await getDiagnosticLogAttachment();

    expect(content).not.toContain('===== empty =====');
  });
});
