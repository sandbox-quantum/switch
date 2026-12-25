import { describe, expect, it } from 'vitest';
import { buildAgentProviderCatalogue } from './agent-provider-catalogue';

const plugin = (metadata: {
  id: string;
  cliLabel?: string;
  shortName?: string;
  knownAgentType?: string;
}) => ({
  metadata: {
    name: `${metadata.id} name`,
    description: `${metadata.id} description`,
    websiteUrl: `https://${metadata.id}.example.com`,
    ...metadata,
  },
});

const runtime = (
  id: string,
  autoMode = {
    supportsAutoMode: true,
    newAgentAutoMode: true,
    newAgentAutoApprove: false,
    newAgentAutoApproveOnCloud: false,
  }
) => ({
  id,
  loginCommand: `${id} login`,
  ...autoMode,
  terminalLogin: false,
  loginKinds: [],
  modelKey: null,
  localSignIn: false,
  browserSignIn: null,
  box: null,
});

describe('buildAgentProviderCatalogue', () => {
  it('makes one entry per plugin, in registration order, with its runtime login command', () => {
    const catalogue = buildAgentProviderCatalogue(
      [plugin({ id: 'beta' }), plugin({ id: 'alpha' })],
      [runtime('alpha'), runtime('beta')]
    );

    expect(catalogue).toEqual([
      {
        id: 'beta',
        name: 'beta name',
        description: 'beta description',
        docUrl: 'https://beta.example.com',
        cliLabel: 'beta name',
        shortName: 'beta name',
        loginCommand: 'beta login',
        consoleSignIn: true,
        knownAgentType: 'beta',
        supportsAutoMode: true,
        newAgentAutoMode: true,
        newAgentAutoApprove: false,
        newAgentAutoApproveOnCloud: false,
        support: {
          id: 'beta',
          loginKinds: [],
          localSignIn: false,
          modelKey: null,
          browserSignIn: null,
          cloud: null,
        },
        supportsSubscriptionUsage: false,
      },
      expect.objectContaining({ id: 'alpha', loginCommand: 'alpha login' }),
    ]);
  });

  it('takes the CLI label, short name and gateway type from the plugin when it names them', () => {
    const [entry] = buildAgentProviderCatalogue(
      [
        plugin({
          id: 'acme',
          cliLabel: 'Acme CLI',
          shortName: 'Acme',
          knownAgentType: 'acme-code',
        }),
      ],
      [runtime('acme')]
    );

    expect(entry).toMatchObject({
      cliLabel: 'Acme CLI',
      shortName: 'Acme',
      knownAgentType: 'acme-code',
    });
  });

  it("takes the provider's auto mode from its runtime", () => {
    const [entry] = buildAgentProviderCatalogue(
      [plugin({ id: 'cursor' })],
      [
        runtime('cursor', {
          supportsAutoMode: false,
          newAgentAutoMode: true,
          newAgentAutoApprove: true,
          newAgentAutoApproveOnCloud: false,
        }),
      ]
    );
    expect(entry).toMatchObject({ supportsAutoMode: false, newAgentAutoApprove: true });
  });

  it('takes whether a new agent on a Switch Cloud machine starts with bypass from its runtime', () => {
    const [entry] = buildAgentProviderCatalogue(
      [plugin({ id: 'pi' })],
      [
        runtime('pi', {
          supportsAutoMode: false,
          newAgentAutoMode: true,
          newAgentAutoApprove: false,
          newAgentAutoApproveOnCloud: true,
        }),
      ]
    );
    expect(entry).toMatchObject({ newAgentAutoApprove: false, newAgentAutoApproveOnCloud: true });
  });

  it("takes whether a new agent starts in auto mode from the provider's runtime", () => {
    const [entry] = buildAgentProviderCatalogue(
      [plugin({ id: 'acme' })],
      [
        runtime('acme', {
          supportsAutoMode: true,
          newAgentAutoMode: false,
          newAgentAutoApprove: false,
          newAgentAutoApproveOnCloud: false,
        }),
      ]
    );

    expect(entry?.newAgentAutoMode).toBe(false);
  });

  it('refuses a plugin with no runtime, naming it', () => {
    expect(() =>
      buildAgentProviderCatalogue(
        [plugin({ id: 'acme' }), plugin({ id: 'beta' })],
        [runtime('beta')]
      )
    ).toThrow('No runtime in agent-providers for: acme.');
  });

  it('refuses a runtime with no plugin, naming it', () => {
    expect(() =>
      buildAgentProviderCatalogue([plugin({ id: 'beta' })], [runtime('beta'), runtime('acme')])
    ).toThrow('No plugin for: acme.');
  });

  it('takes what Switch can do for it from its runtime, as plain data', () => {
    const [entry] = buildAgentProviderCatalogue(
      [plugin({ id: 'acme' })],
      [
        {
          ...runtime('acme'),
          loginKinds: ['api-key', 'auth-json'],
          localSignIn: true,
          browserSignIn: { account: 'Acme' },
          box: {
            login: 'kept',
            browserSignIn: true,
            loginKinds: [],
            signInProxyHost: 'auth.acme.example',
            modelProviders: [],
          },
        },
      ]
    );

    expect(entry?.support).toEqual({
      id: 'acme',
      loginKinds: ['api-key', 'auth-json'],
      localSignIn: true,
      modelKey: null,
      browserSignIn: { account: 'Acme' },
      cloud: { login: 'kept', browserSignIn: true, loginKinds: [], modelProviders: [] },
    });
  });

  it('runs a sign-in itself only where it needs no terminal, or has a device flow', () => {
    const signsIn = (overrides: {
      loginCommand?: string | null;
      terminalLogin?: boolean;
      deviceLoginCommand?: string;
    }) =>
      buildAgentProviderCatalogue(
        [plugin({ id: 'acme' })],
        [{ ...runtime('acme'), ...overrides }]
      )[0]?.consoleSignIn;
    expect(signsIn({})).toBe(true);
    expect(signsIn({ terminalLogin: true })).toBe(false);
    expect(signsIn({ terminalLogin: true, deviceLoginCommand: 'acme login --device' })).toBe(true);
    // None offered (Pi): only a key.
    expect(signsIn({ loginCommand: null })).toBe(false);
  });

  it('passes on how it takes a model provider key', () => {
    const [entry] = buildAgentProviderCatalogue(
      [plugin({ id: 'acme' })],
      [
        {
          ...runtime('acme'),
          loginKinds: ['model-key'],
          modelKey: { providers: ['openai'], model: 'required', baseUrl: true },
        },
      ]
    );
    expect(entry?.support.modelKey).toEqual({
      providers: ['openai'],
      model: 'required',
      baseUrl: true,
    });
  });
});
