// What the dashboard adds to signing in on top of the library's AccountClient:
// the addresses a full-page sign-in goes to, the referral a new account
// carries, and usage reporting learning whether it may report.

import type { AuthConfig, UserInfo } from "@switch-console/switch-client/contracts/account";
import { needsOrganizationSignIn } from "@switch-console/switch-client/contracts/account";
import { refusalOf } from "@switch-console/switch-client/model/refusals";
import { learnTelemetryEnabled } from "../telemetry/report";
import { signUpReferral } from "../telemetry/referral";
import { accountClient } from "./clients";
import { GATEWAY_BASE } from "./gatewayCall";

/** Tells the login page which ways of signing in to offer, and usage reporting whether it may report. */
export async function fetchAuthConfig(): Promise<AuthConfig> {
  const config = await accountClient.authConfig();
  // Usage reporting needs the same answer, and need not ask for it again.
  learnTelemetryEnabled(config.telemetry_enabled ?? false);
  return config;
}

/** Creates an account and signs it in, where the server offers sign-up, naming where the link that brought this tab came from. */
export async function signUp(input: {
  email: string;
  password: string;
  display_name: string | null;
}): Promise<UserInfo> {
  return accountClient.signUp(input, signUpReferral());
}

// Full-page navigation (not fetch): the IdP redirect round-trip must happen
// at the top level so cookies and the callback redirect work. `provider` is
// one of the configured login options, or null for the provider's own choice;
// `next` is where on the dashboard to land. `screenHint` opens WorkOS AuthKit
// on its sign-in or sign-up screen; generic OIDC ignores it.
export function oidcLoginUrl(
  provider: string | null,
  next: string | null,
  options?: { screenHint?: "sign-in" | "sign-up" },
): string {
  const query = new URLSearchParams();
  if (provider !== null) query.set("provider", provider);
  if (next !== null) query.set("next", next);
  if (options?.screenHint !== undefined) query.set("screen_hint", options.screenHint);
  // Where the link that brought this tab came from, for a sign-in that makes an account.
  const referral = signUpReferral();
  if (referral !== null) query.set("referral", referral);
  const search = query.toString();
  return `${GATEWAY_BASE}/auth/oidc/login${search === "" ? "" : `?${search}`}`;
}

/** Where an admin signs in again when a change to their organization's
 * members needs it, and comes back to `next` (the server lands anywhere off
 * the dashboard on its home instead). With the WorkOS organization the server
 * named, the sign-in is to it, so its own way of signing in applies. */
export function organizationSignInUrl(next: string, organizationId: string | null): string {
  const query = new URLSearchParams({ next });
  if (organizationId !== null) query.set("organization_id", organizationId);
  return `${GATEWAY_BASE}/auth/oidc/login?${query.toString()}`;
}

/** The WorkOS organization a sign-in asked for by `needsOrganizationSignIn`
 * is to, when the server named one. */
export function organizationToSignInTo(err: unknown): string | null {
  if (!needsOrganizationSignIn(err)) return null;
  const named = (refusalOf(err)?.detail as Record<string, unknown>).organization_id;
  return typeof named === "string" ? named : null;
}

/** Whether the change that asked for a sign-in had already taken away the
 * person's workspace access before it did. */
export function signInAfterAccessEnded(err: unknown): boolean {
  return (
    needsOrganizationSignIn(err) &&
    (refusalOf(err)?.detail as Record<string, unknown>).access_ended === true
  );
}
