import { open } from 'node:fs/promises';
import { execProvider } from '../provider-process';

/** The oldest Node.js Pi 1.8 runs on (its package's `engines`). Older ones crash it as it starts. */
export const PI_MIN_NODE = [22, 19, 0] as const;

/** `version` (`v22.12.0`, `22.19.0`) as numbers; null when it is not one. */
export function parseNodeVersion(version: string): [number, number, number] | null {
  const match = /^v?(\d+)\.(\d+)\.(\d+)/.exec(version.trim());
  return match ? [Number(match[1]), Number(match[2]), Number(match[3])] : null;
}

/** Whether `version` is older than `PI_MIN_NODE`. */
export function isTooOldForPi(version: readonly [number, number, number]): boolean {
  for (let index = 0; index < 3; index++) {
    if (version[index]! !== PI_MIN_NODE[index]) return version[index]! < PI_MIN_NODE[index];
  }
  return false;
}

export function piNodeTooOldMessage(version: string): string {
  return `Pi needs Node.js ${PI_MIN_NODE.join('.')} or newer, and the node it runs with on the execution machine is ${version}. Install a newer Node.js there, then check again.`;
}

/**
 * The node that starts the executable at `binaryPath`, or null when it is not
 * started by Node.js: npm's `pi` (`#!/usr/bin/env node`, so the node on
 * PATH), a script whose first line names a node, or the `.cmd` npm writes on
 * Windows.
 */
async function nodeOf(binaryPath: string): Promise<string | null> {
  let head: string;
  try {
    const file = await open(binaryPath, 'r');
    try {
      const buffer = Buffer.alloc(512);
      const { bytesRead } = await file.read(buffer, 0, buffer.length, 0);
      head = buffer.subarray(0, bytesRead).toString('utf8');
    } finally {
      await file.close();
    }
  } catch {
    return null;
  }
  if (head.startsWith('#!')) {
    const [command, ...args] = (head.split('\n')[0] ?? '').slice(2).trim().split(/\s+/);
    if (command && /(^|\/)env$/.test(command)) return args.includes('node') ? 'node' : null;
    return command && /(^|\/)node$/.test(command) ? command : null;
  }
  return /\.cmd$/i.test(binaryPath) && /\bnode(\.exe)?\b/i.test(head) ? 'node' : null;
}

/**
 * Why Pi cannot start on the Node.js it would run with, or null when it can
 * or that cannot be told: Pi is not a Node.js script, or its node does not
 * answer. A bare `node` is the one `env`'s PATH finds, as Pi's first line
 * finds it.
 */
export async function piNodeProblem(
  binaryPath: string,
  env: Record<string, string>
): Promise<string | null> {
  const node = await nodeOf(binaryPath);
  if (!node) return null;
  let stdout: string;
  try {
    ({ stdout } = await execProvider(node, ['--version'], { env, timeout: 10_000 }));
  } catch {
    return null;
  }
  const version = parseNodeVersion(stdout);
  return version && isTooOldForPi(version) ? piNodeTooOldMessage(stdout.trim()) : null;
}
