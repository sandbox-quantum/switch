import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChatHost } from '../host';
import type { ModelProvider } from '../model/model-key-login';
import { Dialog, DialogContent } from '../primitives/dialog';
import { withChatHost } from '../testing';
import {
  type NewAgentDevice,
  NewAgentDialog,
  type NewAgentHost,
  type NewAgentProvider,
} from './new-agent-dialog';

const OWNER_AND_AGENTS = {
  rules: [{ rooms: '*', room_groups: '*', users: [], agents: [], owner: true, owner_agents: true }],
} as const;

const cloud: NewAgentDevice = {
  id: 'box',
  name: 'Switch Cloud',
  cloud: true,
  online: true,
  rest: null,
  tag: 'cloud',
  icon: 'cloud',
  os: 'linux',
  workspacesDir: '/home/agents/workspaces',
  acceptsLogins: true,
  providers: [
    { provider: 'claude', ready: true, problem: null },
    { provider: 'codex', ready: false, problem: 'not signed in' },
  ],
  providersSettled: false,
};

const laptop: NewAgentDevice = { ...cloud, id: 'laptop', name: 'laptop', cloud: false };

const providers: NewAgentProvider[] = [
  { id: 'claude', name: 'Claude', fields: [] },
  { id: 'codex', name: 'Codex', fields: [] },
];

function hostWith(overrides: Partial<NewAgentHost>): NewAgentHost {
  return {
    serverId: 's1',
    cloudOnly: false,
    cloudNote: null,
    devices: [cloud],
    devicesError: null,
    providers,
    providersError: null,
    takenNames: new Set(['taken']),
    machineWord: 'device',
    takenWhere: 'here',
    reportedTo: 'Switch',
    formRules: { namePattern: /^[a-z0-9][a-z0-9._-]*$/, slugify: (value) => value.toLowerCase() },
    permissionsFor: () => ({
      autoApprove: false,
      autoMode: true,
      supportsAutoMode: true,
      unreviewedAutoMode: null,
    }),
    initialPolicy: () => OWNER_AND_AGENTS as never,
    thirdPartyAvatarsEnabled: true,
    iconPicker: () => null,
    addressing: () => null,
    providerIcon: () => null,
    loginOffered: (provider) => provider === 'codex',
    giveLogin: (device, provider) => (
      <p>
        Give {device.name} a {provider} login
      </p>
    ),
    createAgent: vi.fn(async () => ({ agentId: 'a1' })),
    finishSetup: vi.fn(async () => {}),
    openAgent: vi.fn(),
    startFromTemplate: () => {},
    addDevice: vi.fn(),
    setCloseGuard: vi.fn(),
    onClose: vi.fn(),
    ConfirmButton: (props) => <button {...props} />,
    ...overrides,
  };
}

/** The dialog as an app draws it: inside a dialog's content, under a chat host when given one. */
function show(host: NewAgentHost, chatHost: Partial<ChatHost> | null = null) {
  const dialog = (
    <Dialog open>
      <DialogContent>
        <NewAgentDialog host={host} />
      </DialogContent>
    </Dialog>
  );
  render(chatHost ? withChatHost(dialog, chatHost) : dialog);
}

function fill(name: string, description: string) {
  fireEvent.change(screen.getByPlaceholderText('Name this agent'), { target: { value: name } });
  fireEvent.change(screen.getByPlaceholderText('What is this agent for?'), {
    target: { value: description },
  });
}

describe('NewAgentDialog', () => {
  afterEach(cleanup);

  it('creates the agent on the device it picked, sets it up, and opens it', async () => {
    const host = hostWith({});
    show(host);

    // The only device is picked, and its only ready provider with it.
    expect(screen.getByText('Runs as a managed agent on Switch Cloud.')).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Claude/ }).getAttribute('aria-pressed')).toBe(
        'true'
      )
    );
    // Codex is installed but not signed in: its card carries a button to sign in on the device.
    expect(screen.queryByText('Give Switch Cloud a codex login')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Sign in with Codex on Switch Cloud' }));
    expect(screen.getByText('Give Switch Cloud a codex login')).toBeTruthy();
    expect(
      screen.queryByRole('button', { name: 'Sign in with Claude on Switch Cloud' })
    ).toBeNull();

    const add = screen.getByRole('button', { name: 'Add agent' }) as HTMLButtonElement;
    expect(add.disabled).toBe(true);
    fill('helper', 'Helps');
    expect(add.disabled).toBe(false);
    await act(async () => add.click());

    expect(host.createAgent).toHaveBeenCalledWith({
      name: 'helper',
      description: 'Helps',
      displayName: null,
      iconUrl: expect.stringContaining('dicebear'),
      deviceId: 'box',
      directory: '/home/agents/workspaces/helper',
      provider: 'claude',
      model: null,
      advancedConfig: {},
      instructions: '',
      autoMode: true,
      autoApprove: false,
      isolation: 'isolated',
    });
    expect(host.finishSetup).toHaveBeenCalledWith('a1', {
      addressingPolicy: OWNER_AND_AGENTS,
      canManageAgents: false,
    });
    expect(host.onClose).toHaveBeenCalled();
    expect(host.openAgent).toHaveBeenCalledWith('a1');
  });

  it('says in each card why a provider cannot be picked, with Sign in where a login helps', () => {
    show(
      hostWith({
        devices: [
          {
            ...cloud,
            providers: [
              ...cloud.providers,
              { provider: 'opencode', ready: false, problem: 'not installed' },
            ],
          },
        ],
        providers: [
          ...providers,
          { id: 'opencode', name: 'OpenCode', fields: [] },
          { id: 'antigravity', name: 'Antigravity', fields: [] },
        ],
        loginOffered: () => true,
      })
    );
    // Not on Switch Cloud yet, but on its way there.
    const opencode = screen.getByRole('button', { name: /^OpenCode/ });
    expect(opencode.textContent).toContain('Coming soon');
    expect(
      screen.queryByRole('button', { name: 'Sign in with OpenCode on Switch Cloud' })
    ).toBeNull();
    // Not reported yet: Switch Cloud's check is still to run, and may find it signed in.
    expect(screen.getByRole('button', { name: /^Antigravity/ }).textContent).toContain('Checking…');
    expect(
      screen.queryByRole('button', { name: 'Sign in with Antigravity on Switch Cloud' })
    ).toBeNull();
  });

  it('says Checking… on Switch Cloud cards before it reports, then shows what it found', () => {
    const unreported = { ...cloud, providers: [], providersSettled: false };
    const host = hostWith({ devices: [unreported], loginOffered: () => true });
    const { rerender } = render(
      <Dialog open>
        <DialogContent>
          <NewAgentDialog host={host} />
        </DialogContent>
      </Dialog>
    );
    for (const name of [/^Claude/, /^Codex/])
      expect(screen.getByRole('button', { name }).textContent).toContain('Checking…');
    expect(screen.queryByRole('button', { name: /^Sign in with/ })).toBeNull();

    rerender(
      <Dialog open>
        <DialogContent>
          <NewAgentDialog host={{ ...host, devices: [cloud] }} />
        </DialogContent>
      </Dialog>
    );
    expect(screen.getByRole('button', { name: /^Claude/ }).textContent).toContain('Ready');
    expect(screen.getByRole('button', { name: /^Codex/ }).textContent).toContain('Not signed in');
    expect(screen.getByRole('button', { name: 'Sign in with Codex on Switch Cloud' })).toBeTruthy();
  });

  it('offers Sign in on a person’s own machine for a provider it has not reported yet', () => {
    show(
      hostWith({
        devices: [laptop],
        providers: [...providers, { id: 'antigravity', name: 'Antigravity', fields: [] }],
        loginOffered: () => true,
      })
    );
    // Its report can take longer, and a login is how a headless machine gets one.
    expect(screen.getByRole('button', { name: /^Antigravity/ }).textContent).toContain(
      'Not checked yet'
    );
    fireEvent.click(screen.getByRole('button', { name: 'Sign in with Antigravity on laptop' }));
    expect(screen.getByText('Give laptop a antigravity login')).toBeTruthy();
  });

  it('says on Switch Cloud that a provider kept off it runs on your own computer, offering no login', () => {
    const offCloud = (id: string) => (id === 'kiro' ? 'Runs on your own computer' : null);
    show(
      hostWith({
        devices: [
          {
            ...cloud,
            providers: [
              ...cloud.providers,
              { provider: 'goose', ready: false, problem: 'not available' },
            ],
          },
        ],
        providers: [
          ...providers,
          { id: 'goose', name: 'Goose', fields: [] },
          { id: 'kiro', name: 'Kiro', fields: [] },
        ],
        loginOffered: () => true,
        offCloud,
      })
    );
    // Not reported yet, but no Switch Cloud device will ever run it.
    const kiro = screen.getByRole('button', { name: /^Kiro/ });
    expect(kiro.textContent).toContain('Runs on your own computer');
    expect(kiro.hasAttribute('disabled')).toBe(true);
    expect(screen.queryByRole('button', { name: 'Sign in with Kiro on Switch Cloud' })).toBeNull();
    // One still to come there keeps its own words.
    expect(screen.getByRole('button', { name: /^Goose/ }).textContent).toContain('Coming soon');
  });

  it('keeps a provider kept off Switch Cloud pickable on a person’s own computer', () => {
    show(
      hostWith({
        devices: [
          {
            ...laptop,
            providers: [{ provider: 'kiro', ready: false, problem: 'not installed' }],
          },
        ],
        providers: [{ id: 'kiro', name: 'Kiro', fields: [] }],
        offCloud: () => 'Runs on your own computer',
      })
    );
    const kiro = screen.getByRole('button', { name: /^Kiro/ });
    expect(kiro.textContent).toContain('Not installed on laptop');
    expect(kiro.textContent).not.toContain('Runs on your own computer');
  });

  it('says a provider left out of a settled report is not available, offering no login for it', () => {
    show(
      hostWith({
        devices: [{ ...laptop, providersSettled: true }],
        providers: [...providers, { id: 'opencode', name: 'OpenCode', fields: [] }],
        loginOffered: () => true,
      })
    );
    expect(screen.getByRole('button', { name: /^OpenCode/ }).textContent).toContain(
      'Not available on laptop'
    );
    expect(screen.queryByRole('button', { name: 'Sign in with OpenCode on laptop' })).toBeNull();
  });

  it('says a provider missing on a person’s own computer is not installed there', () => {
    show(
      hostWith({
        devices: [
          {
            ...laptop,
            providers: [
              ...laptop.providers,
              { provider: 'opencode', ready: false, problem: 'not installed' },
            ],
          },
        ],
        providers: [...providers, { id: 'opencode', name: 'OpenCode', fields: [] }],
      })
    );
    expect(screen.getByRole('button', { name: /^OpenCode/ }).textContent).toContain(
      'Not installed on laptop'
    );
  });

  it('offers to start from a template in the footer', () => {
    const startFromTemplate = vi.fn();
    show(hostWith({ startFromTemplate }));
    expect(screen.queryByRole('button', { name: 'Add an agent that runs elsewhere' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Start from a template' }));
    expect(startFromTemplate).toHaveBeenCalled();
  });

  it('asks no Run location where the agent always runs on Switch Cloud', async () => {
    const host = hostWith({ cloudOnly: true, cloudNote: <p>Run agents elsewhere</p> });
    show(host);
    expect(screen.queryByText('Run location')).toBeNull();
    expect(screen.getByText('Runs on your Switch Cloud device.')).toBeTruthy();
    expect(screen.getByText('Run agents elsewhere')).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Claude/ }).getAttribute('aria-pressed')).toBe(
        'true'
      )
    );
    fill('helper', 'Helps');
    await act(async () => screen.getByRole('button', { name: 'Add agent' }).click());
    expect(host.createAgent).toHaveBeenCalledWith(
      expect.objectContaining({ deviceId: 'box', isolation: 'isolated' })
    );
  });

  it('waits for the Switch Cloud device to start, offering no other device', () => {
    show(hostWith({ cloudOnly: true, devices: [] }));
    expect(screen.queryByText('Run location')).toBeNull();
    expect(screen.queryByRole('button', { name: /Add a device/ })).toBeNull();
    expect(
      screen.getByText('Your Switch Cloud device is starting. This can take a few minutes.')
    ).toBeTruthy();
    fill('helper', 'Helps');
    expect((screen.getByRole('button', { name: 'Add agent' }) as HTMLButtonElement).disabled).toBe(
      true
    );
  });

  it('refuses a name already taken here, and an offline device, saying why', () => {
    show(hostWith({ devices: [{ ...cloud, online: false }] }));
    fill('taken', 'Helps');
    expect(screen.getByText(/already exists/).textContent).toBe(
      'An agent called taken already exists here. Pick another name.'
    );
    fill('fresh', 'Helps');
    expect(
      screen.getAllByText(
        'Switch Cloud is offline. Start its controller, or choose another device.'
      ).length
    ).toBeGreaterThan(0);
    expect((screen.getByRole('button', { name: 'Add agent' }) as HTMLButtonElement).disabled).toBe(
      true
    );
  });

  it('says a sleeping Switch Cloud device is asleep rather than offline', () => {
    show(hostWith({ devices: [{ ...cloud, online: false, rest: 'asleep' }] }));
    fill('fresh', 'Helps');
    expect(screen.queryByText(/is offline/)).toBeNull();
    expect(
      screen.getAllByText('Switch Cloud is asleep. It wakes on the next message.').length
    ).toBeGreaterThan(0);
  });

  it('holds Add agent while an addressing rule can never match', async () => {
    show(
      hostWith({
        initialPolicy: () => ({
          rules: [{ rooms: '*', room_groups: '*', users: [], agents: [] }],
        }),
        addressing: (form) => (
          <button type="button" onClick={() => form.setAddressingPolicy(null)}>
            Let anyone in
          </button>
        ),
      })
    );
    fill('helper', 'Helps');
    const add = screen.getByRole('button', { name: 'Add agent' }) as HTMLButtonElement;
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Claude/ }).getAttribute('aria-pressed')).toBe(
        'true'
      )
    );
    expect(add.disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Settings/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Let anyone in' }));
    expect(add.disabled).toBe(false);
  });

  it('keeps the dialog open and says what Switch refused, creating nothing', async () => {
    const host = hostWith({
      createAgent: vi.fn(async () => {
        throw new Error('Claude is not signed in on Switch Cloud.');
      }),
    });
    show(host);
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Claude/ }).getAttribute('aria-pressed')).toBe(
        'true'
      )
    );
    fill('helper', 'Helps');
    await act(async () => screen.getByRole('button', { name: 'Add agent' }).click());

    expect(
      await screen.findByText(/Nothing was created.*Claude is not signed in on Switch Cloud\./)
    ).toBeTruthy();
    expect(host.finishSetup).not.toHaveBeenCalled();
    expect(host.onClose).not.toHaveBeenCalled();
    expect(host.setCloseGuard).toHaveBeenLastCalledWith(false);
  });

  it('says an agent was created when only its settings failed, and opens it from there', async () => {
    const host = hostWith({
      finishSetup: vi.fn(async () => {
        throw new Error('Forbidden.');
      }),
    });
    show(host);
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Claude/ }).getAttribute('aria-pressed')).toBe(
        'true'
      )
    );
    fill('helper', 'Helps');
    await act(async () => screen.getByRole('button', { name: 'Add agent' }).click());

    expect(
      await screen.findByText(/Agent created, but setup is incomplete: .*Forbidden\./)
    ).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Add agent' }) as HTMLButtonElement).disabled).toBe(
      true
    );
    fireEvent.click(screen.getByRole('button', { name: 'Open the agent' }));
    expect(host.openAgent).toHaveBeenCalledWith('a1');
  });

  it('hands what was typed to switch-buddy from beside the close button, closing first', () => {
    const order: string[] = [];
    const ask = vi.fn((text: string) => order.push(`ask: ${text}`));
    const askedOn = vi.fn();
    const host = hostWith({ onClose: vi.fn(() => order.push('close')) });
    show(host, {
      useAskBuddy: (serverId) => {
        askedOn(serverId);
        return ask;
      },
    });
    fill('helper', 'Answers questions about the docs');
    const askButton = screen.getByRole('button', { name: 'Ask switch-buddy' });
    expect(askButton.nextElementSibling?.getAttribute('data-slot')).toBe('dialog-close');
    fireEvent.click(askButton);

    expect(askedOn).toHaveBeenCalledWith('s1');
    expect(order).toEqual([
      'close',
      "ask: Help me create a new agent.\nName: helper\nWhat it's for: Answers questions about the docs",
    ]);
    expect(host.createAgent).not.toHaveBeenCalled();
  });

  it('offers switch-buddy only where the app has chats and the person has one', () => {
    show(hostWith({}));
    expect(screen.queryByRole('button', { name: 'Ask switch-buddy' })).toBeNull();
    cleanup();
    show(hostWith({}), { useAskBuddy: () => null });
    expect(screen.queryByRole('button', { name: 'Ask switch-buddy' })).toBeNull();
  });

  describe('box model logins', () => {
    // Signed in, as the box reported, with its Anthropic login.
    const goose = { provider: 'goose', ready: true, problem: null, boxModelLogin: 'anthropic' };
    const boxWith = (
      fits: Record<string, ModelProvider[]>,
      reported: NewAgentDevice['providers'][number] = goose
    ): NewAgentDevice => ({
      ...cloud,
      providers: [...cloud.providers, reported],
      modelLoginsFor: (provider) => fits[provider] ?? [],
    });
    const withGoose = [...providers, { id: 'goose', name: 'Goose', fields: [] }];

    it('says on a card which box login a provider uses, with no picker for one', async () => {
      const host = hostWith({
        devices: [boxWith({ goose: ['anthropic'] })],
        providers: withGoose,
      });
      show(host);
      const card = screen.getByRole('button', { name: /^Goose/ });
      expect(within(card).getByText("Uses the box's Anthropic login")).toBeTruthy();
      expect(
        within(screen.getByRole('button', { name: /^Claude/ })).queryByText(/Uses the box/)
      ).toBeNull();
      fireEvent.click(card);
      expect(screen.queryByRole('combobox', { name: 'Model login' })).toBeNull();
      fill('helper', 'Helps');
      await act(async () => screen.getByRole('button', { name: 'Add agent' }).click());
      expect(host.createAgent).toHaveBeenCalledWith(
        expect.objectContaining({ provider: 'goose', advancedConfig: {} })
      );
    });

    it('asks which login to use where several fit, and stores it as modelLogin', async () => {
      const host = hostWith({
        devices: [boxWith({ goose: ['anthropic', 'amazon-bedrock'] })],
        providers: withGoose,
      });
      show(host);
      fireEvent.click(screen.getByRole('button', { name: /^Goose/ }));
      const picker = screen.getByRole('combobox', { name: 'Model login' });
      expect(picker.textContent).toContain('Anthropic');
      expect(
        screen.getByText(
          'Goose can use both of Switch Cloud’s Anthropic and Amazon Bedrock logins. The agent uses the one you pick.'
        )
      ).toBeTruthy();
      await userEvent.click(picker);
      await userEvent.click(await screen.findByRole('option', { name: 'Amazon Bedrock' }));
      await waitFor(() =>
        expect(
          within(screen.getByRole('button', { name: /^Goose/ })).getByText(
            "Uses the box's Amazon Bedrock login"
          )
        ).toBeTruthy()
      );
      fill('helper', 'Helps');
      await act(async () => screen.getByRole('button', { name: 'Add agent' }).click());
      expect(host.createAgent).toHaveBeenCalledWith(
        expect.objectContaining({
          provider: 'goose',
          advancedConfig: { modelLogin: 'amazon-bedrock' },
        })
      );
    });

    it('forgets the login picked for one provider once another is chosen', async () => {
      const pi = { ...goose, provider: 'pi' };
      const host = hostWith({
        devices: [
          {
            ...boxWith({
              goose: ['anthropic', 'amazon-bedrock'],
              pi: ['anthropic', 'amazon-bedrock'],
            }),
            providers: [...cloud.providers, goose, pi],
          },
        ],
        providers: [...withGoose, { id: 'pi', name: 'Pi', fields: [] }],
      });
      show(host);
      fireEvent.click(screen.getByRole('button', { name: /^Goose/ }));
      await userEvent.click(screen.getByRole('combobox', { name: 'Model login' }));
      await userEvent.click(await screen.findByRole('option', { name: 'Amazon Bedrock' }));
      await waitFor(() =>
        expect(
          within(screen.getByRole('button', { name: /^Goose/ })).getByText(
            "Uses the box's Amazon Bedrock login"
          )
        ).toBeTruthy()
      );
      fireEvent.click(screen.getByRole('button', { name: /^Pi/ }));
      expect(
        within(screen.getByRole('button', { name: /^Pi/ })).getByText(
          "Uses the box's Anthropic login"
        )
      ).toBeTruthy();
      expect(screen.getByRole('combobox', { name: 'Model login' }).textContent).toContain(
        'Anthropic'
      );
      fill('helper', 'Helps');
      await act(async () => screen.getByRole('button', { name: 'Add agent' }).click());
      expect(host.createAgent).toHaveBeenCalledWith(
        expect.objectContaining({ provider: 'pi', advancedConfig: { modelLogin: 'anthropic' } })
      );
    });

    it('says the box login the box reported, past a refused first one, and starts the agent on it', async () => {
      const host = hostWith({
        devices: [
          boxWith(
            { goose: ['anthropic', 'amazon-bedrock'] },
            { ...goose, boxModelLogin: 'amazon-bedrock' }
          ),
        ],
        providers: withGoose,
      });
      show(host);
      const card = screen.getByRole('button', { name: /^Goose/ });
      expect(within(card).getByText("Uses the box's Amazon Bedrock login")).toBeTruthy();
      expect(within(card).queryByText(/Anthropic/)).toBeNull();
      fireEvent.click(card);
      expect(screen.getByRole('combobox', { name: 'Model login' }).textContent).toContain(
        'Amazon Bedrock'
      );
      fill('helper', 'Helps');
      await act(async () => screen.getByRole('button', { name: 'Add agent' }).click());
      expect(host.createAgent).toHaveBeenCalledWith(
        expect.objectContaining({
          provider: 'goose',
          advancedConfig: { modelLogin: 'amazon-bedrock' },
        })
      );
    });

    it('says under the model that the box lists no models for the box login a provider uses', async () => {
      const onBedrock = { ...goose, boxModelLogin: 'amazon-bedrock' };
      show(
        hostWith({
          devices: [boxWith({ goose: ['amazon-bedrock'] }, onBedrock)],
          providers: withGoose,
        })
      );
      fireEvent.click(screen.getByRole('button', { name: /^Goose/ }));
      await userEvent.click(screen.getByRole('button', { name: /Advanced configuration/ }));
      expect(
        screen.getByText(
          "Enter a model ID; Switch Cloud doesn't list models for the box's Amazon Bedrock login."
        )
      ).toBeTruthy();
      expect(screen.queryByText(/Couldn't read/)).toBeNull();
    });

    it('says nothing of the box login on the card of a provider not installed there', () => {
      show(
        hostWith({
          devices: [
            boxWith(
              { goose: ['anthropic'] },
              { provider: 'goose', ready: false, problem: 'not installed' }
            ),
          ],
          providers: withGoose,
        })
      );
      const card = screen.getByRole('button', { name: /^Goose/ });
      expect(within(card).queryByText(/box's/)).toBeNull();
    });

    it('says a box login the box reported failing didn’t work', () => {
      show(
        hostWith({
          devices: [
            boxWith(
              { goose: ['anthropic'] },
              {
                provider: 'goose',
                ready: false,
                problem: 'login expired',
                boxModelLogin: 'anthropic',
              }
            ),
          ],
          providers: withGoose,
        })
      );
      const card = screen.getByRole('button', { name: /^Goose/ });
      expect(within(card).getByText("The box's Anthropic login didn't work")).toBeTruthy();
      expect(within(card).queryByText(/Uses the box/)).toBeNull();
    });
  });
});
