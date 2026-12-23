import { describe, expect, it } from 'vitest';
import { ControllerApiError } from './api';
import { silentLogger } from './log';
import { executeOperation, type OperationDeps, processPendingOperations } from './operations';
import type { AgentAssignment, Operation, OperationResult, ProviderStatus } from './schemas';

function entry(desired: 'running' | 'stopped' = 'running'): AgentAssignment {
  return {
    agent_id: 'agent-1',
    revision: 1,
    desired_state: desired,
    definition: {
      name: 'scout',
      display_name: null,
      icon_url: null,
      provider: 'claude',
      model: null,
      advanced_config: {},
      instructions: '',
      auto_approve: false,
      auto_mode: false,
      directory: null,
      isolation: 'shared',
    },
  };
}

function operation(overrides: Partial<Operation>): Operation {
  return {
    id: 'op-1',
    kind: 'agent.restart',
    agent_id: 'agent-1',
    params: {},
    created_at: '2026-01-01T00:00:00Z',
    ...overrides,
  };
}

const claudeStatus: ProviderStatus = {
  provider: 'claude',
  installed: true,
  version: '2.0.0',
  auth: 'ok',
  auth_source: 'local',
  checked_at: '2026-01-01T00:00:00Z',
};

function deps(overrides: Partial<OperationDeps> = {}) {
  const restarted: string[] = [];
  const rechecked: string[] = [];
  const results = new Map<string, OperationResult>();
  const value: OperationDeps = {
    client: {
      pendingOperations: async () => [],
      claimOperation: async (id) => operation({ id }),
      operationResult: async (id, result) => {
        results.set(id, result);
      },
    },
    assignment: () => ({ revision: 1, agents: [entry()] }),
    restartAgent: async (agent) => {
      restarted.push(agent.agent_id);
      return null;
    },
    recheckProvider: async (provider) => {
      rechecked.push(provider);
      return claudeStatus;
    },
    takeUpLogin: async () => ({ status: claudeStatus, problem: null }),
    signInWithBrowser: async () => ({ outcome: 'succeeded' }),
    restartController: () => null,
    log: silentLogger,
    ...overrides,
  };
  return { deps: value, restarted, rechecked, results };
}

describe('executeOperation', () => {
  it('restarts an assigned running agent', async () => {
    const { deps: d, restarted } = deps();
    expect(await executeOperation(operation({}), d)).toEqual({ outcome: 'succeeded' });
    expect(restarted).toEqual(['agent-1']);
  });

  it('reports why a restart failed', async () => {
    const { deps: d } = deps({
      restartAgent: async () => ({ reason: 'provider_not_installed', detail: 'no claude' }),
    });
    expect(await executeOperation(operation({}), d)).toEqual({
      outcome: 'failed',
      error: { code: 'provider_not_installed', message: 'no claude' },
    });
  });

  it('refuses to restart an agent that is not assigned, not running, or not named', async () => {
    const { deps: d, restarted } = deps();
    expect(await executeOperation(operation({ agent_id: 'agent-9' }), d)).toMatchObject({
      outcome: 'failed',
      error: { code: 'not_assigned' },
    });
    expect(await executeOperation(operation({ agent_id: null }), d)).toMatchObject({
      error: { code: 'validation_error' },
    });
    const stopped = deps({ assignment: () => ({ revision: 1, agents: [entry('stopped')] }) });
    expect(await executeOperation(operation({}), stopped.deps)).toMatchObject({
      error: { code: 'validation_error' },
    });
    expect(restarted).toEqual([]);
  });

  it('rechecks a provider and returns its status', async () => {
    const { deps: d, rechecked } = deps();
    expect(
      await executeOperation(
        operation({ kind: 'provider.recheck', agent_id: null, params: { provider: 'claude' } }),
        d
      )
    ).toEqual({ outcome: 'succeeded', output: { provider: claudeStatus } });
    expect(rechecked).toEqual(['claude']);
    expect(
      await executeOperation(
        operation({ kind: 'provider.recheck', agent_id: null, params: { provider: 'gemini' } }),
        d
      )
    ).toMatchObject({ outcome: 'failed', error: { code: 'validation_error' } });
  });

  it('takes up a login given to the machine, and says why when it cannot', async () => {
    const login = (params: Record<string, unknown>) =>
      operation({ kind: 'provider.login', agent_id: null, params });
    const sealedStatus = { ...claudeStatus, auth_source: 'sealed' as const };
    const ok = deps({ takeUpLogin: async () => ({ status: sealedStatus, problem: null }) });
    expect(
      await executeOperation(login({ provider: 'claude', method: 'sealed', revision: 2 }), ok.deps)
    ).toEqual({ outcome: 'succeeded', output: { provider: sealedStatus } });
    const expired = deps({
      takeUpLogin: async () => ({
        status: { ...claudeStatus, auth: 'expired', auth_source: 'sealed' },
        problem: { code: 'provider_login_expired', message: 'It does not sign in.' },
      }),
    });
    expect(
      await executeOperation(login({ provider: 'claude', method: 'sealed' }), expired.deps)
    ).toEqual({
      outcome: 'failed',
      error: { code: 'provider_login_expired', message: 'It does not sign in.' },
    });
    expect(
      await executeOperation(login({ provider: 'claude', method: 'device_code' }), ok.deps)
    ).toMatchObject({ error: { code: 'operation_unsupported' } });
    expect(await executeOperation(login({ method: 'sealed' }), ok.deps)).toMatchObject({
      error: { code: 'validation_error' },
    });
  });

  it('refuses, running nothing, a provider operation naming a provider the controller does not offer now', async () => {
    // A box with its server's `additional_agent_providers` off offers no
    // flagged provider: nothing about Copilot runs there, as before it could.
    const taken: string[] = [];
    const checked: string[] = [];
    const box = deps({
      offered: (provider) => provider !== 'copilot',
      takeUpLogin: async (provider) => {
        taken.push(provider);
        return { status: claudeStatus, problem: null };
      },
      checkLogin: async (provider) => {
        checked.push(provider);
        return { verdict: 'ok' };
      },
      signOut: async () => ({ status: claudeStatus }),
    });
    const op = (kind: string, params: Record<string, unknown>) =>
      operation({ kind, agent_id: null, params: { provider: 'copilot', ...params } });
    for (const refused of [
      op('provider.recheck', {}),
      op('provider.login', { method: 'sealed' }),
      op('provider.login', { method: 'browser' }),
      op('provider.check_login', { sealed: {} }),
      op('provider.sign_out', {}),
    ])
      expect(await executeOperation(refused, box.deps)).toMatchObject({
        outcome: 'failed',
        error: { code: 'validation_error' },
      });
    expect(box.rechecked).toEqual([]);
    expect(taken).toEqual([]);
    expect(checked).toEqual([]);
    // Once offered (the flag on), the same operations run.
    const on = deps({ offered: () => true });
    expect(
      await executeOperation(
        operation({ kind: 'provider.recheck', agent_id: null, params: { provider: 'copilot' } }),
        on.deps
      )
    ).toMatchObject({ outcome: 'succeeded' });
    expect(on.rechecked).toEqual(['copilot']);
  });

  it('signs a provider out where the machine keeps its login, and says why it could not', async () => {
    const signOut = (params: Record<string, unknown>) =>
      operation({ kind: 'provider.sign_out', agent_id: null, params });
    const asked: string[] = [];
    const box = deps({
      signOut: async (provider) => {
        asked.push(provider);
        return provider === 'cursor'
          ? { status: claudeStatus }
          : { problem: { code: 'operation_unsupported', message: 'No sign-in kept.' } };
      },
    }).deps;
    expect(await executeOperation(signOut({ provider: 'cursor' }), box)).toEqual({
      outcome: 'succeeded',
      output: { provider: claudeStatus },
    });
    expect(await executeOperation(signOut({ provider: 'codex' }), box)).toEqual({
      outcome: 'failed',
      error: { code: 'operation_unsupported', message: 'No sign-in kept.' },
    });
    expect(asked).toEqual(['cursor', 'codex']);
    expect(await executeOperation(signOut({ provider: 'nope' }), box)).toMatchObject({
      error: { code: 'validation_error' },
    });
    // A controller that keeps no sign-in of its own (not a box).
    expect(await executeOperation(signOut({ provider: 'cursor' }), deps().deps)).toMatchObject({
      error: { code: 'operation_unsupported' },
    });
  });

  it('checks a login sent only to be checked, answering fixed words only', async () => {
    const check = (params: Record<string, unknown>) =>
      operation({ kind: 'provider.check_login', agent_id: null, params });
    const sealed = { alg: 'X25519-HKDF-SHA256-A256GCM', ciphertext: 'c' };
    const asked: unknown[] = [];
    const withVerdict = (verdict: 'ok' | 'rejected' | 'unsubscribed' | 'unreachable') =>
      deps({
        checkLogin: async (provider, given) => {
          asked.push([provider, given]);
          return { verdict };
        },
      }).deps;
    expect(await executeOperation(check({ provider: 'codex', sealed }), withVerdict('ok'))).toEqual(
      { outcome: 'succeeded', output: { verdict: 'ok' } }
    );
    expect(asked).toEqual([['codex', sealed]]);
    expect(
      await executeOperation(check({ provider: 'codex', sealed }), withVerdict('rejected'))
    ).toEqual({
      outcome: 'failed',
      error: { code: 'login_rejected', message: "The provider didn't accept this codex login." },
    });
    expect(
      await executeOperation(check({ provider: 'codex', sealed }), withVerdict('unreachable'))
    ).toMatchObject({ outcome: 'failed', error: { code: 'login_not_checked' } });
    // An OpenCode Go key whose account has no subscription: refused, saying so.
    expect(
      await executeOperation(check({ provider: 'opencode', sealed }), withVerdict('unsubscribed'))
    ).toMatchObject({
      outcome: 'failed',
      error: {
        code: 'login_rejected',
        message: expect.stringContaining('no OpenCode Go subscription'),
      },
    });
    const refused = deps({
      checkLogin: async () => ({ problem: { code: 'provider_login_missing', message: 'No.' } }),
    }).deps;
    expect(await executeOperation(check({ provider: 'codex', sealed }), refused)).toEqual({
      outcome: 'failed',
      error: { code: 'provider_login_missing', message: 'No.' },
    });
    // A controller with no check of its own, a missing login, or an unknown provider.
    expect(await executeOperation(check({ provider: 'codex', sealed }), deps().deps)).toMatchObject(
      {
        error: { code: 'operation_unsupported' },
      }
    );
    expect(await executeOperation(check({ provider: 'codex' }), withVerdict('ok'))).toMatchObject({
      error: { code: 'operation_unsupported' },
    });
    expect(
      await executeOperation(check({ provider: 'nope', sealed }), withVerdict('ok'))
    ).toMatchObject({ error: { code: 'validation_error' } });
  });

  it('signs Claude Code, Codex, Cursor, Antigravity, OpenCode, Kiro, Copilot, Pi and Cline in through a browser, and no other provider', async () => {
    const started: string[] = [];
    const { deps: d } = deps({
      signInWithBrowser: async (operationId, provider) => {
        started.push(`${operationId}:${provider}`);
        return { outcome: 'succeeded', output: { provider: claudeStatus } };
      },
    });
    const login = (provider: string) =>
      operation({
        kind: 'provider.login',
        agent_id: null,
        params: { provider, method: 'browser' },
      });
    expect(await executeOperation(login('claude'), d)).toEqual({
      outcome: 'succeeded',
      output: { provider: claudeStatus },
    });
    // Pi's and Cline's ChatGPT sign-in, which `signInWithBrowser` runs on a box alone.
    for (const provider of ['cursor', 'antigravity', 'opencode', 'kiro', 'copilot', 'pi', 'cline'])
      expect(await executeOperation(login(provider), d)).toMatchObject({ outcome: 'succeeded' });
    expect(await executeOperation(login('goose'), d)).toMatchObject({
      error: { code: 'operation_unsupported', message: expect.stringContaining('goose') },
    });
    expect(started).toEqual([
      'op-1:claude',
      'op-1:cursor',
      'op-1:antigravity',
      'op-1:opencode',
      'op-1:kiro',
      'op-1:copilot',
      'op-1:pi',
      'op-1:cline',
    ]);
  });

  it("signs Kiro in with the account the person chose, and refuses a choice it can't read", async () => {
    const chosen: unknown[] = [];
    const { deps: d } = deps({
      signInWithBrowser: async (_operationId, _provider, options) => {
        chosen.push(options);
        return { outcome: 'succeeded', output: { provider: claudeStatus } };
      },
    });
    const login = (provider: string, kiro: unknown) =>
      operation({
        kind: 'provider.login',
        agent_id: null,
        params: { provider, method: 'browser', ...(kiro === undefined ? {} : { kiro }) },
      });
    for (const via of ['builder-id', 'google', 'github'])
      expect(await executeOperation(login('kiro', { via }), d)).toMatchObject({
        outcome: 'succeeded',
      });
    await executeOperation(
      login('kiro', {
        via: 'identity-center',
        start_url: 'https://example-org.awsapps.com/start',
        region: 'eu-west-1',
      }),
      d
    );
    await executeOperation(login('kiro', undefined), d);
    // Another provider's sign-in takes no Kiro choice.
    await executeOperation(login('copilot', { via: 'google' }), d);
    expect(chosen).toEqual([
      { kiro: { via: 'builder-id' } },
      { kiro: { via: 'google' } },
      { kiro: { via: 'github' } },
      {
        kiro: {
          via: 'identity-center',
          startUrl: 'https://example-org.awsapps.com/start',
          region: 'eu-west-1',
        },
      },
      {},
      {},
    ]);
    for (const bad of [
      { via: 'facebook' },
      { via: 'identity-center', region: 'eu-west-1' },
      'google',
    ])
      expect(await executeOperation(login('kiro', bad), d)).toMatchObject({
        error: { code: 'validation_error' },
      });
    expect(chosen).toHaveLength(6);
  });

  it('answers any other kind with operation_unsupported', async () => {
    const { deps: d } = deps();
    for (const kind of ['agent.start', 'session.send', 'something.new'])
      expect(await executeOperation(operation({ kind }), d)).toMatchObject({
        outcome: 'failed',
        error: { code: 'operation_unsupported' },
      });
  });
});

describe('processPendingOperations', () => {
  it('runs a browser sign-in beside the operations after it, not before them', async () => {
    let finishSignIn: (result: OperationResult) => void = () => {};
    const browser = operation({
      id: 'op-browser',
      kind: 'provider.login',
      agent_id: null,
      params: { provider: 'codex', method: 'browser' },
    });
    const { deps: d, results } = deps({
      client: {
        pendingOperations: async () => [browser, operation({ id: 'op-2' })],
        claimOperation: async (id) => (id === 'op-browser' ? browser : operation({ id })),
        operationResult: async (id, result) => {
          results.set(id, result);
        },
      },
      signInWithBrowser: () =>
        new Promise((resolve) => {
          finishSignIn = resolve;
        }),
    });
    expect(await processPendingOperations(d)).toBe(2);
    expect([...results.keys()]).toEqual(['op-2']);
    finishSignIn({ outcome: 'succeeded' });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(results.get('op-browser')).toEqual({ outcome: 'succeeded' });
  });

  it('claims, runs and reports each pending operation, skipping ones lost to others', async () => {
    const { deps: d, results } = deps({
      client: {
        pendingOperations: async () => [
          operation({ id: 'op-1' }),
          operation({ id: 'op-2' }),
          operation({ id: 'op-3', kind: 'machine.collect_diagnostics', agent_id: null }),
          operation({ id: 'op-4' }),
        ],
        claimOperation: async (id) => {
          if (id === 'op-2')
            throw new ControllerApiError(409, 'already_claimed', 'taken', false, null);
          if (id === 'op-4') throw new ControllerApiError(410, 'cancelled', 'gone', false, null);
          return id === 'op-3'
            ? operation({ id, kind: 'machine.collect_diagnostics', agent_id: null })
            : operation({ id });
        },
        operationResult: async (id, result) => {
          results.set(id, result);
        },
      },
    });
    expect(await processPendingOperations(d)).toBe(2);
    expect([...results.keys()]).toEqual(['op-1', 'op-3']);
    expect(results.get('op-1')).toEqual({ outcome: 'succeeded' });
    expect(results.get('op-3')).toMatchObject({ error: { code: 'operation_unsupported' } });
  });

  it('reports an operation that throws as failed, internal', async () => {
    const { deps: d, results } = deps({
      client: {
        pendingOperations: async () => [operation({})],
        claimOperation: async (id) => operation({ id }),
        operationResult: async (id, result) => {
          results.set(id, result);
        },
      },
      restartAgent: async () => {
        throw new Error('disk on fire');
      },
    });
    await processPendingOperations(d);
    expect(results.get('op-1')).toEqual({
      outcome: 'failed',
      error: { code: 'internal', message: 'disk on fire' },
    });
  });

  it('lets a claim refused for another reason propagate', async () => {
    const { deps: d } = deps({
      client: {
        pendingOperations: async () => [operation({})],
        claimOperation: async () => {
          throw new ControllerApiError(401, 'controller_revoked', 'revoked', false, null);
        },
        operationResult: async () => {},
      },
    });
    await expect(processPendingOperations(d)).rejects.toMatchObject({ code: 'controller_revoked' });
  });
});

describe('controller.restart', () => {
  it('succeeds when whatever runs the controller will start it again', async () => {
    let asked = 0;
    const { deps: value } = deps({
      restartController: () => {
        asked += 1;
        return null;
      },
    });
    const result = await executeOperation(
      operation({ kind: 'controller.restart', agent_id: null }),
      value
    );
    expect(result).toEqual({ outcome: 'succeeded' });
    expect(asked).toBe(1);
  });

  it('fails, saying why, when nothing would start it again', async () => {
    const { deps: value } = deps({
      restartController: () => ({ reason: 'not_supervised', detail: 'runs outside a service' }),
    });
    const result = await executeOperation(
      operation({ kind: 'controller.restart', agent_id: null }),
      value
    );
    expect(result).toEqual({
      outcome: 'failed',
      error: { code: 'not_supervised', message: 'runs outside a service' },
    });
  });
});

describe('operations naming a box model login', () => {
  function modelLogins() {
    const calls: string[] = [];
    return {
      calls,
      logins: {
        takeUp: async (id: string): Promise<OperationResult> => {
          calls.push(`takeUp ${id}`);
          return {
            outcome: 'succeeded',
            output: { model_login: { provider: id, used_by: ['goose'] } },
          };
        },
        recheck: async (id: string): Promise<OperationResult> => {
          calls.push(`recheck ${id}`);
          return { outcome: 'succeeded', output: { model_login: { provider: id, used_by: [] } } };
        },
        check: async (id: string) => {
          calls.push(`check ${id}`);
          return { verdict: 'rejected' as const };
        },
      },
    };
  }

  it('takes up a box model login given or replaced, never as a provider', async () => {
    const { calls, logins } = modelLogins();
    const { deps: value, rechecked } = deps({ modelLogins: logins });
    const result = await executeOperation(
      operation({
        kind: 'provider.login',
        params: { provider: 'model:groq', method: 'sealed', revision: 2 },
      }),
      value
    );
    expect(result).toEqual({
      outcome: 'succeeded',
      output: { model_login: { provider: 'model:groq', used_by: ['goose'] } },
    });
    expect(calls).toEqual(['takeUp model:groq']);
    expect(rechecked).toEqual([]);
  });

  it('moves providers off a removed one (the recheck Switch queues on removal)', async () => {
    const { calls, logins } = modelLogins();
    const { deps: value } = deps({ modelLogins: logins });
    expect(
      (
        await executeOperation(
          operation({ kind: 'provider.recheck', params: { provider: 'model:anthropic' } }),
          value
        )
      ).outcome
    ).toBe('succeeded');
    expect(calls).toEqual(['recheck model:anthropic']);
  });

  it('checks one sent only to be checked, saying a refusal in fixed words', async () => {
    const { logins } = modelLogins();
    const { deps: value } = deps({ modelLogins: logins });
    expect(
      await executeOperation(
        operation({ kind: 'provider.check_login', params: { provider: 'model:xai', sealed: {} } }),
        value
      )
    ).toEqual({
      outcome: 'failed',
      error: {
        code: 'login_rejected',
        message: "The model provider didn't accept this model:xai login.",
      },
    });
  });

  it('refuses a browser sign-in for one, and every one on a controller that takes none', async () => {
    const { logins } = modelLogins();
    expect(
      (
        await executeOperation(
          operation({
            kind: 'provider.login',
            params: { provider: 'model:groq', method: 'browser' },
          }),
          deps({ modelLogins: logins }).deps
        )
      ).outcome
    ).toBe('failed');
    expect(
      await executeOperation(
        operation({ kind: 'provider.login', params: { provider: 'model:groq', method: 'sealed' } }),
        deps().deps
      )
    ).toMatchObject({ outcome: 'failed', error: { code: 'operation_unsupported' } });
  });
});
