/** The token in an invite link's fragment (`#token=…`), or null. */
export function inviteTokenFromHash(hash: string): string | null {
  return new URLSearchParams(hash.replace(/^#/, '')).get('token');
}

/** An invite token from whatever someone pasted: the full link, or the bare
 * token. Null when there is nothing token-like in it. */
export function inviteTokenFrom(input: string): string | null {
  const trimmed = input.trim();
  if (trimmed === '') return null;
  try {
    return inviteTokenFromHash(new URL(trimmed).hash);
  } catch {
    return /\s/.test(trimmed) ? null : trimmed;
  }
}
