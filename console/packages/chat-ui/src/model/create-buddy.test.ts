import { describe, it, expect, vi, beforeEach } from 'vitest';
import {
  BOX_NOT_READY_MESSAGE,
  BOX_READY_RETRY_MS,
  BOX_READY_WAIT_MS,
  BUDDY_BEING_CREATED_MESSAGE,
  BUDDY_EXISTS_UNLISTED_MESSAGE,
  BuddyTemplateRefused,
  createBuddy,
  type CreateBuddyDeps,
  type TemplateRunResult,
} from './create-buddy';

describe('createBuddy', () => {
  const person = { name: 'Alice', email: 'alice@example.com' };
  const provider = 'claude-code';
  const machine = 'controller-1';
  const template = { content: 'template content', name: 'switch-buddy' };

  let deps: CreateBuddyDeps;

  beforeEach(() => {
    deps = {
      listAgents: vi.fn(),
      getTemplate: vi.fn(),
      runTemplate: vi.fn(),
      recordRun: vi.fn(),
    };
    vi.mocked(deps.getTemplate).mockResolvedValue(template);
  });

  it('returns existing buddy if found', async () => {
    const existing = {
      agentId: 'agent-1',
      name: 'switch-buddy-alice',
      template: { id: 'official:switch-buddy', key: 'buddy' },
    };
    vi.mocked(deps.listAgents).mockResolvedValue([existing]);

    const result = await createBuddy(person, provider, machine, deps);

    expect(result).toEqual({ agentId: 'agent-1', name: 'switch-buddy-alice' });
    expect(deps.runTemplate).not.toHaveBeenCalled();
  });

  it('creates new buddy when none exists', async () => {
    vi.mocked(deps.listAgents).mockResolvedValue([]);
    vi.mocked(deps.runTemplate).mockResolvedValue({
      kind: 'created',
      agentId: 'agent-2',
      name: 'switch-buddy-alice',
    });

    const result = await createBuddy(person, provider, machine, deps);

    expect(result).toEqual({ agentId: 'agent-2', name: 'switch-buddy-alice' });
    expect(deps.runTemplate).toHaveBeenCalledWith({
      content: template.content,
      name: template.name,
      agentName: 'switch-buddy-alice',
      provider,
      machine,
    });
  });

  it('records run after creation', async () => {
    vi.mocked(deps.listAgents).mockResolvedValue([]);
    vi.mocked(deps.runTemplate).mockResolvedValue({
      kind: 'created',
      agentId: 'agent-2',
      name: "Alice's assistant",
    });

    await createBuddy(person, provider, machine, deps);

    expect(deps.recordRun).toHaveBeenCalled();
  });

  it('retries with next name when name is taken', async () => {
    vi.mocked(deps.listAgents).mockResolvedValue([{ agentId: 'agent-other', name: 'Other agent' }]);
    vi.mocked(deps.runTemplate)
      .mockResolvedValueOnce({ kind: 'name_taken' } as TemplateRunResult)
      .mockResolvedValueOnce({
        kind: 'created',
        agentId: 'agent-2',
        name: "Alice's helper",
      } as TemplateRunResult);

    const result = await createBuddy(person, provider, machine, deps);

    expect(result).toEqual({ agentId: 'agent-2', name: "Alice's helper" });
    expect(deps.runTemplate).toHaveBeenCalledTimes(2);
  });

  it('throws when template run fails', async () => {
    vi.mocked(deps.listAgents).mockResolvedValue([]);
    vi.mocked(deps.runTemplate).mockResolvedValue({
      kind: 'failed',
      message: 'Template execution failed',
    });

    await expect(createBuddy(person, provider, machine, deps)).rejects.toThrow(
      'Template execution failed'
    );
  });

  it('rethrows a failed template run as the same error', async () => {
    const failure = Object.assign(new Error('HTTP 401 Unauthorized'), { code: 'GatewayError' });
    vi.mocked(deps.listAgents).mockResolvedValue([]);
    vi.mocked(deps.runTemplate).mockRejectedValue(failure);

    const caught = await createBuddy(person, provider, machine, deps).catch((e: unknown) => e);

    expect(caught).toBe(failure);
  });

  it('throws when all name attempts exhausted', async () => {
    vi.mocked(deps.listAgents).mockResolvedValue([]);
    vi.mocked(deps.runTemplate).mockResolvedValue({ kind: 'name_taken' });

    await expect(createBuddy(person, provider, machine, deps)).rejects.toThrow(
      'Every name tried for switch-buddy is already taken'
    );
    expect(deps.runTemplate).toHaveBeenCalledTimes(5);
  });

  it('works without recordRun', async () => {
    deps.recordRun = undefined;
    vi.mocked(deps.listAgents).mockResolvedValue([]);
    vi.mocked(deps.runTemplate).mockResolvedValue({
      kind: 'created',
      agentId: 'agent-2',
      name: "Alice's assistant",
    });

    const result = await createBuddy(person, provider, machine, deps);

    expect(result).toEqual({ agentId: 'agent-2', name: "Alice's assistant" });
  });

  it('uses email fallback when name is null', async () => {
    const personNoName = { name: null, email: 'bob@example.com' };
    vi.mocked(deps.listAgents).mockResolvedValue([]);
    vi.mocked(deps.runTemplate).mockResolvedValue({
      kind: 'created',
      agentId: 'agent-3',
      name: "bob's assistant",
    });

    const result = await createBuddy(personNoName, provider, machine, deps);

    expect(result.agentId).toBe('agent-3');
    expect(deps.runTemplate).toHaveBeenCalled();
  });

  it('accumulates taken names across retries', async () => {
    vi.mocked(deps.listAgents).mockResolvedValue([{ agentId: 'agent-1', name: 'First taken' }]);
    vi.mocked(deps.runTemplate)
      .mockResolvedValueOnce({ kind: 'name_taken' } as TemplateRunResult)
      .mockResolvedValueOnce({ kind: 'name_taken' } as TemplateRunResult)
      .mockResolvedValueOnce({
        kind: 'created',
        agentId: 'agent-2',
        name: "Alice's helper",
      } as TemplateRunResult);

    const result = await createBuddy(person, provider, machine, deps);

    expect(result.agentId).toBe('agent-2');
    expect(deps.runTemplate).toHaveBeenCalledTimes(3);
    const names = vi.mocked(deps.runTemplate).mock.calls.map((call) => call[0].agentName);
    expect(new Set(names).size).toBe(3);
  });

  describe('a buddy made meanwhile elsewhere', () => {
    const elsewhere = {
      agentId: 'agent-web',
      name: 'switch-buddy-alice',
      template: { id: 'official:switch-buddy', key: 'buddy' },
    };

    it('answers the buddy the server refused a second of (buddy_exists)', async () => {
      vi.mocked(deps.listAgents).mockResolvedValueOnce([]).mockResolvedValueOnce([elsewhere]);
      vi.mocked(deps.runTemplate).mockResolvedValue({ kind: 'buddy_exists' });

      const result = await createBuddy(person, provider, machine, deps);

      expect(result).toEqual({ agentId: 'agent-web', name: 'switch-buddy-alice' });
      expect(deps.runTemplate).toHaveBeenCalledTimes(1);
      expect(deps.recordRun).not.toHaveBeenCalled();
    });

    it('fails loud when the server has a buddy the agents do not list yet', async () => {
      vi.mocked(deps.listAgents).mockResolvedValue([]);
      vi.mocked(deps.runTemplate).mockResolvedValue({ kind: 'buddy_exists' });

      const caught = await createBuddy(person, provider, machine, deps).catch((e: unknown) => e);

      expect(caught).toBeInstanceOf(BuddyTemplateRefused);
      expect((caught as Error).message).toBe(BUDDY_EXISTS_UNLISTED_MESSAGE);
      expect(deps.runTemplate).toHaveBeenCalledTimes(1);
    });

    it('answers the buddy whose name was taken, rather than trying the next name', async () => {
      vi.mocked(deps.listAgents).mockResolvedValueOnce([]).mockResolvedValueOnce([elsewhere]);
      vi.mocked(deps.runTemplate).mockResolvedValue({ kind: 'name_taken' });

      const result = await createBuddy(person, provider, machine, deps);

      expect(result).toEqual({ agentId: 'agent-web', name: 'switch-buddy-alice' });
      expect(deps.runTemplate).toHaveBeenCalledTimes(1);
    });

    it('skips every name the fresh list holds when the taken name is not the buddy', async () => {
      vi.mocked(deps.listAgents)
        .mockResolvedValueOnce([])
        .mockResolvedValueOnce([
          // Made by another template, so not the buddy, whatever its name.
          {
            agentId: 'agent-x',
            name: 'switch-buddy-alice-2',
            template: { id: 'official:other', key: 'helper' },
          },
        ]);
      vi.mocked(deps.runTemplate)
        .mockResolvedValueOnce({ kind: 'name_taken' })
        .mockResolvedValueOnce({
          kind: 'created',
          agentId: 'agent-3',
          name: 'switch-buddy-alice-3',
        });

      await createBuddy(person, provider, machine, deps);

      expect(vi.mocked(deps.runTemplate).mock.calls.map(([input]) => input.agentName)).toEqual([
        'switch-buddy-alice',
        'switch-buddy-alice-3',
      ]);
    });
  });

  describe('while another run is making the buddy (buddy_being_created)', () => {
    function fakeClock() {
      let clock = 0;
      const waits: number[] = [];
      deps.now = () => clock;
      deps.sleep = async (ms) => {
        waits.push(ms);
        clock += ms;
      };
      return waits;
    }
    const made = {
      agentId: 'agent-other',
      name: 'switch-buddy-alice',
      template: { id: 'official:switch-buddy', key: 'buddy' },
    };

    it('answers the buddy that run made, once it is listed', async () => {
      vi.mocked(deps.listAgents).mockResolvedValueOnce([]).mockResolvedValueOnce([made]);
      vi.mocked(deps.runTemplate).mockResolvedValue({ kind: 'being_created' });
      const waits = fakeClock();

      const result = await createBuddy(person, provider, machine, deps);

      expect(result).toEqual({ agentId: 'agent-other', name: 'switch-buddy-alice' });
      expect(deps.runTemplate).toHaveBeenCalledTimes(1);
      expect(waits).toEqual([]);
      expect(deps.recordRun).not.toHaveBeenCalled();
    });

    it('waits and tries again while it is not listed, then makes it when the run is free', async () => {
      vi.mocked(deps.listAgents).mockResolvedValue([]);
      vi.mocked(deps.runTemplate)
        .mockResolvedValueOnce({ kind: 'being_created' })
        .mockResolvedValueOnce({ kind: 'created', agentId: 'agent-4', name: 'switch-buddy-alice' });
      const waits = fakeClock();

      const result = await createBuddy(person, provider, machine, deps);

      expect(result).toEqual({ agentId: 'agent-4', name: 'switch-buddy-alice' });
      expect(waits).toEqual([BOX_READY_RETRY_MS]);
    });

    it('fails loud once the wait runs out with no buddy listed', async () => {
      vi.mocked(deps.listAgents).mockResolvedValue([]);
      vi.mocked(deps.runTemplate).mockResolvedValue({ kind: 'being_created' });
      const waits = fakeClock();

      const caught = await createBuddy(person, provider, machine, deps).catch((e: unknown) => e);

      expect(caught).toBeInstanceOf(BuddyTemplateRefused);
      expect((caught as Error).message).toBe(BUDDY_BEING_CREATED_MESSAGE);
      expect(waits.reduce((a, b) => a + b, 0)).toBe(BOX_READY_WAIT_MS);
      expect(deps.recordRun).not.toHaveBeenCalled();
    });
  });

  describe('on a Switch Cloud box getting ready (10a)', () => {
    function fakeClock() {
      let clock = 0;
      const waits: number[] = [];
      deps.now = () => clock;
      deps.sleep = async (ms) => {
        waits.push(ms);
        clock += ms;
      };
      return waits;
    }

    it('waits for the box, trying again, then makes switch-buddy', async () => {
      vi.mocked(deps.listAgents).mockResolvedValue([]);
      vi.mocked(deps.runTemplate)
        .mockResolvedValueOnce({ kind: 'starting' })
        .mockResolvedValueOnce({ kind: 'starting' })
        .mockResolvedValueOnce({ kind: 'created', agentId: 'agent-3', name: 'switch-buddy-alice' });
      const waits = fakeClock();

      const result = await createBuddy(person, provider, machine, deps);

      expect(result).toEqual({ agentId: 'agent-3', name: 'switch-buddy-alice' });
      expect(waits).toEqual([BOX_READY_RETRY_MS, BOX_READY_RETRY_MS]);
      // The same name each time: waiting isn't a taken name.
      expect(vi.mocked(deps.runTemplate).mock.calls.map(([input]) => input.agentName)).toEqual([
        'switch-buddy-alice',
        'switch-buddy-alice',
        'switch-buddy-alice',
      ]);
    });

    it('gives up after two minutes in plain words, never "never connected"', async () => {
      vi.mocked(deps.listAgents).mockResolvedValue([]);
      vi.mocked(deps.runTemplate).mockResolvedValue({ kind: 'starting' } as TemplateRunResult);
      const waits = fakeClock();

      await expect(createBuddy(person, provider, machine, deps)).rejects.toThrow(
        BOX_NOT_READY_MESSAGE
      );
      expect(waits.reduce((a, b) => a + b, 0)).toBe(BOX_READY_WAIT_MS);
      expect(deps.recordRun).not.toHaveBeenCalled();
    });
  });
});
