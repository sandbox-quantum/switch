export type SignInButton = {
  /** The server's sign-in option, or null for its one SSO button. */
  id: string | null;
  label: string;
};

/** One button per sign-in option the server lists (Google, GitHub…), or one
 * labelled for its identity provider when it lists none. */
export function oidcSignInButtons(
  options: readonly { id: string; label: string }[],
  providerLabel: string | null
): SignInButton[] {
  return options.length > 0 ? [...options] : [{ id: null, label: providerLabel ?? 'SSO' }];
}

/**
 * What the reason a server gives for a browser sign-in that did not finish
 * means for the person signing in: the web dashboard's `?sign_in_error=`, and
 * the `error` Switch Console's loopback listener is handed back.
 */
export function signInErrorMessage(code: string): string {
  switch (code) {
    case 'cancelled':
      return 'Signing in was cancelled.';
    case 'expired':
      return 'That sign-in took too long or was already used. Try again.';
    case 'email_unverified':
      return "Your identity provider doesn't say your email address is verified. Verify it there, then sign in again.";
    case 'account_conflict':
      return "Your email address belongs to a Switch account that isn't linked to this sign-in yet. Sign in the way you did before, or ask your administrator to link your account.";
    case 'email_unconfirmed_link':
      return 'Sign in with your password and confirm your email address first, or ask your administrator to confirm it.';
    case 'signup_refused':
      return "Switch can't make an account for you from where you're signing in.";
    case 'impersonation':
      return "Switch can't be signed in to on someone else's behalf. Sign in as yourself.";
    case 'unavailable':
      return "Couldn't reach the identity provider to finish signing in. Try again in a moment.";
    case 'misconfigured':
      return "Signing in isn't set up correctly here. Ask whoever runs Switch for you to check its sign-in settings.";
    case 'refused':
      return 'The identity provider refused the sign-in. Try again, and if it keeps happening, ask whoever runs Switch for you.';
    default:
      return `Signing in didn't finish (${code}). Try again.`;
  }
}
