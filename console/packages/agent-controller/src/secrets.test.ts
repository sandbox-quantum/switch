import { chmodSync, mkdtempSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { generateSealingKeyPair } from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { sealingKeys } from './sealed-logins';
import {
  CommandFailure,
  type CommandRunner,
  CONTROLLER_CREDENTIAL,
  defaultSecretStoreKind,
  FileSecretStore,
  KeychainSecretStore,
  MemorySecretStore,
  SEALING_KEY,
  SecretServiceStore,
} from './secrets';

let dir: string;

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'controller-secrets-'));
});

afterEach(() => {
  rmSync(dir, { recursive: true, force: true });
});

describe('FileSecretStore', () => {
  it('stores each secret in an owner-only file in an owner-only directory', async () => {
    const store = new FileSecretStore(join(dir, 'secrets'));
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBeNull();
    await store.set(CONTROLLER_CREDENTIAL, 'credential-placeholder');
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBe('credential-placeholder');
    if (process.platform !== 'win32')
      expect(statSync(join(dir, 'secrets', CONTROLLER_CREDENTIAL)).mode & 0o777).toBe(0o600);
    if (process.platform !== 'win32')
      expect(statSync(join(dir, 'secrets')).mode & 0o777).toBe(0o700);
    await store.set(CONTROLLER_CREDENTIAL, 'replaced');
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBe('replaced');
    await store.delete(CONTROLLER_CREDENTIAL);
    await store.delete(CONTROLLER_CREDENTIAL);
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBeNull();
  });

  // Windows has no mode bits; the data directory's access list does this there.
  it.skipIf(process.platform === 'win32')(
    'refuses a secret file other users can read',
    async () => {
      const store = new FileSecretStore(join(dir, 'secrets'));
      await store.set(CONTROLLER_CREDENTIAL, 'credential-placeholder');
      chmodSync(join(dir, 'secrets', CONTROLLER_CREDENTIAL), 0o644);
      await expect(store.get(CONTROLLER_CREDENTIAL)).rejects.toThrow(/readable by other users/);
    }
  );

  it('says at startup that no keychain protects the credential', () => {
    expect(new FileSecretStore(join(dir, 'secrets')).startupWarning()).toMatch(/No OS keychain/);
  });

  it('refuses a name that could leave its directory', async () => {
    const store = new FileSecretStore(join(dir, 'secrets'));
    await expect(store.set('../escape', 'x')).rejects.toThrow(/Invalid secret name/);
  });
});

describe('MemorySecretStore', () => {
  it('holds the handed-over credential in memory only, with no startup warning', async () => {
    const store = new MemorySecretStore(
      { [CONTROLLER_CREDENTIAL]: 'credential-placeholder' },
      'handed over on stdin'
    );
    expect(store.description).toBe('memory only (handed over on stdin)');
    expect(store.startupWarning()).toBeNull();
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBe('credential-placeholder');
    await store.delete(CONTROLLER_CREDENTIAL);
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBeNull();
    await store.set(CONTROLLER_CREDENTIAL, 'again');
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBe('again');
  });

  it('gives the sealing keypair it was seeded with, and makes none when it was given none', async () => {
    const keys = generateSealingKeyPair();
    const seeded = new MemorySecretStore(
      { [CONTROLLER_CREDENTIAL]: 'credential-placeholder', [SEALING_KEY]: JSON.stringify(keys) },
      'handed over on stdin'
    );
    expect(await sealingKeys(seeded)).toEqual(keys);
    const bare = new MemorySecretStore({ [CONTROLLER_CREDENTIAL]: 'x' }, 'handed over on stdin');
    expect(await sealingKeys(bare)).toBeNull();
    expect(await bare.get(SEALING_KEY)).toBeNull();
  });

  it('refuses a name a file store would refuse', async () => {
    expect(() => new MemorySecretStore({ '../escape': 'x' }, 'test')).toThrow(/Invalid/);
    await expect(new MemorySecretStore({}, 'test').set('../x', 'y')).rejects.toThrow(/Invalid/);
  });
});

describe('OS keychain stores', () => {
  type Call = { file: string; args: string[]; input: string | null };
  function runner(answer: (call: Call) => { stdout: string } | CommandFailure) {
    const calls: Call[] = [];
    const run: CommandRunner = async (file, args, input) => {
      const call = { file, args, input };
      calls.push(call);
      const result = answer(call);
      if (result instanceof CommandFailure) throw result;
      return result;
    };
    return { calls, run };
  }

  it('keeps the macOS keychain value off the command line, and reads a missing one as none', async () => {
    const { calls, run } = runner((call) =>
      call.args[0] === 'find-generic-password'
        ? new CommandFailure(call.file, call.args, 44, 'not found', 'exit 44')
        : { stdout: '' }
    );
    const store = new KeychainSecretStore('/data', run);
    await store.set(CONTROLLER_CREDENTIAL, 'swcc_secret-value');
    expect(calls[0].args).toEqual(['-i']);
    expect(calls[0].input).toContain('-w "swcc_secret-value"');
    expect(calls[0].input).toContain(`-a "${CONTROLLER_CREDENTIAL}@/data"`);
    expect(calls.flatMap((call) => call.args).join(' ')).not.toContain('swcc_secret-value');
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBeNull();
  });

  it('stores a value security -i cannot quote, such as the JSON sealing key, and reads it back', async () => {
    let stored: string | null = null;
    const { calls, run } = runner((call) => {
      if (call.args[0] === 'find-generic-password')
        return stored === null
          ? new CommandFailure(call.file, call.args, 44, 'not found', 'exit 44')
          : { stdout: `${stored}\n` };
      stored = /-w "([^"]*)"/.exec(call.input ?? '')?.[1] ?? null;
      return { stdout: '' };
    });
    const store = new KeychainSecretStore('/data', run);
    const keys = JSON.stringify({ publicKey: 'pub', privateKey: 'pri\\vate' });
    await store.set(SEALING_KEY, keys);
    expect(calls[0].input).not.toContain('{');
    expect(await store.get(SEALING_KEY)).toBe(keys);

    await store.set(SEALING_KEY, 'b64:not-encoded-by-hand');
    expect(await store.get(SEALING_KEY)).toBe('b64:not-encoded-by-hand');
  });

  it('keeps a data directory with quotes, spaces or a newline to one security -i command', async () => {
    const stored = new Map<string, string>();
    const { calls, run } = runner((call) => {
      const account = call.args[call.args.indexOf('-a') + 1];
      if (call.args[0] === 'find-generic-password') {
        const value = stored.get(account);
        return value === undefined
          ? new CommandFailure(call.file, call.args, 44, 'not found', 'exit 44')
          : { stdout: `${value}\n` };
      }
      if (call.args[0] === 'delete-generic-password') {
        stored.delete(account);
        return { stdout: '' };
      }
      for (const line of (call.input ?? '').split('\n').filter(Boolean)) {
        const words = /^add-generic-password -U -s \S+ -a "([^"]*)" -w "([^"]*)"$/.exec(line);
        if (!words) throw new Error(`security -i would not read: ${line}`);
        stored.set(words[1], words[2]);
      }
      return { stdout: '' };
    });
    const dataDir = `/data/it's "odd"\\dir\nadd-generic-password -U -s x -a "${SEALING_KEY}@/data" -w "taken"`;
    const store = new KeychainSecretStore(dataDir, run);
    await store.set(CONTROLLER_CREDENTIAL, 'swcc_secret-value');
    expect(calls[0].input?.split('\n')).toHaveLength(2);
    expect(stored.size).toBe(1);
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBe('swcc_secret-value');
    expect(await store.get(SEALING_KEY)).toBeNull();
    await store.delete(CONTROLLER_CREDENTIAL);
    expect(stored.size).toBe(0);

    const spaced = '/Users/a/Library/Application Support/Switch/agent-controller';
    await new KeychainSecretStore(spaced, run).set(CONTROLLER_CREDENTIAL, 'swcc_other');
    expect(calls.at(-1)?.input).toContain(`-a "${CONTROLLER_CREDENTIAL}@${spaced}"`);
  });

  it('reads an entry stored as plain text before values were encoded', async () => {
    const { run } = runner(() => ({ stdout: 'swcc_secret-value\n' }));
    expect(await new KeychainSecretStore('/data', run).get(CONTROLLER_CREDENTIAL)).toBe(
      'swcc_secret-value'
    );
  });

  it('fails loud on a keychain error that is not "not found"', async () => {
    const { run } = runner(
      (call) => new CommandFailure(call.file, call.args, 51, 'user interaction is not allowed', 'x')
    );
    await expect(new KeychainSecretStore('/data', run).get(CONTROLLER_CREDENTIAL)).rejects.toThrow(
      /user interaction is not allowed/
    );
  });

  it('gives secret-tool the value on stdin, and reads a silent exit 1 as none', async () => {
    const { calls, run } = runner((call) =>
      call.args[0] === 'lookup'
        ? new CommandFailure(call.file, call.args, 1, '', 'exit 1')
        : { stdout: '' }
    );
    const store = new SecretServiceStore('/data', run);
    await store.set(CONTROLLER_CREDENTIAL, 'swcc_secret-value');
    expect(calls[0].input).toBe('swcc_secret-value');
    expect(calls[0].args).not.toContain('swcc_secret-value');
    expect(await store.get(CONTROLLER_CREDENTIAL)).toBeNull();
  });

  it('defaults to the keychain on a Mac only', () => {
    expect(defaultSecretStoreKind('darwin')).toBe('keychain');
    expect(defaultSecretStoreKind('linux')).toBe('file');
  });
});
