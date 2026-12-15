/**
 * Names run together as a sentence says them, with no comma before the last:
 * "Slack", "Slack or Discord", "Slack, Discord or Telegram".
 */
export function wordList(words: readonly string[], conjunction: 'and' | 'or'): string {
  if (words.length < 2) return words[0] ?? '';
  return `${words.slice(0, -1).join(', ')} ${conjunction} ${words[words.length - 1]}`;
}
