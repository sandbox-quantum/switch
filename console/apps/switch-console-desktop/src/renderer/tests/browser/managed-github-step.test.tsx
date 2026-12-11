/**
 * GitHub's own step, opened from the Connectors page: it offers to connect,
 * none of the setup wizard's ways onward, and a way back; and it says when an
 * organization's single sign-on hides the installation.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const switchServers = vi.hoisted(() => ({
  getGitHubConnection: vi.fn(),
  startGitHubConnection: vi.fn(),
  getGitHubFlow: vi.fn(),
  cancelGitHubConnection: vi.fn(),
  openGitHubInstallation: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { switchServers },
}));

vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useModalContext: () => ({ setCloseGuard: () => {} }),
}));

import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { GitHubTokenStep } from '@renderer/features/switch-servers/github-token-step';
import { ManagedGitHubStep } from '@renderer/features/switch-servers/managed-github-step';
import type { ServiceCalls } from '@renderer/features/switch-servers/service-calls';
import type {
  ConnectionCatalogEntry,
  ServicePasteMethod,
} from '@shared/core/switch-servers/connection-catalog';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  switchServers.getGitHubConnection.mockReset();
  switchServers.startGitHubConnection.mockReset();
  switchServers.getGitHubFlow.mockReset();
  switchServers.cancelGitHubConnection.mockReset();
  switchServers.openGitHubInstallation.mockReset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(
  onBack: () => void,
  onDone?: () => void,
  onUseToken?: () => void,
  appUnavailable: string | null = null
): Promise<void> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <Dialog open>
        <DialogContent>
          <ManagedGitHubStep
            serverId="server"
            onBack={onBack}
            onDone={onDone}
            onUseToken={onUseToken}
            appUnavailable={appUnavailable}
          />
        </DialogContent>
      </Dialog>
    )
  );
}

function button(name: RegExp, within: ParentNode = document): HTMLButtonElement | undefined {
  return [...within.querySelectorAll('button')].find((b) => name.test(b.textContent ?? ''));
}

function dialog(): HTMLElement {
  return document.querySelector<HTMLElement>('[data-slot="dialog-content"]')!;
}

it('offers to connect GitHub, and a way back', async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'not_connected',
    install_url: 'https://github.com/apps/example/installations/new',
  });
  const onBack = vi.fn();
  await render(onBack);

  await vi.waitFor(() => expect(button(/^connect github\s*$/i, dialog())).toBeDefined());
  expect(switchServers.getGitHubConnection).toHaveBeenCalledWith('server');
  expect(button(/set up later/i, dialog())).toBeUndefined();
  expect(button(/continue to agent/i, dialog())).toBeUndefined();

  await act(async () => button(/^back$/i, dialog())!.click());
  expect(onBack).toHaveBeenCalledOnce();
});

it("on a connector's page, a connected step offers Done and nothing else", async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'connected',
    login: 'example-user',
    install_url: 'https://github.com/apps/example/installations/new',
    installations: [{ id: 7, account: 'example-user', repositories: [{ id: 1, name: 'a/b' }] }],
  });
  const onDone = vi.fn();
  await render(() => {}, onDone);

  await vi.waitFor(() => expect(button(/^done$/i, dialog())).toBeDefined());
  const steps = dialog().querySelector('[aria-label="Set up GitHub"]')!;
  expect(steps.textContent).toContain('example-user');
  expect(steps.textContent).toContain('1 repository');
  expect(button(/change repositories/i, dialog())).toBeDefined();
  expect(steps.textContent).toContain('Click Done, then add agents.');
  expect(button(/^back$/i, dialog())).toBeUndefined();
  expect(button(/^disconnect$/i, dialog())).toBeUndefined();
  expect(dialog().textContent).not.toContain('Disconnecting removes credentials');

  await act(async () => button(/^done$/i, dialog())!.click());
  expect(onDone).toHaveBeenCalledOnce();
});

it("on a connector's page, Cancel stands in for Back before connecting", async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'not_connected',
    install_url: 'https://github.com/apps/example/installations/new',
  });
  const onBack = vi.fn();
  await render(onBack, () => {});

  await vi.waitFor(() => expect(button(/^connect github\s*$/i, dialog())).toBeDefined());
  expect(button(/^back$/i, dialog())).toBeUndefined();
  await act(async () => button(/^cancel$/i, dialog())!.click());
  expect(onBack).toHaveBeenCalledOnce();
});

it("says when an organization's single sign-on hides its installation", async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'connected',
    login: 'example-user',
    install_url: 'https://github.com/apps/example/installations/new',
    installations: [],
    sso_hidden_organizations: [21955855],
  });
  await render(() => {});

  await vi.waitFor(() =>
    expect(dialog().querySelector('[role="alert"]')?.textContent).toMatch(
      /single sign-on hides its installation/
    )
  );
});

it('signed in with nothing installed, asks for the install and waits for GitHub', async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'connected',
    login: 'example-user',
    install_url: 'https://github.com/apps/example/installations/new',
    installations: [],
    sso_hidden_organizations: [],
  });
  await render(() => {});

  await vi.waitFor(() => expect(button(/^install on github/i, dialog())).toBeDefined());
  const steps = dialog().querySelector('[aria-label="Set up GitHub"]')!;
  expect(steps.textContent).toContain('Available once repositories appear.');
  expect(steps.querySelector('[aria-current="step"]')?.textContent).toContain('Install on GitHub');

  await act(async () => button(/^install on github/i, dialog())!.click());
  expect(switchServers.openGitHubInstallation).toHaveBeenCalledWith('server');
  await vi.waitFor(() => expect(dialog().textContent).toContain('Waiting for GitHub'));
});

const HINT =
  'If GitHub showed an error, cancel, and ask the person who set up the GitHub App for Switch to check its Callback URL.';

/** Starts a GitHub sign-in whose flow then answers `status` on every poll. */
async function startSignIn(status: 'pending' | 'checking'): Promise<void> {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'not_connected',
    install_url: 'https://github.com/apps/example/installations/new',
  });
  switchServers.startGitHubConnection.mockResolvedValue('flow-1');
  switchServers.getGitHubFlow.mockResolvedValue({
    status,
    login: null,
    error: null,
    warning: null,
  });
  await render(() => {});
  await vi.waitFor(() => expect(button(/^connect github\s*$/i, dialog())).toBeDefined());
  await act(async () => button(/^connect github\s*$/i, dialog())!.click());
  await vi.waitFor(() => expect(dialog().textContent).toMatch(/Complete authorization/));
}

it('suggests what to check once the browser has been away a minute', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    await startSignIn('pending');
    await act(async () => vi.advanceTimersByTimeAsync(59_000));
    expect(dialog().textContent).not.toContain('showed an error');
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(dialog().textContent).toContain(HINT);
  } finally {
    vi.useRealTimers();
  }
});

it('suggests nothing for a sign-in that came back before the minute', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    await startSignIn('checking');
    await act(async () => vi.advanceTimersByTimeAsync(61_000));
    expect(dialog().textContent).toMatch(/Complete authorization/);
    expect(dialog().textContent).not.toContain('showed an error');
  } finally {
    vi.useRealTimers();
  }
});

it('keeps its minute when the page around it renders again', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    await startSignIn('pending');
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    // A parent that passes a new onConnected on each render.
    await act(async () =>
      root!.render(
        <Dialog open>
          <DialogContent>
            <ManagedGitHubStep
              serverId="server"
              onBack={() => {}}
              onConnected={() => {}}
              appUnavailable={null}
            />
          </DialogContent>
        </Dialog>
      )
    );
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(dialog().textContent).toContain(HINT);
  } finally {
    vi.useRealTimers();
  }
});

it('waits a new minute for a sign-in started again after Cancel', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    await startSignIn('pending');
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(dialog().textContent).toContain(HINT);

    switchServers.cancelGitHubConnection.mockResolvedValue(undefined);
    await act(async () => button(/^cancel$/i, dialog())!.click());
    await vi.waitFor(() => expect(button(/^connect github\s*$/i, dialog())).toBeDefined());
    switchServers.startGitHubConnection.mockResolvedValue('flow-2');
    await act(async () => button(/^connect github\s*$/i, dialog())!.click());
    await act(async () => vi.advanceTimersByTimeAsync(59_000));
    expect(dialog().textContent).toMatch(/Complete authorization/);
    expect(dialog().textContent).not.toContain('showed an error');
  } finally {
    vi.useRealTimers();
  }
});

function way(title: string): HTMLButtonElement | undefined {
  return [...dialog().querySelectorAll<HTMLButtonElement>('[role="radio"]')].find((row) =>
    row.textContent?.includes(title)
  );
}

it('where the server takes a token, sets the App and a token out as a choice, the App first', async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'not_connected',
    install_url: 'https://github.com/apps/example/installations/new',
  });
  const onUseToken = vi.fn();
  await render(
    () => {},
    () => {},
    onUseToken
  );

  await vi.waitFor(() => expect(way('Switch GitHub App')).toBeDefined());
  expect(way('Switch GitHub App')!.getAttribute('aria-checked')).toBe('true');
  expect(way('Switch GitHub App')!.textContent).toContain('Agents act as the Switch app');
  expect(way('Switch GitHub App')!.textContent).toContain('Recommended');
  expect(way('Personal access token')!.textContent).toContain('Only GitHub can revoke it');
  expect(way('Personal access token')!.textContent).not.toContain('Recommended');
  expect(button(/^connect github\s*$/i, dialog())).toBeDefined();

  await act(async () => way('Personal access token')!.click());
  expect(button(/^connect github\s*$/i, dialog())).toBeUndefined();
  await act(async () => button(/^continue$/i, dialog())!.click());
  expect(onUseToken).toHaveBeenCalledOnce();
  expect(switchServers.startGitHubConnection).not.toHaveBeenCalled();
});

it('with no App on the server, shows the App as not set up and starts on the token', async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'not_connected',
    install_url: null,
  });
  const onUseToken = vi.fn();
  const reason =
    "GitHub's connector app isn't set up on this server yet. Whoever runs Switch can set it up.";
  await render(
    () => {},
    () => {},
    onUseToken,
    reason
  );

  await vi.waitFor(() => expect(way('Switch GitHub App')).toBeDefined());
  const app = way('Switch GitHub App')!;
  expect(app.disabled).toBe(true);
  expect(app.getAttribute('aria-checked')).toBe('false');
  expect(app.textContent).toContain('Not set up here');
  expect(app.textContent).toContain(reason);
  expect(app.textContent).not.toContain('Recommended');
  expect(way('Personal access token')!.getAttribute('aria-checked')).toBe('true');
  expect(way('Personal access token')!.textContent).toContain('Nothing to install');
  expect(button(/^connect github\s*$/i, dialog())).toBeUndefined();
  await act(async () => button(/^continue$/i, dialog())!.click());
  expect(onUseToken).toHaveBeenCalledOnce();
});

it('in onboarding, continues to the agent once a token connects GitHub', async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'connected',
    method: 'token',
    login: 'example-user',
    install_url: null,
    installations: [],
  });
  const onContinue = vi.fn();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <Dialog open>
        <DialogContent>
          <ManagedGitHubStep
            serverId="server"
            onBack={() => {}}
            onSkip={() => {}}
            onContinue={onContinue}
            onUseToken={() => {}}
            appUnavailable={null}
          />
        </DialogContent>
      </Dialog>
    )
  );

  await vi.waitFor(() => expect(button(/continue to agent/i, dialog())).toBeDefined());
  // A token reaches what it does: there are no repositories to choose first.
  expect(button(/continue to agent/i, dialog())!.disabled).toBe(false);
  await act(async () => button(/continue to agent/i, dialog())!.click());
  expect(onContinue).toHaveBeenCalledOnce();
});

it('without a token in its place, offers the App alone', async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'not_connected',
    install_url: 'https://github.com/apps/example/installations/new',
  });
  await render(() => {});

  await vi.waitFor(() => expect(button(/^connect github\s*$/i, dialog())).toBeDefined());
  expect(way('Personal access token')).toBeUndefined();
});

it("the token step opens GitHub's form filled in for Switch, saying what it asks for", async () => {
  const method: ServicePasteMethod = {
    method: 'token',
    label: 'Personal access token',
    fields: [
      { name: 'pat', label: 'Personal access token', secret: true, help: null, choices: null },
    ],
    help_url: 'https://docs.github.example.test/tokens',
    create_url:
      'https://github.com/settings/personal-access-tokens/new?name=Switch%20agents&expires_in=30&contents=write&pull_requests=write',
    tip: 'Org repositories? Set Resource owner to the org.',
    expires: 'vendor',
    access_note: 'Reaches what your token allows.',
  };
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <Dialog open>
        <DialogContent>
          <GitHubTokenStep
            calls={{} as ServiceCalls}
            connection={
              { name: 'GitHub', connectable: true, token_lifetime: null } as ConnectionCatalogEntry
            }
            method={method}
            onBack={() => {}}
            onConnected={() => {}}
          />
        </DialogContent>
      </Dialog>
    )
  );

  await vi.waitFor(() => expect(button(/create a token in github/i, dialog())).toBeDefined());
  const asks = [...dialog().querySelectorAll('[aria-label="What the form asks for"] li')].map(
    (item) => item.textContent
  );
  expect(asks).toEqual([
    'Code: read and write',
    'Pull requests: read and write',
    'Expires in 30 days',
  ]);
  expect(button(/how tokens work/i, dialog())).toBeDefined();
  expect(dialog().textContent).toContain('2. Paste it here');
  expect(dialog().textContent).toContain('Org repositories? Set Resource owner to the org.');
  expect(dialog().textContent).not.toContain('How to make a token in GitHub');
});
