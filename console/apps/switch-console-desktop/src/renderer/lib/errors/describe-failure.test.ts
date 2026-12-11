import { describe, expect, it } from 'vitest';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { describeFailure, failureText } from './describe-failure';

function rpcError(code: string, message: string, data?: Record<string, unknown>): RpcError {
  return new RpcError({
    __switchConsoleRpcError: true,
    code,
    message,
    data,
  } as unknown as ConstructorParameters<typeof RpcError>[0]);
}

describe('describeFailure', () => {
  it('leads with the caller sentence and demotes the raw error to detail', () => {
    const result = describeFailure(
      new Error('EACCES: permission denied, open ...'),
      'Could not save the agent’s settings.'
    );
    expect(result.headline).toBe('Could not save the agent’s settings.');
    expect(result.detail).toBe('EACCES: permission denied, open ...');
  });

  it('never drops the detail — it moves it', () => {
    const result = describeFailure(new Error('socket hang up'), 'Could not reset the agent.');
    expect(result.detail).toContain('socket hang up');
  });

  it('says nothing more than the fallback when there is nothing more to say', () => {
    expect(describeFailure(new Error('   '), 'Could not do the thing.')).toEqual({
      headline: 'Could not do the thing.',
      detail: null,
    });
  });

  it('recognises an expired session and gives the action, not the status', () => {
    const result = describeFailure(
      rpcError('GatewayError', 'GET /rooms failed: 401', { kind: 'unauthorized', status: 401 }),
      'Could not load the rooms.'
    );
    expect(result.headline).toBe(
      'Your session for this server expired. Sign in again, then retry.'
    );
    expect(result.detail).toBeNull();
  });

  it('turns an unreachable gateway into something a user can check', () => {
    const result = describeFailure(
      rpcError('GatewayError', 'fetch failed', { kind: 'network' }),
      'Could not load the rooms.'
    );
    expect(result.headline).toMatch(/Could not reach the server/);
    expect(result.detail).toBe('fetch failed');
  });

  it('leads with the reason an unreachable gateway gave, when it names one', () => {
    const message = "Can't reach switch.example.test: the address doesn't resolve (ENOTFOUND).";
    const result = describeFailure(
      rpcError('GatewayError', message, { kind: 'network' }),
      'Could not load the rooms.'
    );
    expect(result).toEqual({ headline: message, detail: null });
  });

  it("prefers the gateway's own explanation when it reads as a sentence", () => {
    const result = describeFailure(
      rpcError('GatewayError', 'POST /rooms failed: 409', {
        kind: 'http',
        status: 409,
        detail: 'A room with that name already exists on this server.',
      }),
      'Could not create the room.'
    );
    expect(result.headline).toBe('A room with that name already exists on this server.');
    expect(result.detail).toBe('HTTP 409');
  });

  it('does not promote a raw exception fragment into the headline', () => {
    const result = describeFailure(
      rpcError('GatewayError', 'boom', {
        kind: 'http',
        status: 500,
        detail: 'TypeError: x is not a function',
      }),
      'Could not create the room.'
    );
    expect(result.headline).toBe('Could not create the room.');
    expect(result.detail).toContain('TypeError: x is not a function');
  });

  it('tells the user an auth-suspended host will not recover on its own', () => {
    const result = describeFailure(
      rpcError('HostUnreachableError', 'SSH authentication to box failed', {
        reachability: {
          sshHost: 'box',
          status: 'suspended',
          lastError: 'All configured authentication methods failed',
        },
      }),
      'Could not reach the host.'
    );
    expect(result.headline).toMatch(/will not keep retrying on its own/);
    expect(result.headline).toContain('box');
    expect(result.detail).toBe('All configured authentication methods failed');
  });

  it('tells the user an unreachable host is still being probed', () => {
    const result = describeFailure(
      rpcError('HostUnreachableError', 'Host box is unreachable', {
        reachability: { sshHost: 'box', status: 'unreachable', lastError: 'ETIMEDOUT' },
      }),
      'Could not reach the host.'
    );
    expect(result.headline).toMatch(/clears on its own/);
    expect(result.headline).not.toMatch(/will not keep retrying/);
  });

  it('passes a modeled sentence straight through', () => {
    const message =
      "prod's Switch stack is not running. Start it from the server's page, then retry.";
    expect(describeFailure(rpcError('ManagedServerStoppedError', message), 'fallback')).toEqual({
      headline: message,
      detail: null,
    });
  });

  it('passes a refusal naming who is changing a shared server straight through', () => {
    const message =
      'bob@desk (as bob) is starting the server on vm-1 right now, so nothing was changed. Try ' +
      'again once they are done.';
    expect(describeFailure(rpcError('ServerBusyError', message), 'Could not stop.')).toEqual({
      headline: message,
      detail: null,
    });
  });

  it.each([
    'NotTheServerAddressError',
    'DuplicateServerUrlError',
    'NoDashboardError',
    'NoManagementApiError',
    'RedirectedAddressError',
  ])('passes a refusal about a server’s address straight through (%s)', (code) => {
    const message = 'https://switch.example.com answered with a web page, not the Switch server.';
    expect(describeFailure(rpcError(code, message), 'Could not add the server.')).toEqual({
      headline: message,
      detail: null,
    });
  });

  it('says a password changed whose new session could not be kept, not that it failed', () => {
    const message =
      'Your password was changed, but Console couldn’t save its new session. Sign in again with your new password.';
    expect(
      describeFailure(
        rpcError('PasswordChangedSessionNotSavedError', message),
        'Could not change your password.'
      )
    ).toEqual({ headline: message, detail: null });
  });

  it('passes SkillPickerError messages through without wrapping them in a fallback', () => {
    const message = "There's no SKILL.md in that folder.";
    const err = rpcError('SkillPickerError', message);
    expect(describeFailure(err, 'Could not read that folder.')).toEqual({
      headline: message,
      detail: null,
    });
    expect(failureText(err, 'Could not read that folder.')).toBe(message);
  });

  it('leads with the server’s word that signing in again comes first', () => {
    const message = 'Sign in again to set up your organization. Nothing was changed.';
    expect(
      describeFailure(
        rpcError('DirectorySignInRequiredError', message, {
          status: 403,
          code: 'directory_sign_in_required',
          organizationId: null,
        }),
        'Could not create the organization.'
      )
    ).toEqual({ headline: message, detail: null });
  });

  it("leads with a /chats refusal's own message, which says what to change", () => {
    const message =
      "Discord would not create channel #switch-buddy-ada (403, code 50013: Missing Permissions). The Switch bot's role on this Discord server is missing the Manage Channels permission. In Discord, open Server Settings, then Roles, select the bot's role and turn on Manage Channels, or re-invite the bot with the permissions in the Connect Discord docs.";
    expect(
      describeFailure(
        rpcError('ChatApiError', message, { apiCode: 'CHAT_NOT_CREATED' }),
        'Switch did not answer.'
      )
    ).toEqual({ headline: message, detail: null });
  });

  it('passes a refusal to remove a machine running moved agents straight through', () => {
    const message =
      'build-box runs builder as managed agents for this Console, so it cannot be removed yet. Delete those agents first.';
    expect(describeFailure(rpcError('MovedAgentsHereError', message), 'Could not remove.')).toEqual(
      { headline: message, detail: null }
    );
  });
});

describe('failureText', () => {
  it('parenthesises the detail for surfaces with one slot', () => {
    expect(failureText(new Error('ECONNREFUSED'), 'Could not add the server.')).toBe(
      'Could not add the server. (ECONNREFUSED)'
    );
  });

  it('omits the parenthetical when there is no detail', () => {
    expect(failureText(new Error(''), 'Could not add the server.')).toBe(
      'Could not add the server.'
    );
  });
});
