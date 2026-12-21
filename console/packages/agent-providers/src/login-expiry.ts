import { parseBedrockLogin } from './bedrock-login';
import { parseModelKeyLogin } from './model-key-login';

/**
 * When a login given to a machine stops working by itself, where the login
 * says so: a short-term Amazon Bedrock API key's. Such a key is
 * `bedrock-api-key-` and a base64 presigned AWS URL, which names when it was
 * signed (`X-Amz-Date`) and for how long (`X-Amz-Expires`, up to 12 hours;
 * AWS's `aws-bedrock-token-generator` makes them so). It may stop sooner,
 * with the session it was made from, so this is the latest it works. A
 * long-term key (`ABSK…`) says nothing, and neither does any other login:
 * null. Never throws, and never returns anything of the key.
 */
export function givenLoginExpiry(login: { kind: string; credential: string }): Date | null {
  try {
    if (login.kind === 'bedrock') return bedrockKeyExpiry(parseBedrockLogin(login.credential).key);
    if (login.kind === 'model-key') {
      const key = parseModelKeyLogin(login.credential);
      return key.provider === 'amazon-bedrock' && key.key ? bedrockKeyExpiry(key.key) : null;
    }
  } catch {
    // Not a login this can read: its own checks say what is wrong with it.
  }
  return null;
}

const SHORT_TERM_PREFIX = 'bedrock-api-key-';

/** A short-term Bedrock API key's expiry, as `givenLoginExpiry` says; null for any other key. */
export function bedrockKeyExpiry(key: string): Date | null {
  if (!key.startsWith(SHORT_TERM_PREFIX)) return null;
  let url: URL;
  try {
    url = new URL(
      `https://${Buffer.from(key.slice(SHORT_TERM_PREFIX.length), 'base64').toString('utf8')}`
    );
  } catch {
    return null;
  }
  const signed = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/.exec(
    url.searchParams.get('X-Amz-Date') ?? ''
  );
  const seconds = Number(url.searchParams.get('X-Amz-Expires') ?? '');
  if (!signed || !Number.isInteger(seconds) || seconds <= 0) return null;
  const [, year, month, day, hour, minute, second] = signed.map(Number);
  const at = Date.UTC(year!, month! - 1, day!, hour!, minute!, second!) + seconds * 1000;
  return Number.isFinite(at) ? new Date(at) : null;
}

/** A time as the expiry words say it: `2026-12-18 21:05 UTC`. */
export function expiryWords(at: Date): string {
  return `${at.toISOString().slice(0, 16).replace('T', ' ')} UTC`;
}
