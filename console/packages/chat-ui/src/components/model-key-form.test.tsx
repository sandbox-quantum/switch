import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { MachineLoginInput } from '../contracts/machine-logins';
import {
  MODEL_PROVIDERS,
  type ModelKeySupport,
  type ModelProvider,
  modelProviderLabel,
} from '../model/model-key-login';
import {
  modelKeyOn,
  noProviderSupport,
  type ProviderSupport,
  providerLoginKinds,
  supportWithFlag,
} from '../model/provider-catalogue';
import { GiveMachineLogin, type OperationOutcome } from './give-machine-login';

afterEach(cleanup);

/** A provider that takes every model provider's key, here and on Switch Cloud. */
const everyModelProvider: ProviderSupport = {
  ...noProviderSupport('goose'),
  loginKinds: ['model-key'],
  modelKey: { providers: MODEL_PROVIDERS, model: 'required', baseUrl: true },
  cloud: {
    login: 'gateway',
    browserSignIn: false,
    loginKinds: ['model-key'],
    modelProviders: MODEL_PROVIDERS,
  },
};

const serviceAccount = JSON.stringify({
  type: 'service_account',
  client_email: 'vertex-user@example-project.iam.gserviceaccount.com',
  private_key: '-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n',
});

function renderForm(
  modelKey: ModelKeySupport | null,
  kinds = providerLoginKinds(everyModelProvider, false)
) {
  const give = vi.fn(async (_login: MachineLoginInput) => 'op-1');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <GiveMachineLogin
        machineName="Switch Cloud"
        provider="goose"
        providerName="Goose"
        account=""
        kinds={kinds}
        modelKey={modelKey}
        thisComputer={false}
        browser={null}
        browserNote={null}
        queryKey={['test']}
        give={give}
        outcome={async (): Promise<OperationOutcome> => ({ state: 'pending' })}
        withdraw={async () => {}}
        failureText={(_error, fallback) => fallback}
        sealing={null}
        onClose={() => {}}
      />
    </QueryClientProvider>
  );
  return give;
}

async function pick(provider: ModelProvider) {
  await userEvent.click(screen.getByRole('combobox', { name: 'Model provider' }));
  await userEvent.click(await screen.findByRole('option', { name: modelProviderLabel(provider) }));
}

function type(label: string, value: string, selector = 'input') {
  fireEvent.change(screen.getByLabelText(label, { selector }), { target: { value } });
}

/** What each model provider's form asks for besides the key and the model. */
const FIELDS: Record<ModelProvider, { region: string | null; project: boolean; json: boolean }> = {
  anthropic: { region: null, project: false, json: false },
  openai: { region: null, project: false, json: false },
  google: { region: null, project: false, json: false },
  openrouter: { region: null, project: false, json: false },
  xai: { region: null, project: false, json: false },
  groq: { region: null, project: false, json: false },
  'amazon-bedrock': { region: 'AWS region', project: false, json: false },
  vertex: { region: 'Region', project: true, json: true },
};

describe.each([
  { where: 'on a person’s own computer', cloud: false },
  { where: 'on Switch Cloud', cloud: true },
])('the model provider key form $where', ({ cloud }) => {
  const support = modelKeyOn(everyModelProvider, cloud)!;

  it.each([...MODEL_PROVIDERS])('asks %s for what it needs, and gives it', async (provider) => {
    const give = renderForm(support);
    if (provider !== 'anthropic') await pick(provider);
    const fields = FIELDS[provider];
    const endpoint = !cloud && (provider === 'anthropic' || provider === 'openai');
    expect(screen.queryByLabelText('Endpoint') !== null).toBe(endpoint);
    if (cloud) expect(screen.queryByText(/endpoint/i)).toBeNull();
    expect(screen.queryByLabelText('Google Cloud project') !== null).toBe(fields.project);
    expect(screen.queryByLabelText('Service account key') !== null).toBe(fields.json);
    expect(screen.queryByLabelText('API key', { selector: 'input' }) !== null).toBe(!fields.json);
    for (const region of ['AWS region', 'Region'])
      expect(screen.queryByLabelText(region) !== null).toBe(fields.region === region);

    const signIn = screen.getByRole('button', { name: 'Sign in' });
    if (fields.json) type('Service account key', serviceAccount, 'textarea');
    else type('API key', 'test-key');
    type('Model', 'some-model');
    if (fields.region === 'AWS region') {
      expect(signIn).toBeDisabled();
      type('AWS region', 'eu-central-1');
    }
    if (fields.project) {
      // Vertex AI starts on its usual region; the project is still to give.
      expect((screen.getByLabelText('Region') as HTMLInputElement).value).toBe('global');
      expect(signIn).toBeDisabled();
      type('Google Cloud project', 'example-project');
    }
    expect(signIn).toBeEnabled();
    await userEvent.click(signIn);
    expect(give).toHaveBeenCalledWith({
      source: 'model-key',
      provider,
      key: fields.json ? serviceAccount : 'test-key',
      model: 'some-model',
      baseUrl: '',
      region: fields.region === 'AWS region' ? 'eu-central-1' : fields.project ? 'global' : '',
      project: fields.project ? 'example-project' : '',
    });
  });
});

describe('the model provider key form on Switch Cloud', () => {
  it('offers only the model providers the box takes for the provider', async () => {
    const support = modelKeyOn(
      {
        ...everyModelProvider,
        cloud: { ...everyModelProvider.cloud!, modelProviders: ['anthropic', 'xai'] },
      },
      true
    )!;
    renderForm(support);
    await userEvent.click(screen.getByRole('combobox', { name: 'Model provider' }));
    expect((await screen.findAllByRole('option')).map((option) => option.textContent)).toEqual([
      'Anthropic',
      'xAI',
    ]);
  });

  it('clears a pasted API key when the model provider turns to Vertex AI', async () => {
    renderForm(modelKeyOn(everyModelProvider, true));
    type('API key', 'test-key');
    await pick('vertex');
    expect((screen.getByLabelText('Service account key') as HTMLTextAreaElement).value).toBe('');
  });
});

describe('a Bedrock key with no model', () => {
  it('says which model the region it was made in uses instead', async () => {
    renderForm({ providers: ['amazon-bedrock'], model: 'optional', baseUrl: false });
    expect(screen.queryByText(/Left empty/)).toBeNull();
    type('AWS region', 'eu-west-1');
    expect(screen.getByText('Left empty, eu.anthropic.claude-opus-5-5 is used.')).toBeVisible();
    expect(screen.getByLabelText('Model')).toHaveAttribute(
      'placeholder',
      'eu.anthropic.claude-opus-5-5'
    );
    type('AWS region', 'us-east-2');
    expect(screen.getByText('Left empty, us.anthropic.claude-opus-5-5 is used.')).toBeVisible();
    // The placeholder follows the region too, rather than showing an EU id in the US.
    expect(screen.getByLabelText('Model')).toHaveAttribute(
      'placeholder',
      'us.anthropic.claude-opus-5-5'
    );
    type('Model', 'eu.anthropic.claude-opus-5');
    expect(screen.queryByText(/Left empty/)).toBeNull();
  });

  it('names a profile Pi and Cline list in Asia-Pacific: jp. in Tokyo, global. in Mumbai', () => {
    renderForm({ providers: ['amazon-bedrock'], model: 'optional', baseUrl: false });
    type('AWS region', 'ap-northeast-1');
    expect(screen.getByText('Left empty, jp.anthropic.claude-opus-5-5 is used.')).toBeVisible();
    expect(screen.getByLabelText('Model')).toHaveAttribute(
      'placeholder',
      'jp.anthropic.claude-opus-5-5'
    );
    type('AWS region', 'ap-south-1');
    expect(screen.getByText('Left empty, global.anthropic.claude-opus-5-5 is used.')).toBeVisible();
  });

  it('says nothing where the CLI needs a model given', () => {
    renderForm({ providers: ['amazon-bedrock'], model: 'required', baseUrl: false });
    type('AWS region', 'eu-west-1');
    expect(screen.queryByText(/Left empty/)).toBeNull();
  });
});

describe('Claude Code’s Amazon Bedrock login', () => {
  const claude: ProviderSupport = {
    ...noProviderSupport('claude'),
    loginKinds: ['setup-token', 'api-key', 'vertex', 'bedrock'],
    cloud: {
      login: 'gateway',
      browserSignIn: true,
      loginKinds: ['setup-token', 'api-key', 'vertex', 'bedrock'],
      modelProviders: ['anthropic'],
    },
  };

  it.each([false, true])(
    'is a Bedrock API key, its region and maybe a model (cloud: %s)',
    async (cloud) => {
      const kinds = providerLoginKinds(claude, false, cloud).filter(
        (kind) => kind.value === 'bedrock'
      );
      expect(kinds).toEqual([{ value: 'bedrock', label: 'Amazon Bedrock' }]);
      const give = renderForm(null, kinds);
      expect(screen.getByText(/signs in to Amazon Bedrock with a Bedrock API key/)).toBeVisible();
      const signIn = screen.getByRole('button', { name: 'Sign in' });
      type('Bedrock API key', 'test-key');
      expect(signIn).toBeDisabled();
      type('AWS region', 'eu-central-1');
      expect(screen.getByText('Left empty, eu.anthropic.claude-opus-5-5 is used.')).toBeVisible();
      expect(signIn).toBeEnabled();
      await userEvent.click(signIn);
      expect(give).toHaveBeenCalledWith({
        source: 'bedrock',
        key: 'test-key',
        region: 'eu-central-1',
        model: '',
      });
    }
  );

  it('is offered only with additional_agent_providers on', () => {
    const kinds = (on: boolean, cloud: boolean) =>
      providerLoginKinds(supportWithFlag(claude, on), false, cloud).map((kind) => kind.value);
    expect(kinds(true, false)).toContain('bedrock');
    expect(kinds(true, true)).toContain('bedrock');
    expect(kinds(false, false)).toEqual(['setup-token', 'api-key', 'vertex']);
    expect(kinds(false, true)).toEqual(['setup-token', 'api-key', 'vertex']);
  });
});
