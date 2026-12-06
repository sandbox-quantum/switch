import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';

/**
 * Sign in to `serverId` again through its browser sign-in, as a first-run
 * page asks when the server wants a fresh sign-in before it goes on. True once
 * signed in, false when the person closed the sign-in, and a failed sign-in
 * raises with what went wrong.
 */
export async function signInAgain(serverId: string): Promise<boolean> {
  if (await switchServersStore.oidcLogin(serverId, null, false)) return true;
  const failure = switchServersStore.signInError(serverId);
  if (failure !== null) throw new Error(failure);
  return false;
}
