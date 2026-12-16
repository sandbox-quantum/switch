import { commandOnPath, execProvider } from './provider-process';

/** What a CLI printed, and whether it exited successfully. */
export interface CliRun {
  stdout: string;
  stderr: string;
  ok: boolean;
}

const runs = new Map<string, Promise<CliRun | null>>();

/**
 * Runs `binaryPath args` once per binary and arguments for as long as the
 * process runs. The binary is looked up first, as the launch looks it up
 * (`commandOnPath`), and the answer kept for the file it finds, since another
 * session's PATH can find another. Null when it can't be run at all (missing,
 * or failing without printing).
 */
export function cliRun(
  binaryPath: string,
  args: readonly string[],
  env: Record<string, string>
): Promise<CliRun | null> {
  return commandOnPath(binaryPath, env).then((binary) => {
    if (!binary) return null;
    const key = JSON.stringify([binary, args]);
    let run = runs.get(key);
    if (!run) {
      run = execProvider(binary, args, { env, timeout: 15_000 }).then(
        ({ stdout, stderr }) => ({ stdout, stderr, ok: true }),
        (error: { stdout?: unknown; stderr?: unknown }) => {
          const stdout = String(error.stdout ?? '');
          const stderr = String(error.stderr ?? '');
          return `${stdout}${stderr}`.trim() ? { stdout, stderr, ok: false } : null;
        }
      );
      runs.set(key, run);
    }
    return run;
  });
}

/**
 * All a CLI printed for `args`, whatever its exit: some CLIs exit non-zero
 * after printing their help, and what they printed counts.
 */
export async function cliOutput(
  binaryPath: string,
  args: readonly string[],
  env: Record<string, string>
): Promise<string | null> {
  const run = await cliRun(binaryPath, args, env);
  return run ? `${run.stdout}\n${run.stderr}` : null;
}

/**
 * Whether `binaryPath`'s help (`args`, e.g. `['--help']`) names `flag`: for an
 * option an older CLI would refuse to start with, which Switch passes only
 * when the installed CLI has it. No answer counts as no.
 */
export async function cliHasFlag(
  binaryPath: string,
  args: readonly string[],
  flag: string,
  env: Record<string, string>
): Promise<boolean> {
  const output = await cliOutput(binaryPath, args, env);
  if (output === null) return false;
  const named = new RegExp(`(^|[\\s,])${flag.replace(/[-]/g, '\\-')}(?=[\\s,=]|$)`, 'm');
  return named.test(output);
}

/** The first `major.minor.patch` the CLI prints for `args` (e.g. `--version`), or null. */
export async function cliVersion(
  binaryPath: string,
  args: readonly string[],
  env: Record<string, string>
): Promise<string | null> {
  const output = await cliOutput(binaryPath, args, env);
  return output?.match(/\d+\.\d+\.\d+/)?.[0] ?? null;
}

/**
 * Whether the installed CLI's version is at least `minimum` (`major.minor.patch`):
 * for a CLI an older version of which would ignore the variable or setting
 * that points it at the session's skills. An unknown version counts as no.
 */
export async function cliVersionAtLeast(
  binaryPath: string,
  args: readonly string[],
  minimum: string,
  env: Record<string, string>
): Promise<boolean> {
  const version = await cliVersion(binaryPath, args, env);
  if (version === null) return false;
  const have = version.split('.').map(Number);
  const need = minimum.split('.').map(Number);
  for (let index = 0; index < 3; index++)
    if (have[index] !== need[index]) return have[index]! > need[index]!;
  return true;
}
