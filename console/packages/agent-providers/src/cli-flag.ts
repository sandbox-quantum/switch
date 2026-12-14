import { isAbsolute } from 'node:path';
import { execProvider, findOnPath } from './provider-process';

const answers = new Map<string, Promise<boolean>>();

/**
 * Whether `binaryPath`'s help (`args`, e.g. `['--help']`) names `flag`, asked
 * once per binary and arguments for as long as the process runs. For an
 * option an older CLI would refuse to start with: Switch passes it only when
 * the installed CLI has it. A bare name is looked up on the session's PATH
 * first, and the answer kept for the file it finds, since another session's
 * PATH can find another. No answer (the CLI is missing, slow or fails) counts
 * as no.
 */
export async function cliHasFlag(
  binaryPath: string,
  args: readonly string[],
  flag: string,
  env: Record<string, string>
): Promise<boolean> {
  const binary = isAbsolute(binaryPath) ? binaryPath : await findOnPath(binaryPath, env.PATH);
  if (!binary) return false;
  const key = JSON.stringify([binary, args, flag]);
  let answer = answers.get(key);
  if (!answer) {
    const named = new RegExp(`(^|[\\s,])${flag.replace(/[-]/g, '\\-')}(?=[\\s,=]|$)`, 'm');
    // Some CLIs exit non-zero after printing their help; what they printed counts.
    answer = execProvider(binary, args, { env, timeout: 15_000 }).then(
      ({ stdout, stderr }) => named.test(`${stdout}\n${stderr}`),
      (error: { stdout?: unknown; stderr?: unknown }) =>
        named.test(`${String(error.stdout ?? '')}\n${String(error.stderr ?? '')}`)
    );
    answers.set(key, answer);
  }
  return answer;
}
