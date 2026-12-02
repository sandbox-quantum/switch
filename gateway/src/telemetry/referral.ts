/** Where a sign-up link came from: read once from the link's `utm_source` when
 * the dashboard opens, kept for the tab, and sent with a sign-up as one of a
 * closed set of categories (`HEARD_FROM` in the server's telemetry catalogue).
 * Never the source itself, which is whatever the link's author typed. */

export type Referral =
  | "search"
  | "social_media"
  | "colleague"
  | "github"
  | "marketplace"
  | "event"
  | "newsletter_blog"
  | "ai_assistant"
  | "other";

const KEY = "switch.signup.referral";

const REFERRALS: ReadonlySet<string> = new Set<Referral>([
  "search",
  "social_media",
  "colleague",
  "github",
  "marketplace",
  "event",
  "newsletter_blog",
  "ai_assistant",
  "other",
]);

// Matched against the lower-cased source, first match wins.
const CATEGORIES: readonly [RegExp, Referral][] = [
  [/chatgpt|openai|claude|anthropic|perplexity|gemini|copilot|^ai$/, "ai_assistant"],
  [/google|bing|duckduckgo|yahoo|baidu|ecosia|kagi|search/, "search"],
  [/github/, "github"],
  [/slack|teams|microsoft|appsource|marketplace|directory/, "marketplace"],
  [
    /linkedin|twitter|^x$|facebook|instagram|reddit|youtube|tiktok|mastodon|bluesky|threads|hackernews|^hn$|producthunt|social/,
    "social_media",
  ],
  [/event|conference|meetup|webinar|talk/, "event"],
  [/newsletter|blog|substack|medium|email|mail/, "newsletter_blog"],
  [/referral|invite|friend|colleague|word.of.mouth/, "colleague"],
];

/** The category a `utm_source` value falls in. */
export function referralOf(source: string): Referral | null {
  const lowered = source.trim().toLowerCase();
  if (!lowered) return null;
  for (const [pattern, category] of CATEGORIES) if (pattern.test(lowered)) return category;
  return "other";
}

/** Keep the category of the link this tab opened on, if it carried one. */
export function captureReferral(search: string = window.location.search): void {
  try {
    const source = new URLSearchParams(search).get("utm_source");
    const category = source === null ? null : referralOf(source);
    if (category !== null) sessionStorage.setItem(KEY, category);
  } catch {
    // Storage refused: the sign-up goes without it.
  }
}

/** The category kept for this tab, for a sign-up to send; null for none. */
export function signUpReferral(): Referral | null {
  try {
    const kept = sessionStorage.getItem(KEY);
    return kept !== null && REFERRALS.has(kept) ? (kept as Referral) : null;
  } catch {
    return null;
  }
}
