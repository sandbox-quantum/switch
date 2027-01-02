import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useCallback, useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  BridgeConfigField,
  ZulipAccountChecked,
  ZulipBot,
  ZulipBotChecked,
  ZulipServerInfo,
} from '../contracts/switch-servers';
import { type ZulipGuideHost, ZulipOwnAppGuide } from './zulip-own-app-guide';

/** Not a real key. */
const KEY = 'NotARealKey0123456789abcdefABCDE';

const ZULIPRC = `[api]
email=switch-bot@zulip.example.com
key=${KEY}
site=https://zulip.example.com
`;

/** Not a real key either. */
const OWNER_KEY = 'NotARealOwnerKey0123456789abcdef';

/** What a person downloads under Account & privacy. */
const OWNER_ZULIPRC = `[api]
email=grace@zulip.example.com
key=${OWNER_KEY}
site=https://zulip.example.com
`;

const SERVER: ZulipServerInfo = {
  realmUrl: 'https://zulip.example.com',
  realmName: 'Example',
  zulipVersion: '11.2',
  featureLevel: 400,
  supported: true,
};

const CHECKED: ZulipBotChecked = {
  ...SERVER,
  botFullName: 'Switch',
  botEmail: 'switch-bot@zulip.example.com',
  ownerName: 'Ada Lovelace',
  agentBotsOwnerName: null,
  turnMode: 'live',
};

const ACCOUNT_CHECKED: ZulipAccountChecked = {
  ...SERVER,
  fullName: 'Grace Hopper',
  turnMode: 'live',
};

function field(key: string, label: string, secret: boolean): BridgeConfigField {
  return { key, label, description: null, required: true, secret, kind: 'string', default: null };
}

const FIELDS = [
  field('server_url', 'Server URL', false),
  field('bot_email', 'Bot email', false),
  field('api_key', 'Bot API key', true),
];

/** Longer than the guide waits for typing to settle. */
const SETTLED = { timeout: 3000 };

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function hostWith(overrides: Partial<ZulipGuideHost> = {}): ZulipGuideHost {
  return {
    scope: 'ws-1',
    checkServer: vi.fn().mockResolvedValue(SERVER),
    checkAccount: vi.fn().mockResolvedValue(ACCOUNT_CHECKED),
    checkBot: vi.fn().mockResolvedValue(CHECKED),
    docsUrl: 'https://docs.example.com/zulip',
    openExternal: vi.fn().mockResolvedValue(true),
    describeError: (error, fallback) => (error instanceof Error ? error.message : fallback),
    ...overrides,
  };
}

/** What a server that can make the bot asks for: the bot's email and key no longer required,
 * and a name for the bot Switch makes. */
const MAKING_FIELDS = [
  field('server_url', 'Server URL', false),
  { ...field('bot_email', 'Bot email', false), required: false },
  { ...field('api_key', 'Bot API key', true), required: false },
  { ...field('owner_email', 'Agent bots owner email', false), required: false },
  { ...field('owner_api_key', 'Agent bots owner API key', true), required: false },
  { ...field('new_bot_name', 'Bot name', false), required: false },
];

/** The connect form around the guide: it holds what the guide fills in and what is typed into it. */
function renderGuide(host: ZulipGuideHost, fields: readonly BridgeConfigField[] = FIELDS) {
  const client = new QueryClient();
  const config: { current: Record<string, string | boolean>; client: QueryClient } = {
    current: {},
    client,
  };
  function Form() {
    const [values, setValues] = useState<Record<string, string | boolean>>({});
    config.current = values;
    const set = useCallback((key: string, value: string | null) => {
      setValues((prev) => {
        const next = { ...prev };
        if (value === null) delete next[key];
        else next[key] = value;
        return next;
      });
    }, []);
    return (
      <ZulipOwnAppGuide host={host} config={values} fields={fields} setField={set} setInput={set} />
    );
  }
  render(
    <QueryClientProvider client={client}>
      <Form />
    </QueryClientProvider>
  );
  return config;
}

async function enterAddress(address: string) {
  fireEvent.change(screen.getByLabelText('Organization address'), { target: { value: address } });
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Continue' })));
}

function paste(text: string) {
  fireEvent.change(screen.getByLabelText("The bot's zuliprc"), { target: { value: text } });
}

function pasteOwner(text: string) {
  fireEvent.change(screen.getByLabelText("The account's zuliprc"), { target: { value: text } });
}

/** The guide with its bot checked, as step 5 offers itself. */
async function withBotChecked(host: ZulipGuideHost) {
  const config = renderGuide(host);
  await enterAddress('zulip.example.com');
  await screen.findByLabelText("The bot's zuliprc");
  paste(ZULIPRC);
  expect(await screen.findByText(/works, owned by/, {}, SETTLED)).toBeTruthy();
  return config;
}

/** Every query key the guide left in the cache, as one string. */
function cachedKeys(client: QueryClient): string {
  return JSON.stringify(
    client
      .getQueryCache()
      .getAll()
      .map((query) => query.queryKey)
  );
}

/** A check that answers for the agent bots owner as `owner` says, and for the bot alone as usual. */
function checkingOwner(owner: (bot: ZulipBot) => Promise<ZulipBotChecked>) {
  return vi.fn((bot: ZulipBot) => (bot.owner === null ? Promise.resolve(CHECKED) : owner(bot)));
}

describe('ZulipOwnAppGuide', () => {
  it('checks the address before anything else, and names the organization and its version', async () => {
    const host = hostWith();
    renderGuide(host);

    expect(screen.getAllByText("Enter your organization's address first.")).toHaveLength(3);
    await enterAddress('zulip.example.com/#narrow/channel/12-general');

    expect(host.checkServer).toHaveBeenCalledWith('https://zulip.example.com');
    expect(
      await screen.findByText(/at https:\/\/zulip\.example\.com, on Zulip 11\.2\./)
    ).toBeTruthy();
    expect(screen.getByText('Example')).toBeTruthy();
    expect(screen.getByRole('status').textContent).toMatch(/on Zulip 11\.2\./);
  });

  it('checks the address when the field is left, too', async () => {
    const host = hostWith();
    renderGuide(host);

    const address = screen.getByLabelText('Organization address');
    fireEvent.change(address, { target: { value: 'https://zulip.example.com' } });
    await act(async () => fireEvent.blur(address));

    expect(host.checkServer).toHaveBeenCalledWith('https://zulip.example.com');
  });

  it('does not ask again when the field is left as it was checked', async () => {
    const host = hostWith();
    renderGuide(host);

    await enterAddress('https://zulip.example.com');
    await screen.findByText(/on Zulip 11\.2\./);
    await act(async () => fireEvent.blur(screen.getByLabelText('Organization address')));

    expect(host.checkServer).toHaveBeenCalledTimes(1);
  });

  it('shows only the failure, and goes no further, when the address fails a check asked again', async () => {
    const host = hostWith({
      checkServer: vi
        .fn()
        .mockResolvedValueOnce(SERVER)
        .mockRejectedValueOnce(new Error('Could not reach Zulip at https://zulip.example.com.')),
    });
    renderGuide(host);

    await enterAddress('https://zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Continue' })));

    expect(
      await screen.findByText('Could not reach Zulip at https://zulip.example.com.')
    ).toBeTruthy();
    expect(screen.queryByText(/on Zulip 11\.2\./)).toBeNull();
    expect(screen.queryByLabelText("The bot's zuliprc")).toBeNull();
  });

  it('refuses an address with a path without asking the server', async () => {
    const host = hostWith();
    renderGuide(host);

    await enterAddress('https://zulip.example.com/login/');

    expect(screen.getByText(/must be the organization's address alone/)).toBeTruthy();
    expect(host.checkServer).not.toHaveBeenCalled();
  });

  it('stops at a Zulip older than 11.0', async () => {
    const host = hostWith({
      checkServer: vi.fn().mockResolvedValue({ ...SERVER, zulipVersion: '10.4', supported: false }),
    });
    renderGuide(host);

    await enterAddress('https://zulip.example.com');

    expect(
      await screen.findByText(/runs Zulip 10\.4\. Switch needs Zulip 11\.0 or later/)
    ).toBeTruthy();
    expect(screen.getAllByText('This needs an organization on Zulip 11.0 or later.')).toHaveLength(
      3
    );
    expect(screen.queryByLabelText("The bot's zuliprc")).toBeNull();
  });

  it('says why the server would not check the address', async () => {
    const host = hostWith({
      checkServer: vi
        .fn()
        .mockRejectedValue(new Error('Could not reach Zulip at https://zulip.example.com.')),
    });
    renderGuide(host);

    await enterAddress('https://zulip.example.com');

    expect(
      await screen.findByText('Could not reach Zulip at https://zulip.example.com.')
    ).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toBe(
      'Could not reach Zulip at https://zulip.example.com.'
    );
  });

  it("links to the organization's bots", async () => {
    const host = hostWith();
    renderGuide(host);
    await enterAddress('zulip.example.com');

    fireEvent.click(await screen.findByRole('button', { name: /Open your bots in Zulip/ }));

    expect(host.openExternal).toHaveBeenCalledWith(
      'https://zulip.example.com/#settings/your-bots',
      expect.any(String)
    );
    expect(screen.getByText('Generic bot')).toBeTruthy();
  });

  it('reads a pasted zuliprc into the form without keeping or showing it', async () => {
    const host = hostWith();
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");

    paste(ZULIPRC);

    expect(config.current).toMatchObject({
      bot_email: 'switch-bot@zulip.example.com',
      api_key: KEY,
    });
    expect(screen.getByLabelText("The bot's zuliprc")).toHaveProperty('value', '');
    expect(screen.getByLabelText('Bot API key')).toHaveProperty('type', 'password');
    expect(screen.getByText(/Read the email and key of/)).toBeTruthy();
    expect(document.body.textContent).not.toContain(KEY);
  });

  it('reads a dropped zuliprc file', async () => {
    const host = hostWith();
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    const box = await screen.findByLabelText("The bot's zuliprc");

    await act(async () => {
      fireEvent.drop(box, {
        dataTransfer: { files: [new File([ZULIPRC], 'zuliprc')], getData: () => '' },
      });
    });

    await waitFor(() => expect(config.current.api_key).toBe(KEY));
  });

  it('refuses a zuliprc for another organization', async () => {
    const host = hostWith();
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");

    paste(ZULIPRC.replace('site=https://zulip.example.com', 'site=https://other.example.com'));

    expect(
      screen.getByText(
        'This zuliprc is for https://other.example.com, not https://zulip.example.com from step 1. Use the zuliprc of a bot in Example, or change the address in step 1.'
      )
    ).toBeTruthy();
    expect(config.current.api_key).toBeUndefined();
  });

  it('refuses a zuliprc that would weaken the connection', async () => {
    const host = hostWith();
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");

    paste(`${ZULIPRC}insecure=true\n`);

    expect(
      screen.getByText(/This zuliprc sets insecure, which Switch does not support/)
    ).toBeTruthy();
    expect(config.current.api_key).toBeUndefined();
  });

  it('checks the bot against the organization’s own address, and fills that in only once it works', async () => {
    const host = hostWith({
      checkServer: vi.fn().mockResolvedValue({ ...SERVER, realmUrl: 'https://chat.example.com' }),
      checkBot: vi.fn().mockResolvedValue({ ...CHECKED, realmUrl: 'https://chat.example.com' }),
    });
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");

    fireEvent.change(screen.getByLabelText('Bot email'), {
      target: { value: 'switch-bot@chat.example.com' },
    });
    fireEvent.change(screen.getByLabelText('Bot API key'), { target: { value: KEY } });
    expect(config.current.server_url).toBeUndefined();

    expect(await screen.findByText(/works, owned by Ada Lovelace\./, {}, SETTLED)).toBeTruthy();
    expect(host.checkBot).toHaveBeenCalledWith({
      serverUrl: 'https://chat.example.com',
      botEmail: 'switch-bot@chat.example.com',
      apiKey: KEY,
      owner: null,
    });
    expect(config.current.server_url).toBe('https://chat.example.com');
    expect(screen.getByText('Switch shows live progress by editing its message.')).toBeTruthy();
  });

  it('says how progress shows where the organization limits editing', async () => {
    const host = hostWith({
      checkBot: vi.fn().mockResolvedValue({ ...CHECKED, ownerName: null, turnMode: 'reactions' }),
    });
    renderGuide(host);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");

    paste(ZULIPRC);

    expect(
      await screen.findByText(
        'Your organization limits message editing, so Switch shows progress with a 👀 reaction and posts the answer as a new message. An admin can allow editing at any time under Organization settings, and Switch switches over by itself.',
        {},
        SETTLED
      )
    ).toBeTruthy();
    expect(screen.queryByText(/works, owned by/)).toBeNull();
  });

  it("shows the server's sentence when it refuses the bot, and checks again on request", async () => {
    const refusal = 'That is a webhook bot. Make a Generic bot for Switch instead.';
    const host = hostWith({
      checkBot: vi.fn().mockRejectedValueOnce(new Error(refusal)).mockResolvedValue(CHECKED),
    });
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");

    paste(ZULIPRC);

    expect(await screen.findByText(refusal, {}, SETTLED)).toBeTruthy();
    expect(config.current.server_url).toBeUndefined();
    await act(async () =>
      fireEvent.click(screen.getByRole('button', { name: 'Check the bot again' }))
    );
    expect(await screen.findByText(/works, owned by/)).toBeTruthy();
    expect(config.current.server_url).toBe('https://zulip.example.com');
  });

  it('stops counting the bot as working when a check asked again fails', async () => {
    const refusal = 'The bot was deactivated.';
    const host = hostWith({
      checkBot: vi.fn().mockResolvedValueOnce(CHECKED).mockRejectedValue(new Error(refusal)),
    });
    const config = await withBotChecked(host);
    expect(config.current.server_url).toBe('https://zulip.example.com');

    await act(async () => {
      await config.client.refetchQueries();
    });

    expect(await screen.findByText(refusal)).toBeTruthy();
    expect(screen.queryByText(/works, owned by/)).toBeNull();
    expect(screen.queryByText('Give each agent its own bot (optional)')).toBeNull();
    expect(config.current.server_url).toBeUndefined();
  });

  it('keeps the keys out of the query cache, and checks again when a key changes', async () => {
    const host = hostWith({
      checkBot: checkingOwner(() =>
        Promise.resolve({ ...CHECKED, agentBotsOwnerName: 'Grace Hopper' })
      ),
    });
    const config = await withBotChecked(host);
    pasteOwner(OWNER_ZULIPRC);
    expect(await screen.findByText(/Agent bots will be made by/)).toBeTruthy();

    expect(cachedKeys(config.client)).not.toContain(KEY);
    expect(cachedKeys(config.client)).not.toContain(OWNER_KEY);

    const otherKey = 'NotARealKeyEither0123456789abcde';
    fireEvent.change(screen.getByLabelText('Bot API key'), { target: { value: otherKey } });
    await waitFor(
      () =>
        expect(host.checkBot).toHaveBeenCalledWith(
          expect.objectContaining({ apiKey: otherKey, owner: null })
        ),
      SETTLED
    );
    expect(cachedKeys(config.client)).not.toContain(otherKey);
  });

  it('drops the bot’s key when the address changes, so it never goes to another host', async () => {
    const host = hostWith({
      checkServer: vi.fn((serverUrl: string) =>
        Promise.resolve({ ...SERVER, realmUrl: serverUrl })
      ),
    });
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText("The bot's zuliprc");
    paste(ZULIPRC);
    expect(await screen.findByText(/works, owned by/, {}, SETTLED)).toBeTruthy();

    fireEvent.change(screen.getByLabelText('Organization address'), {
      target: { value: 'other.example.com' },
    });

    expect(config.current.api_key).toBeUndefined();
    expect(config.current.bot_email).toBeUndefined();
    expect(config.current.server_url).toBeUndefined();

    // The new address checks out before the old bot's email and key have
    // stopped settling, and neither goes to it in that moment or after.
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Continue' })));
    expect(await screen.findByText(/at https:\/\/other\.example\.com, on Zulip/)).toBeTruthy();
    await act(() => new Promise((resolve) => setTimeout(resolve, 1000)));
    expect(host.checkBot).toHaveBeenCalledTimes(1);
    expect(host.checkBot).not.toHaveBeenCalledWith(
      expect.objectContaining({ serverUrl: 'https://other.example.com' })
    );
  });

  it('drops a zuliprc file still being read when the address changes', async () => {
    const host = hostWith({
      checkServer: vi.fn((serverUrl: string) =>
        Promise.resolve({ ...SERVER, realmUrl: serverUrl })
      ),
    });
    const config = renderGuide(host);
    await enterAddress('zulip.example.com');
    const box = await screen.findByLabelText("The bot's zuliprc");
    let finishReading: (text: string) => void = () => {};
    const slowFile = new File([ZULIPRC], 'zuliprc');
    slowFile.text = () =>
      new Promise<string>((resolve) => {
        finishReading = resolve;
      });
    await act(async () => {
      fireEvent.drop(box, { dataTransfer: { files: [slowFile], getData: () => '' } });
    });

    fireEvent.change(screen.getByLabelText('Organization address'), {
      target: { value: 'other.example.com' },
    });
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Continue' })));
    expect(await screen.findByText(/at https:\/\/other\.example\.com, on Zulip/)).toBeTruthy();
    await act(async () => finishReading(ZULIPRC));
    await act(() => new Promise((resolve) => setTimeout(resolve, 1000)));

    expect(config.current.bot_email).toBeUndefined();
    expect(config.current.api_key).toBeUndefined();
    expect(screen.queryByText(/Read the email and key of/)).toBeNull();
    expect(host.checkBot).not.toHaveBeenCalled();
  });

  describe('one bot per agent', () => {
    it('is offered once the bot works, and skipping it leaves the form as it was', async () => {
      const host = hostWith();
      const config = renderGuide(host);
      await enterAddress('zulip.example.com');
      await screen.findByLabelText("The bot's zuliprc");
      expect(screen.queryByText('Give each agent its own bot (optional)')).toBeNull();

      paste(ZULIPRC);
      expect(await screen.findByText(/works, owned by/, {}, SETTLED)).toBeTruthy();

      expect(screen.getByText('Give each agent its own bot (optional)')).toBeTruthy();
      expect(screen.getByLabelText("The account's zuliprc")).toBeTruthy();
      expect(config.current).toEqual({
        server_url: 'https://zulip.example.com',
        bot_email: 'switch-bot@zulip.example.com',
        api_key: KEY,
      });
      expect(host.checkBot).toHaveBeenCalledTimes(1);
      expect(host.checkBot).toHaveBeenCalledWith(expect.objectContaining({ owner: null }));
    });

    it("links to the account's API key in Zulip", async () => {
      const host = hostWith();
      await withBotChecked(host);

      fireEvent.click(screen.getByRole('button', { name: /Open Account & privacy in Zulip/ }));

      expect(host.openExternal).toHaveBeenCalledWith(
        'https://zulip.example.com/#settings/account-and-privacy',
        expect.any(String)
      );
    });

    it('checks the account, and puts its email and key in the form only once Zulip accepts it', async () => {
      let accept: (checked: ZulipBotChecked) => void = () => {};
      const host = hostWith({
        checkBot: checkingOwner(
          () =>
            new Promise<ZulipBotChecked>((resolve) => {
              accept = resolve;
            })
        ),
      });
      const config = await withBotChecked(host);

      pasteOwner(OWNER_ZULIPRC);

      expect(await screen.findByText('Checking the account with Zulip…')).toBeTruthy();
      expect(host.checkBot).toHaveBeenLastCalledWith({
        serverUrl: 'https://zulip.example.com',
        botEmail: 'switch-bot@zulip.example.com',
        apiKey: KEY,
        owner: { email: 'grace@zulip.example.com', apiKey: OWNER_KEY },
      });
      // Connect waits for the account while it is checked.
      expect(config.current.server_url).toBeUndefined();
      expect(config.current.owner_email).toBeUndefined();
      expect(config.current.owner_api_key).toBeUndefined();

      await act(async () => accept({ ...CHECKED, agentBotsOwnerName: 'Grace Hopper' }));

      expect((await screen.findByText(/Agent bots will be made by/)).textContent).toBe(
        'Agent bots will be made by Grace Hopper.'
      );
      expect(config.current).toEqual({
        server_url: 'https://zulip.example.com',
        bot_email: 'switch-bot@zulip.example.com',
        api_key: KEY,
        owner_email: 'grace@zulip.example.com',
        owner_api_key: OWNER_KEY,
      });
      expect(document.body.textContent).not.toContain(OWNER_KEY);

      fireEvent.click(screen.getByRole('button', { name: 'Remove the account' }));

      expect(config.current).toEqual({
        server_url: 'https://zulip.example.com',
        bot_email: 'switch-bot@zulip.example.com',
        api_key: KEY,
      });
      expect(screen.getByLabelText("The account's zuliprc")).toBeTruthy();
    });

    it('takes the account out of the form when a check asked again fails', async () => {
      const refusal = 'That account was deactivated.';
      const owner = vi
        .fn()
        .mockResolvedValueOnce({ ...CHECKED, agentBotsOwnerName: 'Grace Hopper' })
        .mockRejectedValue(new Error(refusal));
      const config = await withBotChecked(hostWith({ checkBot: checkingOwner(owner) }));
      pasteOwner(OWNER_ZULIPRC);
      expect(await screen.findByText(/Agent bots will be made by/)).toBeTruthy();
      expect(config.current.owner_api_key).toBe(OWNER_KEY);

      await act(async () => {
        await config.client.refetchQueries({ queryKey: ['zulip-own-app-owner'] });
      });

      expect(await screen.findByText(refusal)).toBeTruthy();
      expect(screen.queryByText(/Agent bots will be made by/)).toBeNull();
      expect(config.current.owner_email).toBeUndefined();
      expect(config.current.owner_api_key).toBeUndefined();
      expect(config.current.server_url).toBeUndefined();
    });

    it("shows Zulip's refusal, keeps the account out of the form, and waits until it is removed", async () => {
      const refusal =
        'The agent bots owner is a guest in Zulip, and guests cannot create bots. Use the account of a member.';
      const host = hostWith({
        checkBot: checkingOwner(() => Promise.reject(new Error(refusal))),
      });
      const config = await withBotChecked(host);

      pasteOwner(OWNER_ZULIPRC);

      expect(await screen.findByText(refusal)).toBeTruthy();
      expect(screen.queryByText(/Agent bots will be made by/)).toBeNull();
      expect(config.current.owner_email).toBeUndefined();
      expect(config.current.owner_api_key).toBeUndefined();
      expect(config.current.server_url).toBeUndefined();
      expect(screen.getByText(/Connect waits until the account checks out/)).toBeTruthy();

      fireEvent.click(screen.getByRole('button', { name: 'Remove the account' }));

      expect(screen.queryByText(refusal)).toBeNull();
      expect(config.current).toEqual({
        server_url: 'https://zulip.example.com',
        bot_email: 'switch-bot@zulip.example.com',
        api_key: KEY,
      });
    });

    it('refuses the zuliprc of an account in another organization without asking Zulip', async () => {
      const host = hostWith();
      const config = await withBotChecked(host);

      pasteOwner(
        OWNER_ZULIPRC.replace('site=https://zulip.example.com', 'site=https://other.example.com')
      );

      expect(
        screen.getByText(
          'This zuliprc is for https://other.example.com, not https://zulip.example.com from step 1. Use the zuliprc of an account in Example, or change the address in step 1.'
        )
      ).toBeTruthy();
      expect(host.checkBot).toHaveBeenCalledTimes(1);
      expect(config.current.owner_email).toBeUndefined();
      expect(config.current.server_url).toBe('https://zulip.example.com');
    });

    it("says what is wrong with a person's zuliprc in a person's words", async () => {
      const host = hostWith();
      await withBotChecked(host);

      pasteOwner('[api]\nemail=grace@zulip.example.com\n');

      expect(screen.getByText('This zuliprc has no key for the account.')).toBeTruthy();
      expect(host.checkBot).toHaveBeenCalledTimes(1);
    });

    it('drops the account when the address changes, so its key never goes to another host', async () => {
      const host = hostWith({
        checkServer: vi.fn((serverUrl: string) =>
          Promise.resolve({ ...SERVER, realmUrl: serverUrl })
        ),
        checkBot: checkingOwner(() =>
          Promise.resolve({ ...CHECKED, agentBotsOwnerName: 'Grace Hopper' })
        ),
      });
      const config = await withBotChecked(host);
      pasteOwner(OWNER_ZULIPRC);
      expect(await screen.findByText(/Agent bots will be made by/)).toBeTruthy();

      fireEvent.change(screen.getByLabelText('Organization address'), {
        target: { value: 'other.example.com' },
      });

      expect(config.current.owner_email).toBeUndefined();
      expect(config.current.owner_api_key).toBeUndefined();
      expect(screen.queryByText('Give each agent its own bot (optional)')).toBeNull();
      await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Continue' })));
      expect(await screen.findByText(/at https:\/\/other\.example\.com, on Zulip/)).toBeTruthy();
      await act(() => new Promise((resolve) => setTimeout(resolve, 1000)));
      expect(host.checkBot).not.toHaveBeenCalledWith(
        expect.objectContaining({ serverUrl: 'https://other.example.com' })
      );
    });
  });
});

describe('ZulipOwnAppGuide, with Switch making the bot', () => {
  function pasteAccount(text: string) {
    fireEvent.change(screen.getByLabelText('Your zuliprc'), { target: { value: text } });
  }

  async function withAccountChecked(host: ZulipGuideHost) {
    const config = renderGuide(host, MAKING_FIELDS);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText('Your zuliprc');
    pasteAccount(OWNER_ZULIPRC);
    expect(await screen.findByText('Grace Hopper')).toBeTruthy();
    return config;
  }

  it('is the way offered first, and asks for the account and a name after the address', async () => {
    const host = hostWith();
    const config = renderGuide(host, MAKING_FIELDS);

    expect(screen.getByText('Give Switch your Zulip account')).toBeTruthy();
    expect(screen.getByText('Name the bot')).toBeTruthy();
    expect(screen.getAllByText("Enter your organization's address first.")).toHaveLength(2);
    await enterAddress('zulip.example.com');

    expect(await screen.findByLabelText('Your zuliprc')).toBeTruthy();
    expect((screen.getByLabelText('Bot name') as HTMLInputElement).value).toBe('Switch');
    expect(screen.queryByLabelText("The bot's zuliprc")).toBeNull();
    expect(config.current).toEqual({});
  });

  it('checks the account with Zulip, then fills in the account, the name and the address', async () => {
    const host = hostWith();
    const config = await withAccountChecked(host);

    expect(host.checkAccount).toHaveBeenCalledExactlyOnceWith({
      serverUrl: 'https://zulip.example.com',
      email: 'grace@zulip.example.com',
      apiKey: OWNER_KEY,
    });
    expect(screen.getByText(/Signed in as/)).toBeTruthy();
    expect(screen.getByText(/Connect makes/).textContent).toContain('Switch');
    expect(config.current).toEqual({
      server_url: 'https://zulip.example.com',
      owner_email: 'grace@zulip.example.com',
      owner_api_key: OWNER_KEY,
      new_bot_name: 'Switch',
    });
    // The pasted text is read, never kept on screen.
    expect(document.body.textContent).not.toContain(OWNER_KEY);
    expect(host.checkBot).not.toHaveBeenCalled();
  });

  it('holds Connect back while the name is one Zulip would refuse', async () => {
    const config = await withAccountChecked(hostWith());

    fireEvent.change(screen.getByLabelText('Bot name'), { target: { value: 'Switch @ work' } });
    expect(screen.getByText("Zulip doesn't allow @ in a name.")).toBeTruthy();
    expect(config.current.server_url).toBeUndefined();
    expect(config.current.new_bot_name).toBeUndefined();

    fireEvent.change(screen.getByLabelText('Bot name'), { target: { value: '  Helper  ' } });
    await waitFor(() => expect(config.current.server_url).toBe('https://zulip.example.com'));
    expect(config.current.new_bot_name).toBe('Helper');
  });

  it("shows the server's sentence when it refuses the account, and checks again on request", async () => {
    const checkAccount = vi
      .fn()
      .mockRejectedValueOnce(new Error("You're a guest in this Zulip organization."))
      .mockResolvedValue(ACCOUNT_CHECKED);
    const host = hostWith({ checkAccount });
    const config = renderGuide(host, MAKING_FIELDS);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText('Your zuliprc');
    pasteAccount(OWNER_ZULIPRC);

    expect(await screen.findByText("You're a guest in this Zulip organization.")).toBeTruthy();
    expect(config.current).toEqual({});
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Check again' })));

    expect(await screen.findByText('Grace Hopper')).toBeTruthy();
    expect(config.current.server_url).toBe('https://zulip.example.com');
  });

  it('keeps the account key out of the query cache, and checks again when the key changes', async () => {
    const host = hostWith();
    const config = await withAccountChecked(host);
    expect(cachedKeys(config.client)).not.toContain(OWNER_KEY);

    fireEvent.click(screen.getByRole('button', { name: 'Use another account' }));
    const otherKey = 'NotARealOwnerKeyEither0123456789';
    pasteAccount(OWNER_ZULIPRC.replace(OWNER_KEY, otherKey));

    await waitFor(() =>
      expect(host.checkAccount).toHaveBeenLastCalledWith({
        serverUrl: 'https://zulip.example.com',
        email: 'grace@zulip.example.com',
        apiKey: otherKey,
      })
    );
    expect(host.checkAccount).toHaveBeenCalledTimes(2);
    expect(cachedKeys(config.client)).not.toContain(otherKey);
  });

  it('refuses a zuliprc for another organization without asking the server', async () => {
    const host = hostWith();
    renderGuide(host, MAKING_FIELDS);
    await enterAddress('zulip.example.com');
    await screen.findByLabelText('Your zuliprc');

    pasteAccount(OWNER_ZULIPRC.replace('site=https://zulip', 'site=https://other'));

    expect(
      await screen.findByText(/This zuliprc is for https:\/\/other\.example\.com/)
    ).toBeTruthy();
    expect(host.checkAccount).not.toHaveBeenCalled();
  });

  it("forgets one way's keys when the other is chosen", async () => {
    const config = await withAccountChecked(hostWith());

    fireEvent.click(screen.getByRole('button', { name: 'Use your bot instead' }));
    expect(config.current).toEqual({});
    expect(await screen.findByLabelText("The bot's zuliprc")).toBeTruthy();
    paste(ZULIPRC);
    expect(await screen.findByText(/works, owned by/, {}, SETTLED)).toBeTruthy();
    expect(config.current.api_key).toBe(KEY);

    fireEvent.click(screen.getByRole('button', { name: 'Let Switch make the bot instead' }));
    expect(config.current).toEqual({});
    expect(await screen.findByLabelText('Your zuliprc')).toBeTruthy();
  });

  it("drops the account's key when the address changes, so it never goes to another host", async () => {
    const host = hostWith({
      checkServer: vi.fn((serverUrl: string) =>
        Promise.resolve({ ...SERVER, realmUrl: serverUrl })
      ),
    });
    const config = await withAccountChecked(host);

    fireEvent.change(screen.getByLabelText('Organization address'), {
      target: { value: 'other.example.com' },
    });
    expect(config.current).toEqual({});
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Continue' })));
    expect(await screen.findByText(/at https:\/\/other\.example\.com, on Zulip/)).toBeTruthy();
    await act(() => new Promise((resolve) => setTimeout(resolve, 1000)));

    expect(config.current).toEqual({});
    expect(host.checkAccount).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Grace Hopper')).toBeNull();
  });

  it('offers only a bot made in Zulip where the server cannot make one', async () => {
    renderGuide(hostWith(), FIELDS);
    await enterAddress('zulip.example.com');

    expect(await screen.findByLabelText("The bot's zuliprc")).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Use your bot instead' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Let Switch make the bot instead' })).toBeNull();
  });
});
