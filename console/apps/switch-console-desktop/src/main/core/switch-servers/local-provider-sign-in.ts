import { open } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { codexSourceHome, museAuthFilePath } from '@switch-console/agent-providers';
import { z } from 'zod';
import { providerDisplayName } from '@shared/core/providers/agent-provider-registry';
import { localOpenCodeDatabasePath, readOpenCodeConsole } from './local-opencode-sign-in';

const subscriptionSchema = z.object({
  auth_mode: z.literal('chatgpt').optional(),
  OPENAI_API_KEY: z.null().optional(),
  tokens: z.object({
    access_token: z.string().trim().min(1),
    refresh_token: z.string().trim().min(1),
    id_token: z.string().trim().min(1),
  }),
});

/**
 * Where this computer keeps `provider`'s sign-in file, for a provider whose
 * support says Console can send it (`localSignIn`), which a test holds to
 * this. Throws for any other.
 */
export function localProviderAuthPath(provider: string): string {
  switch (provider) {
    case 'codex':
      return join(codexSourceHome(process.env), 'auth.json');
    case 'opencode':
      return join(
        process.env.XDG_DATA_HOME || join(homedir(), '.local', 'share'),
        'opencode',
        'auth.json'
      );
    case 'antigravity':
      return join(
        process.env.GEMINI_HOME || join(homedir(), '.local', 'state', 'switch', 'antigravity-acp'),
        'antigravity-acp',
        'acp_token.json'
      );
    case 'muse':
      return museAuthFilePath(process.env);
    default:
      throw new Error('This provider does not support local sign-in files.');
  }
}

class SignInWritePending extends Error {}

export async function readLocalProviderSignIn(provider: string, path: string) {
  try {
    return await readLocalProviderSignInOnce(provider, path);
  } catch (error) {
    if (!(error instanceof SignInWritePending)) throw error;
    await delay(150);
    return readLocalProviderSignInOnce(provider, path);
  }
}

async function readLocalProviderSignInOnce(provider: string, path: string) {
  if (provider === 'opencode') {
    const account = readOpenCodeConsole(localOpenCodeDatabasePath());
    if (account) return account;
  }
  const name = providerDisplayName(provider);
  let file;
  try {
    file = await open(path, 'r');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw new Error(`Could not read the local ${name} sign-in file. Check its permissions.`);
  }
  try {
    const stat = await file.stat();
    if (!stat.isFile() || stat.size > 16384) {
      throw new Error(`The local ${name} sign-in must be a JSON file smaller than 16 KiB.`);
    }
    const buffer = Buffer.alloc(16385);
    const { bytesRead } = await file.read(buffer, 0, buffer.length, 0);
    if (bytesRead > 16384) throw new Error(`The local ${name} sign-in file is too large.`);
    const credential = buffer.toString('utf8', 0, bytesRead);
    let parsed: unknown;
    try {
      parsed = JSON.parse(credential);
    } catch {
      throw new SignInWritePending(`Waiting for ${name} to finish writing its sign-in file.`);
    }
    if (provider === 'codex' && !subscriptionSchema.safeParse(parsed).success) {
      throw new Error('No subscription login found in this file. Sign in to Codex with ChatGPT.');
    }
    if (
      !parsed ||
      typeof parsed !== 'object' ||
      Array.isArray(parsed) ||
      !Object.keys(parsed).length
    ) {
      throw new Error(`No sign-in data found in the local ${name} file. Sign in locally first.`);
    }
    if (provider === 'opencode') {
      const login = z
        .object({
          opencode: z.discriminatedUnion('type', [
            z.object({ type: z.literal('api'), key: z.string().min(1) }),
            z.object({
              type: z.literal('oauth'),
              access: z.string().min(1),
              refresh: z.string().min(1),
              expires: z.number(),
            }),
          ]),
        })
        .safeParse(parsed);
      if (!login.success) throw new Error('No OpenCode login found. Sign in to OpenCode first.');
      return JSON.stringify(login.data);
    }
    return credential;
  } finally {
    await file.close();
  }
}
