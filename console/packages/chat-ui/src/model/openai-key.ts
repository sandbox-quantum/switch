/**
 * An OpenAI API key typed in for Codex on Switch Cloud, before it is sealed:
 * tidied, and refused at once when it is plainly not an OpenAI key. Whether
 * OpenAI accepts it is asked by the cloud box itself, after it opens the
 * sealed key, so the plain key never reaches Switch (and this page never
 * calls OpenAI). Nothing here keeps, logs or repeats the key.
 */

/** Where a person makes a key. */
export const OPENAI_KEYS_PAGE = 'https://platform.openai.com/api-keys';

/** The key as typed, with the spaces and line breaks a paste brings removed. */
export function tidyOpenAiKey(typed: string): string {
  return typed.replace(/\s+/g, '');
}

/** Whether it has an OpenAI API key's shape: OpenAI's keys start `sk-`. */
export function looksLikeOpenAiKey(key: string): boolean {
  return /^sk-[A-Za-z0-9_-]{8,}$/.test(key);
}

/**
 * How connecting a key ended:
 * - `ok`: the box's check with OpenAI passed, and the key is the box's login.
 * - `looks-wrong`: not an OpenAI API key at all; nothing was sent.
 * - `rejected`: OpenAI refused it; nothing was saved or replaced.
 * - `unreachable`: no clear answer (box not ready, no network, OpenAI busy),
 *   so nothing is known about the key and it was not saved.
 * - `rate-limited`: the box has checked too many keys lately; nothing was
 *   sent to OpenAI or saved.
 */
export type OpenAiKeyOutcome = 'ok' | 'looks-wrong' | 'rejected' | 'unreachable' | 'rate-limited';

/** The words for each way connecting a key can fail, as the person sees them. */
export const OPENAI_KEY_ERRORS = {
  'looks-wrong': 'That doesn’t look like an OpenAI API key. They start with sk-.',
  rejected:
    'OpenAI didn’t accept that key. Paste it again, and check it’s copied in full and still active.',
  unreachable: 'We couldn’t check the key just now. Try again in a moment. The key wasn’t saved.',
  'rate-limited': 'Too many tries for now. Wait a few minutes, then try again.',
} as const satisfies Record<Exclude<OpenAiKeyOutcome, 'ok'>, string>;
