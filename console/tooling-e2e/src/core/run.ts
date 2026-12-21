/**
 * The run id, and every name built from it.
 *
 * On a deployed environment many runs share one tenant over time, so whatever a
 * run creates has to be recognisable as that run's: list assertions filter on
 * it, teardown deletes by it, and the scheduled wipe finds leftovers by the
 * shared prefix. That only holds if no scenario ever builds a raw name itself,
 * so every name goes through {@link NameScope.name}.
 *
 * Names are `e2e-<runId><scope>-<role>`: the run, then a character per scenario so
 * two scenarios can both ask for a `sender` without colliding, then what the
 * thing is for.
 */

/** Everything the harness creates starts with this. */
export const ARTIFACT_PREFIX = 'e2e-';

/**
 * The whole shape of a name {@link NameScope.name} builds: the prefix, a
 * six-character run id, a scope letter, then the role. A name in a digit
 * scope (see `SCOPE_LETTERS`) does not match: widened to digits, the shape
 * would match names people type, such as `e2e-test123-bot`. The cleanup script
 * deletes by this, not by the prefix alone: people name their own test
 * agents and rooms `e2e-…` on a shared deployment too, and those are not the
 * harness's to remove.
 */
const ARTIFACT_NAME = /^e2e-[a-z0-9]{6}[a-z]-[a-z0-9._-]+$/;

export function isHarnessArtifact(name: string): boolean {
  return ARTIFACT_NAME.test(name);
}

/**
 * Mattermost usernames: lowercase, 3-22 chars, `[a-z0-9._-]`, must start
 * alphanumeric. Agent names become Mattermost bot usernames verbatim, so every
 * agent name has to pass this, bridged or not.
 */
export function isValidMattermostUsername(name: string): boolean {
  return /^[a-z0-9][a-z0-9._-]{2,21}$/.test(name);
}

/** Lowercase, filesystem- and Mattermost-username-safe run id. */
export function shortId(): string {
  return Math.random().toString(36).slice(2, 8).padEnd(6, '0');
}

// The letters come first (26 wipeable scopes, one character each); a run of
// more scenarios than letters goes on to single digits (10 more) and then
// two-digit codes (`00`..`99`, 100 more). Names in digit scopes are not
// recognised by the scheduled wipe (`NameScope.wipeable`), so only a stack
// thrown away after the run may use them.
const SCOPE_CODES: readonly string[] = [
  ...'abcdefghijklmnopqrstuvwxyz0123456789',
  ...Array.from({ length: 100 }, (_, i) => String(i).padStart(2, '0')),
];

export class RunContext {
  readonly runId: string;
  private scopes = 0;

  constructor(runId: string = shortId()) {
    if (!/^[a-z0-9]{6}$/.test(runId)) {
      throw new Error(`Run id '${runId}' must be six lowercase alphanumerics.`);
    }
    this.runId = runId;
  }

  /** A fresh set of names for one scenario (or one setup), distinct from every other scope's. */
  scope(): NameScope {
    const code = SCOPE_CODES[this.scopes];
    if (code === undefined) {
      throw new Error(`Run ${this.runId} ran out of name scopes (${SCOPE_CODES.length}).`);
    }
    this.scopes += 1;
    return new NameScope(this.runId, code);
  }

  /** How many scopes this run has handed out. */
  get scopesTaken(): number {
    return this.scopes;
  }

  /** Whether a name belongs to this run. */
  owns(name: string): boolean {
    return name.startsWith(`${ARTIFACT_PREFIX}${this.runId}`);
  }
}

export class NameScope {
  readonly runId: string;
  private readonly letter: string;
  private readonly used = new Set<string>();

  constructor(runId: string, letter: string) {
    this.runId = runId;
    this.letter = letter;
  }

  /**
   * Whether the scheduled wipe recognises this scope's names
   * (`isHarnessArtifact`): false for a digit scope, whose leftovers only a
   * stack thrown away after the run clears.
   */
  get wipeable(): boolean {
    return /^[a-z]$/.test(this.letter);
  }

  /**
   * The name for an agent, room or channel.
   *
   * `role` is kept short because the result has to fit a Mattermost username;
   * a name that does not is refused here rather than failing bot creation on
   * the bridge, where it surfaces only as a room that is never provisioned.
   * Asking for the same role twice is refused too: two artefacts sharing a name
   * would make teardown and every by-name lookup ambiguous.
   */
  name(role: string): string {
    const name = `${ARTIFACT_PREFIX}${this.runId}${this.letter}-${role}`;
    if (!isValidMattermostUsername(name)) {
      throw new Error(
        `Derived name '${name}' is not a valid Mattermost username ` +
          `(lowercase, 3-22 chars, [a-z0-9._-]). Shorten the role '${role}'.`
      );
    }
    if (this.used.has(name)) throw new Error(`Name '${name}' was already handed out.`);
    this.used.add(name);
    return name;
  }

  /**
   * `e2e-<runId><scope>`: the prefix of every request id this scope's requests
   * carry, which is how a server log line names the scenario it came from.
   */
  get tag(): string {
    return `${ARTIFACT_PREFIX}${this.runId}${this.letter}`;
  }

  /** A marker string unique to this scope, for grepping a transcript. */
  marker(label: string): string {
    return `SWITCH_E2E_${label.toUpperCase()}_${this.runId.toUpperCase()}${this.letter.toUpperCase()}`;
  }
}
