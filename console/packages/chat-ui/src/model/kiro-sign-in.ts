import type { BrowserSignInOptions } from '../contracts/machine-logins';

/**
 * The accounts Kiro signs in with from Switch, by its device flow (kiro-cli
 * 3.10.0): an AWS Builder ID (its default), Google or GitHub, or the
 * organization's IAM Identity Center. Signing in with another than the one a
 * person's Kiro account was made with makes them a new, empty account.
 */
export type KiroAccount = 'builder-id' | 'google' | 'github' | 'identity-center';

export const KIRO_ACCOUNTS: readonly { value: KiroAccount; label: string }[] = [
  { value: 'builder-id', label: 'AWS Builder ID' },
  { value: 'google', label: 'Google' },
  { value: 'github', label: 'GitHub' },
  { value: 'identity-center', label: 'Identity Center' },
];

/** The account a Kiro sign-in is being started with, as the form holds it. */
export type KiroSignInDraft = { via: KiroAccount; startUrl: string; region: string };

export const KIRO_SIGN_IN_DRAFT: KiroSignInDraft = { via: 'builder-id', startUrl: '', region: '' };

/** An AWS region's name, as Identity Center's region is given. */
const AWS_REGION = /^[a-z]{2}(-[a-z]+)+-\d{1,2}$/;

/** Whose account the page the sign-in opens is for, as its panel says it. */
export function kiroAccountName(via: KiroAccount): string {
  return via === 'identity-center'
    ? 'IAM Identity Center'
    : KIRO_ACCOUNTS.find((account) => account.value === via)!.label;
}

/**
 * What a Kiro sign-in is started with for `draft`, or why it can't start
 * yet: nothing for a Builder ID, the social provider for Google or GitHub,
 * and Identity Center's start URL (an https address) and region.
 */
export function kiroSignInOptions(
  draft: KiroSignInDraft
): { options: BrowserSignInOptions } | { problem: string } {
  if (draft.via === 'builder-id') return { options: {} };
  if (draft.via !== 'identity-center') return { options: { kiro: { via: draft.via } } };
  const startUrl = draft.startUrl.trim();
  const region = draft.region.trim();
  if (!startUrl) return { problem: "Enter your organization's Identity Center start URL." };
  let url: URL;
  try {
    url = new URL(startUrl);
  } catch {
    return { problem: 'The start URL is not a web address.' };
  }
  if (url.protocol !== 'https:') return { problem: 'The start URL must start with https://.' };
  if (!region) return { problem: "Enter your Identity Center's AWS region, such as us-east-1." };
  if (!AWS_REGION.test(region)) return { problem: `${region} is not an AWS region's name.` };
  return { options: { kiro: { via: 'identity-center', start_url: startUrl, region } } };
}
