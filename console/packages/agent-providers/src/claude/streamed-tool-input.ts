/** Longer values are a call's content (a file's text), not what names the call. */
const VALUE_LIMIT = 4_000;

/**
 * Reads a tool call's input while Claude is still writing it, for the short
 * top-level strings that say what the call is about: a path, a command, a
 * query. The input streams as fragments of one JSON object, cut anywhere, and
 * each fragment is read once, so a long file's content costs no more than its
 * length.
 */
export class StreamedToolInput {
  /** The top-level string values written whole so far, by key. */
  readonly fields: Record<string, string> = {};

  private depth = 0;
  private inString = false;
  private escaped = false;
  private afterColon = false;
  private key: string | null = null;
  /** The raw text of the top-level string being read; null for one that is not kept. */
  private raw: string | null = null;
  private unreadable = false;

  /** Takes the next fragment, and says whether it finished a value. */
  push(fragment: string): boolean {
    let finished = false;
    for (let at = 0; at < fragment.length && !this.unreadable; at += 1) {
      const char = fragment[at]!;
      if (this.inString) {
        if (this.escaped) {
          this.escaped = false;
        } else if (char === '\\') {
          this.escaped = true;
        } else if (char === '"') {
          this.inString = false;
          if (this.depth === 1 && this.closeString()) finished = true;
          continue;
        }
        if (this.raw !== null) {
          this.raw = this.raw.length < VALUE_LIMIT ? this.raw + char : null;
        }
        continue;
      }
      if (char === '"') {
        this.inString = true;
        this.raw = this.depth === 1 && (!this.afterColon || this.key !== null) ? '' : null;
      } else if (char === '{' || char === '[') {
        this.depth += 1;
      } else if (char === '}' || char === ']') {
        this.depth -= 1;
      } else if (this.depth === 1 && char === ':') {
        this.afterColon = true;
      } else if (this.depth === 1 && char === ',') {
        this.afterColon = false;
        this.key = null;
      }
    }
    return finished;
  }

  /** Ends a top-level string: a key names the value to come, a value is kept under its key. */
  private closeString(): boolean {
    const raw = this.raw;
    this.raw = null;
    if (!this.afterColon) {
      this.key = raw === null ? null : this.decode(raw);
      return false;
    }
    const key = this.key;
    this.key = null;
    if (key === null || raw === null) return false;
    const value = this.decode(raw);
    if (value === null) return false;
    this.fields[key] = value;
    return true;
  }

  /**
   * A string that does not decode means the fragments are not the JSON this
   * expects. Nothing more is read: the whole input arrives with the finished
   * message, and the call is titled from that.
   */
  private decode(raw: string): string | null {
    try {
      const value: unknown = JSON.parse(`"${raw}"`);
      if (typeof value === 'string') return value;
    } catch {
      // Falls through to stop reading.
    }
    this.unreadable = true;
    return null;
  }
}
