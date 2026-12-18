/** A line at least this long was broken only to wrap it. */
const WRAPPED_AT = 60;

/**
 * The license with the hard line breaks it was wrapped at taken out, so it
 * wraps to the panel's width. A line broken well short of the wrapping column
 * ends there on purpose (a heading, a list), and a paragraph indented as a
 * whole, such as the centred title of the Apache License, keeps its lines.
 */
export function reflowLicense(text: string): string {
  return text
    .split(/\n[ \t]*\n/)
    .map((paragraph) => {
      const lines = paragraph.split('\n');
      if (lines.every((line) => /^\s{10,}/.test(line))) return paragraph;
      return lines.reduce((joined, line, index) => {
        if (index === 0) return line.trimEnd();
        const wrapped = (lines[index - 1] ?? '').trimEnd().length >= WRAPPED_AT;
        return `${joined}${wrapped ? ' ' : '\n'}${wrapped ? line.trim() : line.trimEnd()}`;
      }, '');
    })
    .join('\n\n');
}
