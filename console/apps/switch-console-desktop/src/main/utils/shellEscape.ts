/**
 * Shared POSIX shell escaping utility.
 *
 * Uses single-quote wrapping, which prevents all variable expansion,
 * command substitution, and globbing. Embedded single quotes are handled
 * by ending the quoted region, inserting an escaped single quote, and
 * re-opening the quoted region.
 */
export function quoteShellArg(arg: string): string {
  return `'${arg.replace(/'/g, "'\\''")}'`;
}

/**
 * Escapes an argument for a POSIX shell command string that will itself be
 * wrapped in `quoteShellArg`.
 *
 * Embedded single quotes are represented by closing single quotes, quoting `'`
 * inside double quotes (`"'"`), and reopening single quotes so no backslash
 * escapes are introduced before the outer quoting layer.
 */
export function quoteNestedShellArg(arg: string): string {
  return `'${arg.replace(/'/g, "'\"'\"'")}'`;
}

/**
 * Escapes an argument for C shell (`csh` / `tcsh`).
 *
 * In csh/tcsh, backslash does not escape single quotes, `!` triggers history
 * expansion even inside single quotes unless preceded by `\`, and literal
 * newlines inside quotes must be preceded by `\`. Embedded single quotes are
 * represented by closing single quotes, quoting `'` inside double quotes
 * (`"'"`), and reopening single quotes.
 */
export function quoteCshArg(arg: string): string {
  return `'${arg.replace(/'/g, "'\"'\"'").replace(/!/g, '\\!').replace(/\n/g, '\\\n')}'`;
}

/**
 * Validates that a string is a safe POSIX environment variable name.
 * Must start with a letter or underscore, followed by letters, digits, or underscores.
 */
export function isValidEnvVarName(name: string): boolean {
  return /^[A-Za-z_][A-Za-z0-9_]*$/.test(name);
}
