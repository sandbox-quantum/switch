import { describe, expect, it, vi } from 'vitest';
import { COMPATIBLE_FOR_MS, createControllerRefusalProbe } from './controller-protocol-probe';

const SERVER = { url: 'https://switch.example', name: 'Example' };

function probe(statuses: number[], opts: { protocol?: () => Promise<string> } = {}) {
  let clock = 1_000;
  const fetchImpl = vi.fn(async () => {
    const status = statuses.shift() ?? 422;
    return new Response('{}', {
      status,
      headers: status === 426 ? { 'switch-controller-protocol-accepts': '2' } : {},
    });
  });
  const refusal = createControllerRefusalProbe({
    fetch: fetchImpl as unknown as typeof fetch,
    now: () => clock,
    protocol: opts.protocol ?? (async () => '3'),
    server: async (id) => (id === 'gone' ? null : SERVER),
  });
  return {
    refusal,
    fetchImpl,
    advance: (ms: number) => {
      clock += ms;
    },
  };
}

describe('createControllerRefusalProbe', () => {
  it('asks once and keeps a yes for six hours', async () => {
    const { refusal, fetchImpl, advance } = probe([422]);
    expect(await refusal('s1')).toBeNull();
    advance(COMPATIBLE_FOR_MS - 1);
    expect(await refusal('s1')).toBeNull();
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    advance(1);
    expect(await refusal('s1')).toBeNull();
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  it('sends an empty enrollment with the protocol header', async () => {
    const { refusal, fetchImpl } = probe([422]);
    await refusal('s1');
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example/v1/management/controllers/enroll');
    expect(init.body).toBe('{}');
    expect((init.headers as Record<string, string>)['Switch-Controller-Protocol']).toBe('3');
  });

  it('never keeps a no, so an upgraded server is seen at the next heal', async () => {
    const { refusal, fetchImpl } = probe([426, 426, 422]);
    expect(await refusal('s1')).toBe(
      'Example accepts agent controller protocol 2, but this Console’s controller speaks 3. Upgrade the server to move agents onto it.'
    );
    expect(await refusal('s1')).not.toBeNull();
    expect(await refusal('s1')).toBeNull();
    expect(await refusal('s1')).toBeNull();
    expect(fetchImpl).toHaveBeenCalledTimes(3);
  });

  it('asks again for another server or a new controller protocol', async () => {
    let protocol = '3';
    const { refusal, fetchImpl } = probe([], { protocol: async () => protocol });
    await refusal('s1');
    await refusal('s2');
    protocol = '4';
    await refusal('s1');
    expect(fetchImpl).toHaveBeenCalledTimes(3);
  });

  it('throws for a server Console no longer knows', async () => {
    const { refusal, fetchImpl } = probe([]);
    await expect(refusal('gone')).rejects.toThrow('Console no longer knows this Switch server.');
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});
