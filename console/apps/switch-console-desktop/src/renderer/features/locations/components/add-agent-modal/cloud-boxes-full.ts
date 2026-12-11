import { RpcError } from '@shared/lib/ipc/rpc-error';

/** What the new-agent form says when the person may have no more cloud boxes. */
export type CloudBoxesFull = { title: string; line: string; helper: string };

/**
 * The notice for a claim refused because the person already has a cloud box in
 * as many workspaces as they may (`CloudBoxesFullError` in the main process),
 * or null for any other outcome. The number comes from the server's setting,
 * never written here. A limit, not a failure: nothing to retry or wait for.
 */
export function cloudBoxesFull(error: unknown): CloudBoxesFull | null {
  if (!(error instanceof RpcError) || error.code !== 'CloudBoxesFullError') return null;
  const max = error.numberField('max');
  return {
    title: 'You’ve reached your cloud box limit',
    line: `${
      max === undefined
        ? 'You have a cloud box in as many workspaces as you can have.'
        : `You have a cloud box in ${max} workspaces, which is the most you can have.`
    } To use Switch Cloud here, leave a workspace you no longer need, or contact us to raise your limit.`,
    helper: 'You can still add an agent that runs on your own computer.',
  };
}
