/**
 * Whether the `cursor` provider runs as Grok Build, which Cursor became on
 * 2026-11-30: the Switch server's `grok_build` feature flag, as this process
 * last learned it. Off, the provider is Cursor's CLI exactly as before (its
 * name, the CLIs looked for, the install, the sign-in and the keys); on, it is
 * Grok Build, still under the id `cursor` so agents made before keep running.
 *
 * An agent controller sets it from its server's status answers, and Switch
 * Console's main process from the flags of the servers it is connected to.
 * It is kept in this process's environment, so the processes it starts (an
 * agent host, a provider check) read the same answer. It is off until set.
 */
export const GROK_BUILD_FLAG = 'grok_build';

/** The environment variable that carries it to the processes this one starts. */
export const GROK_BUILD_ENV = 'SWITCH_GROK_BUILD';

function environment(): Record<string, string | undefined> | null {
  return typeof process === 'undefined' ? null : process.env;
}

/** Whether the `cursor` provider is Grok Build in this process. */
export function grokBuildEnabled(): boolean {
  return environment()?.[GROK_BUILD_ENV] === '1';
}

/** Turns it on or off for this process and what it starts from now on; true when that changed it. */
export function setGrokBuildEnabled(on: boolean): boolean {
  const env = environment();
  if (!env || grokBuildEnabled() === on) return false;
  if (on) env[GROK_BUILD_ENV] = '1';
  else delete env[GROK_BUILD_ENV];
  return true;
}
