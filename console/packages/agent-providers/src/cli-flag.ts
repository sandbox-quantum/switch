import { commandOnPath, execProvider } from './provider-process';

const outputs = new Map<string, Promise<string | null>>();

/**
 * What `binaryPath args` prints, asked once per binary and arguments for as
 * long as the process runs. The binary is looked up first, as the launch looks
 * it up (`commandOnPath`), and the answer kept for the file it finds, since
 * another session's PATH can find another. Null when it can't be asked (the
 * CLI is missing, slow or fails without printing).
 */
export function cliOutput(
  binaryPath: string,
  args: readonly string[],
  env: Record<string, string>
): Promise<string | null> {
  return commandOnPath(binaryPath, env).then((binary) => {
    if (!binary) return null;
    const key = JSON.stringify([binary, args]);
    let output = outputs.get(key);
    if (!output) {
      // Some CLIs exit non-zero after printing their help; what they printed counts.
      output = execProvider(binary, args, { env, timeout: 15_000 }).then(
        ({ stdout, stderr }) => `${stdout}\n${stderr}`,
        (error: { stdout?: unknown; stderr?: unknown }) => {
          const printed = `${String(error.stdout ?? '')}\n${String(error.stderr ?? '')}`;
          return printed.trim() ? printed : null;
        }
      );
      outputs.set(key, output);
    }
    return output;
  });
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
