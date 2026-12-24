import { describe, expect, it } from 'vitest';
import { RpcError, serializeRpcError } from '@shared/lib/ipc/rpc-error';
import { cloudBoxesFull } from './cloud-boxes-full';

/** As the main process raises it, carried across IPC as the renderer receives it. */
function refusal(max: number | null): RpcError {
  const error = Object.assign(new Error('You have reached your cloud box limit.'), {
    name: 'CloudBoxesFullError',
    max,
  });
  return new RpcError(serializeRpcError(error));
}

describe('cloudBoxesFull', () => {
  it('says the limit, with the number the server set', () => {
    expect(cloudBoxesFull(refusal(2))).toEqual({
      title: 'You’ve reached your cloud box limit',
      line: 'You have a cloud box in 2 workspaces, which is the most you can have. To use Switch Cloud here, leave a workspace you no longer need, or contact us to raise your limit.',
      helper: 'You can still add an agent that runs on your own computer.',
    });
  });

  it('never writes a number of its own when the server sent none', () => {
    const notice = cloudBoxesFull(refusal(null));
    expect(notice?.line).toMatch(/^You have a cloud box in as many workspaces as you can have\./);
    expect(notice?.line).not.toMatch(/\d/);
  });

  it('never shows the server’s own wording or a code', () => {
    const notice = cloudBoxesFull(refusal(8));
    const text = `${notice?.title} ${notice?.line} ${notice?.helper}`;
    expect(text).not.toContain('person_boxes_full');
    expect(text).not.toContain('reached your cloud box limit.');
  });

  it('is not this notice for any other failure', () => {
    expect(cloudBoxesFull(new Error('nope'))).toBeNull();
    expect(cloudBoxesFull(null)).toBeNull();
    expect(cloudBoxesFull(new RpcError(serializeRpcError(new Error('None free.'))))).toBeNull();
    const gateway = Object.assign(new Error('Conflict'), {
      name: 'GatewayError',
      code: 'person_boxes_full',
    });
    expect(cloudBoxesFull(new RpcError(serializeRpcError(gateway)))).toBeNull();
  });
});
