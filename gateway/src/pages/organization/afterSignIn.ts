import { organizationSignInUrl } from "../../data/signIn";

/** A change saved across a WorkOS sign-in, to retry once on return. It runs
 * only in the same organization, only for the person who asked for it (the
 * sign-in may come back as someone else), and only within ten minutes, the
 * time the server keeps a started sign-in. */
type Kept<T> = { change: T; organizationId: string; askedBy: string; savedAt: number };
const KEPT_TTL_MS = 10 * 60 * 1000;

/** Save `change` under `key` and send the admin to sign in to `signInTo`,
 * then back to this page. */
export function signInThenMake<T>(
  key: string,
  change: T,
  organizationId: string,
  askedBy: string,
  signInTo: string | null,
): void {
  const kept: Kept<T> = { change, organizationId, askedBy, savedAt: Date.now() };
  window.sessionStorage.setItem(key, JSON.stringify(kept));
  window.location.href = organizationSignInUrl(window.location.pathname, signInTo);
}

/** Remove and return the change saved under `key` for `organizationId`, so it
 * runs once. Return null if there is none, or if it is for another
 * organization, another person, or too old. */
export function takeKeptChange<T>(key: string, organizationId: string, signedInAs: string): T | null {
  const stored = window.sessionStorage.getItem(key);
  window.sessionStorage.removeItem(key);
  if (stored === null) return null;
  try {
    const kept = JSON.parse(stored) as Kept<T>;
    if (
      kept.organizationId !== organizationId ||
      kept.askedBy !== signedInAs ||
      typeof kept.savedAt !== "number" ||
      Date.now() - kept.savedAt > KEPT_TTL_MS
    ) {
      return null;
    }
    return kept.change;
  } catch {
    return null;
  }
}
