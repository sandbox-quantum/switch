/** The most characters an organization's name may have where organizations
 * are kept in the account every Switch product shares, as it counts them. */
export const DIRECTORY_ORGANIZATION_NAME_MAX = 64;

const WHITE_SPACE = /\p{White_Space}/u;
// Characters that render as nothing and can hide in a name.
const INVISIBLE = /[\p{Cf}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}\u2800]/u;
// Invisible characters that emoji and some scripts need: joiners and text or emoji selectors.
const NEEDED_INVISIBLE = new Set(['\u200C', '\u200D', '\uFE0E', '\uFE0F']);
const READABLE = /[\p{L}\p{N}\p{P}\p{S}]/u;

// A loop, because an end-anchored regex is slow on long runs of white space.
function trimWhiteSpace(text: string): string {
  let start = 0;
  let end = text.length;
  while (start < end && WHITE_SPACE.test(text[start])) start++;
  while (end > start && WHITE_SPACE.test(text[end - 1])) end--;
  return text.slice(start, end);
}

/** Return `draft` NFC-normalized and trimmed: the name that is checked and sent. */
export function normalizedOrgName(draft: string): string {
  return trimWhiteSpace(draft.normalize('NFC'));
}

/** Return the problem with `draft` as a linked organization's name, or null.
 * Checks `normalizedOrgName(draft)`. The account service decides, and the
 * page shows its refusal. */
export function orgNameProblem(draft: string): string | null {
  const name = normalizedOrgName(draft);
  if (name === '') return 'Enter a name.';
  // Code points, as the account service counts them, not what a reader sees as one character.
  const characters = Array.from(name);
  if (characters.length > DIRECTORY_ORGANIZATION_NAME_MAX) {
    return `Use ${DIRECTORY_ORGANIZATION_NAME_MAX} characters or fewer.`;
  }
  if (/\p{Cc}/u.test(name)) return "A name can't contain a line break or a tab.";
  if (characters.some((c) => INVISIBLE.test(c) && !NEEDED_INVISIBLE.has(c))) {
    return "A name can't contain invisible characters.";
  }
  if (/["\\]/.test(name)) return 'A name can\'t contain " or \\.';
  if (!READABLE.test(name)) return 'A name needs at least one letter, number or symbol.';
  return null;
}
