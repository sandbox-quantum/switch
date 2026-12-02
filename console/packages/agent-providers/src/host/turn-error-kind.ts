import type { TurnErrorKind, UsageLimit } from '../events';

export type { TurnErrorKind };

export const TURN_ERROR_KINDS: readonly TurnErrorKind[] = [
  'rate_limited',
  'auth',
  'overloaded',
  'too_large',
  'network',
  'other',
];

/**
 * Patterns of the wording providers and their clients use, checked in order:
 * the first that matches names the kind. Worked out here, on the session's
 * own machine, for a provider whose adapter did not name the kind by an
 * error type or status (`turn.completed`'s `errorKind`). A usage limit the
 * adapter recognised (`usageLimit`) is `rate_limited` whatever the text says.
 */
const KINDS: readonly [TurnErrorKind, RegExp][] = [
  ['rate_limited', /rate[ _-]?limit|usage limit|too many requests|\b429\b|quota|hit your .*limit/i],
  [
    'auth',
    /\b401\b|\b403\b|unauthori[sz]ed|authenticat|invalid (?:api )?key|api key|not (?:logged|signed) in|log ?in again|sign ?in again|credential|token (?:has )?expired|oauth|billing|forbidden/i,
  ],
  [
    'too_large',
    /request[ _]too[ _]large|exceeds [\d.]+ ?mb limit|prompt is too long|context (?:length|window)|too many tokens|maximum context|input is too long/i,
  ],
  [
    'overloaded',
    /overloaded|\b5(?:00|02|03|04|29)\b|server[ _]error|internal error|service unavailable|temporarily unavailable|capacity/i,
  ],
  [
    'network',
    /econn(?:refused|reset|aborted)|etimedout|enotfound|eai_again|socket hang up|network|fetch failed|timed? ?out|connection (?:closed|reset|refused)/i,
  ],
];

/** The kind of a failed turn's error, from the provider's message and any usage limit it reported. */
export function turnErrorKind(
  message: string | null,
  usageLimit: UsageLimit | null
): TurnErrorKind {
  if (usageLimit !== null) return 'rate_limited';
  const text = message ?? '';
  for (const [kind, pattern] of KINDS) if (pattern.test(text)) return kind;
  return 'other';
}
