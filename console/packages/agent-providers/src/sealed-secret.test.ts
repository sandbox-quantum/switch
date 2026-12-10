import { describe, expect, it } from 'vitest';
import {
  generateSealingKeyPair,
  openProviderLogin,
  sealEnvelope,
  sealProviderLogin,
} from './sealed-login';
import {
  DEFAULT_SECRET_SESSION_MAX_SECONDS,
  MAX_SECRET_CIPHERTEXT_BYTES,
  MAX_SECRET_VALUE_BYTES,
  openAgentSecret,
  recordSecretCheck,
  type SecretLease,
  secretLeaseEnded,
  SECRET_OFFLINE_GRACE_MS,
  type SecretScope,
  sealAgentSecret,
  secretDeliveryDeadline,
  secretNameProblem,
  secretOrigin,
  validateSecretScope,
} from './sealed-secret';

const VALUE = 'example-secret-value';
const NOW = new Date('2026-06-01T12:00:00Z');
const EXPECTED = { controllerId: 'controller-1', agentId: 'agent-1' };

const BASE = {
  controllerId: 'controller-1',
  agentId: 'agent-1',
  secretId: 'secret-1',
  name: 'EXAMPLE_API_KEY',
  expiresAt: '2026-07-01T00:00:00Z',
  sessionMaxSeconds: DEFAULT_SECRET_SESSION_MAX_SECONDS,
};
const ENV: SecretScope = { ...BASE, delivery: 'env' };
const FILE: SecretScope = { ...BASE, delivery: 'file', expiresAt: null };
const HIDDEN: SecretScope = {
  ...BASE,
  delivery: 'hidden',
  url: 'https://mcp.example.com/mcp',
  headerName: 'Authorization',
  headerTemplate: 'Bearer {EXAMPLE_API_KEY}',
};

function thrown(run: () => unknown): Error {
  try {
    run();
  } catch (error) {
    return error as Error;
  }
  throw new Error('expected a throw');
}

describe('sealed agent secrets', () => {
  it.each([ENV, FILE, HIDDEN])(
    'opens a $delivery secret for the scope it was sealed for',
    (scope) => {
      const keys = generateSealingKeyPair();
      const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope, value: VALUE });
      expect(sealed.ciphertext).not.toContain(VALUE);
      expect(openAgentSecret({ keys, expected: EXPECTED, scope, sealed, now: NOW })).toBe(VALUE);
    }
  );

  it.each<[string, Partial<SecretScope>]>([
    ['secretId', { secretId: 'secret-2' }],
    ['name', { name: 'OTHER_API_KEY', headerTemplate: 'Bearer {OTHER_API_KEY}' }],
    [
      'delivery',
      { delivery: 'env', url: undefined, headerName: undefined, headerTemplate: undefined },
    ],
    ['expiresAt', { expiresAt: '2026-08-01T00:00:00Z' }],
    ['expiresAt (removed)', { expiresAt: null }],
    ['sessionMaxSeconds', { sessionMaxSeconds: 3600 }],
    ['url', { url: 'https://attacker.example.com/mcp' }],
    ['url path', { url: 'https://mcp.example.com/other' }],
    ['headerName', { headerName: 'X-Api-Key' }],
    ['headerTemplate', { headerTemplate: 'Token {EXAMPLE_API_KEY}' }],
  ])('refuses a scope whose %s changed after sealing', (_field, change) => {
    const keys = generateSealingKeyPair();
    const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: HIDDEN, value: VALUE });
    const scope = { ...HIDDEN, ...change } as SecretScope;
    expect(() => openAgentSecret({ keys, expected: EXPECTED, scope, sealed, now: NOW })).toThrow(
      /does not open/
    );
  });

  it('refuses a scope moved to another agent or machine, even when this machine expects it', () => {
    const keys = generateSealingKeyPair();
    const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value: VALUE });
    for (const change of [{ agentId: 'agent-2' }, { controllerId: 'controller-2' }]) {
      const scope = { ...ENV, ...change };
      expect(() =>
        openAgentSecret({ keys, expected: { ...EXPECTED, ...change }, scope, sealed, now: NOW })
      ).toThrow(/does not open/);
    }
  });

  it('refuses a secret granted to another agent before decrypting', () => {
    const keys = generateSealingKeyPair();
    const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value: VALUE });
    expect(() =>
      openAgentSecret({
        keys,
        expected: { ...EXPECTED, agentId: 'agent-2' },
        scope: ENV,
        sealed,
        now: NOW,
      })
    ).toThrow(/another agent/);
  });

  it('refuses a secret granted to another machine, and one sealed to another key', () => {
    const keys = generateSealingKeyPair();
    const other = generateSealingKeyPair();
    const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value: VALUE });
    expect(() =>
      openAgentSecret({
        keys: other,
        expected: { ...EXPECTED, controllerId: 'controller-2' },
        scope: ENV,
        sealed,
        now: NOW,
      })
    ).toThrow(/another machine/);
    expect(() =>
      openAgentSecret({ keys: other, expected: EXPECTED, scope: ENV, sealed, now: NOW })
    ).toThrow(/another key/);
  });

  it('never opens a login as a secret nor a secret as a login', () => {
    const keys = generateSealingKeyPair();
    const login = sealProviderLogin({
      publicKey: keys.publicKey,
      controllerId: 'controller-1',
      provider: 'claude',
      login: { kind: 'api-key', credential: VALUE },
    });
    expect(() =>
      openAgentSecret({ keys, expected: EXPECTED, scope: ENV, sealed: login, now: NOW })
    ).toThrow(/does not open/);
    const secret = sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value: VALUE });
    expect(() =>
      openProviderLogin({ keys, controllerId: 'controller-1', provider: 'claude', sealed: secret })
    ).toThrow(/does not open/);
  });

  it('refuses an expired secret', () => {
    const keys = generateSealingKeyPair();
    const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value: VALUE });
    expect(() =>
      openAgentSecret({
        keys,
        expected: EXPECTED,
        scope: ENV,
        sealed,
        now: new Date('2026-07-01T00:00:01Z'),
      })
    ).toThrow(/expired/);
  });

  it.each<[string, Record<string, unknown>]>([
    ['a malformed id', { agentId: 'agent 1' }],
    ['an empty id', { secretId: '' }],
    ['a reserved name', { name: 'SWITCH_API_TOKEN' }],
    ['a bad name', { name: '1KEY' }],
    ['a bad delivery', { delivery: 'stdin' }],
    ['an unparseable expiry', { expiresAt: 'tomorrow' }],
    ['an impossible expiry', { expiresAt: '2026-13-01T00:00:00Z' }],
    ['a zero session limit', { sessionMaxSeconds: 0 }],
    ['a fractional session limit', { sessionMaxSeconds: 1.5 }],
    ['an absurd session limit', { sessionMaxSeconds: 365 * 24 * 60 * 60 }],
    ['hidden fields on env', { url: 'https://mcp.example.com/mcp' }],
    ['a line break', { secretId: 'secret-1\nagent-2' }],
  ])('refuses to seal %s', (_case, change) => {
    const keys = generateSealingKeyPair();
    const scope = { ...ENV, ...change } as SecretScope;
    expect(() => sealAgentSecret({ publicKey: keys.publicKey, scope, value: VALUE })).toThrow();
  });

  it.each<[string, Record<string, unknown>, RegExp]>([
    ['an http url', { url: 'http://mcp.example.com/mcp' }, /HTTPS/],
    ['a url with a port', { url: 'https://mcp.example.com:8443/mcp' }, /port/],
    ['a url with a user', { url: 'https://user:pass@mcp.example.com/mcp' }, /user/],
    ['an IP url', { url: 'https://127.0.0.1/mcp' }, /host name/],
    ['a loopback url', { url: 'https://localhost/mcp' }, /host name/],
    ['a url with a fragment', { url: 'https://mcp.example.com/mcp#x' }, /fragment/],
    ['an empty fragment', { url: 'https://mcp.example.com/mcp#' }, /fragment/],
    ['a url without a path', { url: 'https://mcp.example.com' }, /canonically/],
    ['an upper-case host', { url: 'https://MCP.example.com/mcp' }, /canonically/],
    ['the default port written', { url: 'https://mcp.example.com:443/mcp' }, /canonically/],
    ['a dot segment', { url: 'https://mcp.example.com/a/../mcp' }, /canonically/],
    ['an unescaped space', { url: 'https://mcp.example.com/m cp' }, /canonically/],
    ['no url', { url: 'mcp.example.com/mcp' }, /not a URL/],
    ['a header name with a space', { headerName: 'X Api Key' }, /header name/],
    ['a template without the placeholder', { headerTemplate: 'Bearer {OTHER}' }, /template/],
    [
      'a template with a line break',
      { headerTemplate: 'Bearer {EXAMPLE_API_KEY}\r\nX: y' },
      /line break/,
    ],
  ])('refuses a hidden scope with %s', (_case, change, message) => {
    expect(() => validateSecretScope({ ...HIDDEN, ...change } as SecretScope)).toThrow(message);
  });

  it('accepts a canonical url with a query, and gives its origin', () => {
    const scope = { ...HIDDEN, url: 'https://mcp.example.com/v1/mcp?tenant=a%20b' } as const;
    expect(() => validateSecretScope(scope)).not.toThrow();
    expect(secretOrigin(scope)).toBe('https://mcp.example.com');
  });

  it('refuses an empty or oversized value, counting UTF-8 bytes', () => {
    const keys = generateSealingKeyPair();
    for (const value of ['', 'x'.repeat(MAX_SECRET_VALUE_BYTES + 1), '€'.repeat(5462)])
      expect(() => sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value })).toThrow(
        /1 to 16384 bytes/
      );
  });

  it.each([
    ['multi-byte characters', '€'.repeat(5461) + 'x'],
    ['control characters, the worst case for JSON', '\u0001'.repeat(MAX_SECRET_VALUE_BYTES)],
  ])(
    'seals and opens a value of the most bytes, of %s, within the ciphertext limit',
    (_, value) => {
      expect(Buffer.byteLength(value)).toBe(MAX_SECRET_VALUE_BYTES);
      const keys = generateSealingKeyPair();
      const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value });
      const size = Buffer.from(sealed.ciphertext, 'base64').length;
      expect(size).toBeLessThanOrEqual(MAX_SECRET_CIPHERTEXT_BYTES);
      expect(openAgentSecret({ keys, expected: EXPECTED, scope: ENV, sealed, now: NOW })).toBe(
        value
      );
    }
  );

  it('reaches the ciphertext limit exactly with the worst case', () => {
    const keys = generateSealingKeyPair();
    const value = '\u0001'.repeat(MAX_SECRET_VALUE_BYTES);
    const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: ENV, value });
    expect(Buffer.from(sealed.ciphertext, 'base64').length).toBe(MAX_SECRET_CIPHERTEXT_BYTES);
    expect(MAX_SECRET_CIPHERTEXT_BYTES).toBe(98332);
  });

  it('refuses to open a value over the limit, though it was sealed', () => {
    const keys = generateSealingKeyPair();
    const sealed = sealEnvelope({
      publicKey: keys.publicKey,
      info: Buffer.from('switch agent secret v1'),
      aad: Buffer.from(
        [
          'switch-agent-secret-v1',
          'controller-1',
          'agent-1',
          'secret-1',
          'EXAMPLE_API_KEY',
          'env',
          '2026-07-01T00:00:00Z',
          '86400',
          '',
          '',
          '',
        ].join('\n')
      ),
      plaintext: Buffer.from(JSON.stringify({ value: 'x'.repeat(MAX_SECRET_VALUE_BYTES + 1) })),
    });
    expect(() =>
      openAgentSecret({ keys, expected: EXPECTED, scope: ENV, sealed, now: NOW })
    ).toThrow(/no value Switch accepts/);
  });

  it('never says the value in a refusal', () => {
    const keys = generateSealingKeyPair();
    const other = generateSealingKeyPair();
    const sealed = sealAgentSecret({ publicKey: keys.publicKey, scope: HIDDEN, value: VALUE });
    const refusals = [
      thrown(() =>
        openAgentSecret({
          keys,
          expected: EXPECTED,
          scope: { ...HIDDEN, secretId: 'x' },
          sealed,
          now: NOW,
        })
      ),
      thrown(() =>
        openAgentSecret({ keys: other, expected: EXPECTED, scope: HIDDEN, sealed, now: NOW })
      ),
      thrown(() =>
        openAgentSecret({
          keys,
          expected: EXPECTED,
          scope: HIDDEN,
          sealed,
          now: new Date('2027-01-01T00:00:00Z'),
        })
      ),
      thrown(() =>
        openAgentSecret({
          keys,
          expected: { ...EXPECTED, agentId: 'agent-2' },
          scope: HIDDEN,
          sealed,
          now: NOW,
        })
      ),
    ];
    for (const error of refusals) expect(error.message).not.toContain(VALUE);
  });
});

describe('secret names', () => {
  it('accepts an ordinary variable name', () => {
    expect(secretNameProblem('EXAMPLE_API_KEY')).toBeNull();
    expect(secretNameProblem('_private_key2')).toBeNull();
  });

  it('refuses a name that is not a variable name or is too long', () => {
    for (const name of ['', '1KEY', 'MY-KEY', 'A B', '../KEY', 'K'.repeat(129)])
      expect(secretNameProblem(name)).not.toBeNull();
    expect(secretNameProblem('K'.repeat(128))).toBeNull();
  });

  it.each([
    ['Switch', ['SWITCH_API_TOKEN', 'switch_agent_id', 'SWITCH_ANYTHING_NEW']],
    ['Electron', ['ELECTRON_RUN_AS_NODE', 'electron_no_asar']],
    ['the session environment', ['ANTHROPIC_API_KEY', 'path', 'HOME', 'Path', 'https_proxy']],
    [
      'code loading',
      [
        'NODE_OPTIONS',
        'node_path',
        'LD_PRELOAD',
        'ld_library_path',
        'DYLD_INSERT_LIBRARIES',
        'PYTHONPATH',
        'PYTHONSTARTUP',
        'PythonHome',
        'BASH_ENV',
        'env',
        'PERL5OPT',
        'PERL5LIB',
        'RUBYOPT',
      ],
    ],
  ])('reserves %s names in any case', (_category, names) => {
    for (const name of names) expect(secretNameProblem(name), name).toMatch(/reserved/);
  });
});

describe('secret lifetime', () => {
  const delivered = new Date('2026-06-01T00:00:00Z');

  it('ends a delivered secret at the session limit or the expiry, whichever is first', () => {
    expect(secretDeliveryDeadline({ deliveredAt: delivered, scope: FILE })).toEqual(
      new Date('2026-06-02T00:00:00Z')
    );
    expect(
      secretDeliveryDeadline({
        deliveredAt: delivered,
        scope: { ...ENV, expiresAt: '2026-06-01T06:00:00Z' },
      })
    ).toEqual(new Date('2026-06-01T06:00:00Z'));
  });

  /** `minutes` into the session on the monotonic clock, with the wall clock moved by `shift` minutes. */
  const at = (minutes: number, shift = 0) => ({
    wall: new Date(delivered.getTime() + (minutes + shift) * 60_000),
    mono: minutes * 60_000,
  });
  const lease: SecretLease = {
    deliveredAt: delivered,
    heldSince: at(0),
    lastConfirmedMono: 0,
  };

  it('stops an offline machine an hour after its last confirmed check', () => {
    expect(SECRET_OFFLINE_GRACE_MS).toBe(60 * 60 * 1000);
    expect(secretLeaseEnded(lease, FILE, at(59))).toBeNull();
    expect(secretLeaseEnded(lease, FILE, at(60))).toBe('offline');
  });

  it('moves the last confirmation only on a confirmed check, and never the delivery', () => {
    expect(recordSecretCheck(lease, { confirmed: false, at: at(30) })).toEqual(lease);
    const confirmed = recordSecretCheck(lease, { confirmed: true, at: at(30) });
    expect(confirmed).toEqual({ ...lease, lastConfirmedMono: at(30).mono });
    expect(secretLeaseEnded(confirmed, FILE, at(89))).toBeNull();
    expect(secretLeaseEnded(confirmed, FILE, at(90))).toBe('offline');
    const rechecked = recordSecretCheck(confirmed, { confirmed: true, at: at(23 * 60 + 59) });
    expect(rechecked.deliveredAt).toEqual(delivered);
    expect(secretLeaseEnded(rechecked, FILE, at(24 * 60))).toBe('session-limit');
  });

  it('ends at the session limit counted from the first delivery, across hosts', () => {
    // A host started 23 h into the session has an hour of it left.
    const later: SecretLease = {
      ...lease,
      heldSince: at(23 * 60),
      lastConfirmedMono: at(23 * 60 + 30).mono,
    };
    expect(secretLeaseEnded(later, FILE, at(23 * 60 + 59))).toBeNull();
    expect(secretLeaseEnded(later, FILE, at(24 * 60))).toBe('session-limit');
  });

  it('is not extended by setting the clock back', () => {
    const short = { ...FILE, sessionMaxSeconds: 600 };
    expect(secretLeaseEnded(lease, short, at(10, -60))).toBe('session-limit');
    expect(secretLeaseEnded(lease, FILE, at(60, -60))).toBe('offline');
  });

  it('ends at the stored expiry when the clock is set back, before the session limit or the hour', () => {
    const expiring = { ...FILE, expiresAt: '2026-06-01T00:05:00Z' };
    expect(secretLeaseEnded(lease, expiring, at(4, -60))).toBeNull();
    expect(secretLeaseEnded(lease, expiring, at(5, -60))).toBe('expired');
  });

  it('still ends at the stored expiry when the clock is set forward', () => {
    const expiring = { ...FILE, expiresAt: '2026-06-01T00:30:00Z' };
    expect(secretLeaseEnded(lease, expiring, at(5))).toBeNull();
    expect(secretLeaseEnded(lease, expiring, at(5, 30))).toBe('expired');
  });
});
