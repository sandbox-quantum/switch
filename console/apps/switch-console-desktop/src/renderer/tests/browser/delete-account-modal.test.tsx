/**
 * Deleting your account: nothing happens until the account's own email is
 * typed, a refusal is shown in the server's words, and once it is gone the
 * dialog offers to start over from the first-run pages.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const deleteAccount = vi.hoisted(() => vi.fn());
const resetTestAccount = vi.hoisted(() => vi.fn());
const abandonAccountEnding = vi.hoisted(() => vi.fn(async () => {}));
const forgetServer = vi.hoisted(() => vi.fn());
const rehearse = vi.hoisted(() => vi.fn());
const connected = vi.hoisted(() => vi.fn());
const toastSuccess = vi.hoisted(() => vi.fn());
const cloud = vi.hoisted(() => ({ is: false }));
const server = { id: 'srv-1', url: 'https://switch.example.test' };
const navigate = vi.hoisted(() => vi.fn());

vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    deleteAccount,
    resetTestAccount,
    abandonAccountEnding,
    serverById: (id: string) => (id === server.id ? server : null),
  },
}));
vi.mock('@renderer/features/switch-servers/switch-cloud-store', () => ({
  isSwitchCloudServer: () => cloud.is,
}));
vi.mock('@renderer/features/onboarding/onboarding-store', () => ({
  onboardingStore: { rehearse, connected, forgetServer },
}));
vi.mock('sonner', () => ({ toast: { success: toastSuccess } }));
vi.mock('@renderer/lib/stores/app-state', () => ({
  appState: { navigation: { navigate } },
}));

import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { DeleteAccountModal } from '@renderer/features/switch-servers/delete-account-modal';
import '@renderer/index.css';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
  cloud.is = false;
  vi.clearAllMocks();
});

async function render(mode: 'delete' | 'reset' = 'delete') {
  const onClose = vi.fn();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <Dialog open>
        <DialogContent>
          <DeleteAccountModal
            serverId="srv-1"
            serverName="Switch Cloud"
            email="ada@example.test"
            mode={mode}
            onSuccess={() => {}}
            onClose={onClose}
          />
        </DialogContent>
      </Dialog>
    )
  );
  return onClose;
}

function button(name: string): HTMLButtonElement {
  const found = [...document.querySelectorAll('button')].find(
    (each) => each.textContent?.trim() === name
  );
  if (!found) throw new Error(`no button ${name}`);
  return found;
}

async function type(value: string) {
  const input = document.getElementById('delete-account-email') as HTMLInputElement;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

describe('DeleteAccountModal', () => {
  it('stays shut until the account email is typed', async () => {
    await render();
    expect(button('Delete my account').disabled).toBe(true);
    await type('someone@example.test');
    expect(button('Delete my account').disabled).toBe(true);
    await type(' Ada@Example.test ');
    expect(button('Delete my account').disabled).toBe(false);
  });

  it("shows the server's reason when it refuses", async () => {
    deleteAccount.mockRejectedValueOnce(
      new Error("You're the only admin of Acme, which has other members.")
    );
    await render();
    await type('ada@example.test');
    await act(async () => button('Delete my account').click());
    expect(document.querySelector('[role="alert"]')?.textContent).toBe(
      "You're the only admin of Acme, which has other members."
    );
  });

  it('offers to start over once the account is gone', async () => {
    deleteAccount.mockResolvedValueOnce({
      stopped: [],
      failed: [],
      unconfirmed: [],
      machine: false,
      machineLeftRunning: null,
    });
    const onClose = await render();
    await type('ada@example.test');
    await act(async () => button('Delete my account').click());
    expect(deleteAccount).toHaveBeenCalledWith('srv-1', 'ada@example.test');
    expect(document.body.textContent).toContain('Your account is deleted');
    await act(async () => button('Start over').click());
    expect(onClose).toHaveBeenCalled();
    expect(rehearse).toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith('noServer');
  });
});

describe('what deleting the account stopped on this computer', () => {
  it('names the agents stopped and the ones that could not be, and says they are kept', async () => {
    deleteAccount.mockResolvedValueOnce({
      stopped: ['scout', 'reviewer'],
      failed: [{ name: 'builder', error: 'The host build-box is unreachable.' }],
      unconfirmed: [],
      machine: true,
      machineLeftRunning: null,
    });
    await render();
    await type('ada@example.test');
    await act(async () => button('Delete my account').click());

    const text = document.body.textContent ?? '';
    expect(text).toContain('scout, reviewer');
    expect(text).toContain('until you remove them');
    expect(text).toContain('no longer runs managed agents for Switch Cloud');
    expect(document.querySelector('[role="alert"]')?.textContent).toContain(
      'builder: The host build-box is unreachable.'
    );
  });

  it('names the agents and machine left running because Switch could not be asked', async () => {
    deleteAccount.mockResolvedValueOnce({
      stopped: [],
      failed: [],
      unconfirmed: ['scout', 'reviewer'],
      machine: false,
      machineLeftRunning: 'unconfirmed',
    });
    await render();
    await type('ada@example.test');
    await act(async () => button('Delete my account').click());

    const status = document.querySelector('[role="status"]')?.textContent ?? '';
    expect(status).toContain('could not be asked whether they were yours');
    expect(status).toContain('scout, reviewer');
    expect(status).toContain('turn it off in Settings → Devices');
  });

  it('says this computer still runs managed agents another account added it for', async () => {
    deleteAccount.mockResolvedValueOnce({
      stopped: [],
      failed: [],
      unconfirmed: [],
      machine: false,
      machineLeftRunning: 'another_account',
    });
    await render();
    await type('ada@example.test');
    await act(async () => button('Delete my account').click());

    expect(document.body.textContent).toContain('another account added it as a device');
  });

  it('says nothing more when nothing here ran for the account', async () => {
    deleteAccount.mockResolvedValueOnce({
      stopped: [],
      failed: [],
      unconfirmed: [],
      machine: false,
      machineLeftRunning: null,
    });
    await render();
    await type('ada@example.test');
    await act(async () => button('Delete my account').click());

    expect(document.body.textContent).not.toContain('Stopped on this computer');
  });
});

describe('DeleteAccountModal in reset mode', () => {
  it("shows the server's reason verbatim when it refuses", async () => {
    resetTestAccount.mockRejectedValueOnce(
      new Error('Test-account reset is not enabled on this server.')
    );
    await render('reset');
    await type('ada@example.test');
    await act(async () => button('Reset test account').click());
    expect(deleteAccount).not.toHaveBeenCalled();
    expect(document.querySelector('[role="alert"]')?.textContent).toBe(
      'Test-account reset is not enabled on this server.'
    );
  });

  it.each([
    [false, 'external'],
    [true, 'cloud'],
  ])(
    'resets, closes, and opens the sign-in page of the first-run flow (cloud: %s)',
    async (isCloud, via) => {
      cloud.is = isCloud;
      resetTestAccount.mockResolvedValueOnce({ finished: true, waiting: null });
      const onClose = await render('reset');
      await type('ada@example.test');
      await act(async () => button('Reset test account').click());
      expect(resetTestAccount).toHaveBeenCalledWith('srv-1', 'ada@example.test');
      expect(connected).toHaveBeenCalledWith(server, via, false);
      expect(navigate).toHaveBeenCalledWith('noServer');
      expect(onClose).toHaveBeenCalled();
      expect(toastSuccess).toHaveBeenCalledWith('Test account reset');
      expect(rehearse).not.toHaveBeenCalled();
    }
  );

  it('says what the reset waits on and stays open, signing nothing out', async () => {
    resetTestAccount.mockResolvedValueOnce({
      finished: false,
      waiting: 'Your cloud machine is being torn down.',
    });
    const onClose = await render('reset');
    await type('ada@example.test');
    await act(async () => button('Reset test account').click());
    expect(document.querySelector('[role="status"]')?.textContent).toBe(
      'Your cloud machine is being torn down. Ask again in a minute to finish it.'
    );
    expect(document.querySelector('[role="alert"]')).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(toastSuccess).not.toHaveBeenCalled();
  });
});

describe('closing DeleteAccountModal', () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((res) => {
      resolve = res;
    });
    return { promise, resolve };
  }

  async function close() {
    await act(async () => root?.unmount());
    root = null;
  }

  it('gives up a reset left waiting', async () => {
    resetTestAccount.mockResolvedValueOnce({ finished: false, waiting: 'Tearing down.' });
    await render('reset');
    await type('ada@example.test');
    await act(async () => button('Reset test account').click());
    expect(abandonAccountEnding).not.toHaveBeenCalled();

    await close();
    expect(abandonAccountEnding).toHaveBeenCalledWith('srv-1');
  });

  it('keeps the account reading as ending while the deletion is still under way', async () => {
    const request = deferred<unknown>();
    deleteAccount.mockReturnValueOnce(request.promise);
    await render();
    await type('ada@example.test');
    await act(async () => button('Delete my account').click());

    await close();
    expect(abandonAccountEnding).not.toHaveBeenCalled();

    await act(async () =>
      request.resolve({
        stopped: [],
        failed: [],
        unconfirmed: [],
        machine: false,
        machineLeftRunning: null,
      })
    );
    // Settled: what is left to give up (nothing, once it finished) is given up then.
    expect(abandonAccountEnding).toHaveBeenCalledTimes(1);
  });

  it('gives up a reset that comes back waiting after the dialog closed', async () => {
    const request = deferred<unknown>();
    resetTestAccount.mockReturnValueOnce(request.promise);
    await render('reset');
    await type('ada@example.test');
    await act(async () => button('Reset test account').click());

    await close();
    expect(abandonAccountEnding).not.toHaveBeenCalled();

    await act(async () => request.resolve({ finished: false, waiting: 'Tearing down.' }));
    expect(abandonAccountEnding).toHaveBeenCalledWith('srv-1');
  });
});
