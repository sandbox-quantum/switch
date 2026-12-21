import {
  bedrockDefaultModel,
  type ModelKeySupport,
  type ModelProvider,
  modelKeyHint,
  modelProviderLabel,
  regionKind,
  takesBaseUrl,
} from '../model/model-key-login';
import { VERTEX_DEFAULT_REGION } from '../model/vertex-login';
import { Input } from '../primitives/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../primitives/select';

/**
 * What the model provider key form holds besides the key itself (for Vertex
 * AI, the service account key's JSON): the region for Bedrock and Vertex AI,
 * and Vertex AI's project.
 */
export type ModelKeyDraft = {
  provider: ModelProvider;
  model: string;
  baseUrl: string;
  region: string;
  project: string;
};

/** A draft for `provider`, nothing filled in but Vertex AI's usual region. */
export function modelKeyDraftFor(provider: ModelProvider): ModelKeyDraft {
  return {
    provider,
    model: '',
    baseUrl: '',
    region: provider === 'vertex' ? VERTEX_DEFAULT_REGION : '',
    project: '',
  };
}

/** The form's first state: the first model provider the CLI takes, nothing else filled in. */
export function modelKeyDraft(support: ModelKeySupport): ModelKeyDraft {
  const provider = support.providers[0];
  if (!provider) throw new Error('A model provider key is offered for a CLI that takes none.');
  return modelKeyDraftFor(provider);
}

/**
 * Whether the draft has what the CLI needs beside the key: a model where it
 * needs one, a region for Bedrock and Vertex AI, and Vertex AI's project.
 */
export function modelKeyDraftReady(support: ModelKeySupport, draft: ModelKeyDraft): boolean {
  if (support.model === 'required' && draft.model.trim() === '') return false;
  if (regionKind(draft.provider) !== null && draft.region.trim() === '') return false;
  if (draft.provider === 'vertex' && draft.project.trim() === '') return false;
  return true;
}

/** Whether the key for `provider` is a service account key's JSON (Vertex AI) rather than one line. */
export function keyIsServiceAccount(provider: ModelProvider): boolean {
  return provider === 'vertex';
}

/** The model field's placeholder, by model provider: the shape of an id there. */
const MODEL_PLACEHOLDERS: Partial<Record<ModelProvider, string>> = {};

/** A Bedrock model field's placeholder: the region's own model once a region is typed. */
export function bedrockModelPlaceholder(region: string, cli?: string): string {
  return bedrockDefaultModel(region, cli) ?? 'eu.anthropic.claude-opus-5-5';
}

/** The model field's placeholder for `draft`, for the CLI `cli`. */
function modelPlaceholder(
  draft: { provider: ModelProvider; region: string },
  cli: string
): string | undefined {
  if (draft.provider === 'amazon-bedrock') return bedrockModelPlaceholder(draft.region, cli);
  return MODEL_PLACEHOLDERS[draft.provider];
}

/**
 * Under an empty Bedrock model field, the model used instead for the region
 * typed, by the CLI given the login (`cli`; Qwen Code has one of its own): a
 * CLI's own Bedrock default can be one a key from another region is refused,
 * or one the CLI doesn't list.
 */
export function BedrockModelDefault({
  model,
  region,
  cli,
}: {
  model: string;
  region: string;
  cli?: string;
}) {
  const fallback = model.trim() === '' ? bedrockDefaultModel(region, cli) : null;
  if (!fallback) return null;
  return (
    <span className="block text-[11px] text-foreground-muted">Left empty, {fallback} is used.</span>
  );
}

/** Whether the form asks for an endpoint for `provider`'s key: where the CLI takes one, and the provider's API can stand in. */
function showsEndpoint(support: ModelKeySupport, provider: ModelProvider): boolean {
  return support.baseUrl && takesBaseUrl(provider);
}

/** Which model provider the key is for, and what that provider's key is. */
export function ModelKeyProvider({
  support,
  draft,
  disabled,
  onChange,
}: {
  support: ModelKeySupport;
  draft: ModelKeyDraft;
  disabled: boolean;
  onChange: (draft: ModelKeyDraft) => void;
}) {
  return (
    <div className="space-y-1">
      <label className="flex items-center gap-2 text-xs text-foreground-muted">
        <span>Model provider</span>
        <Select
          value={draft.provider}
          disabled={disabled}
          onValueChange={(value) => {
            if (value !== null)
              onChange({ ...modelKeyDraftFor(value as ModelProvider), model: draft.model });
          }}
        >
          <SelectTrigger size="sm" aria-label="Model provider">
            <SelectValue>
              {(value: string) => modelProviderLabel(value as ModelProvider)}
            </SelectValue>
          </SelectTrigger>
          <SelectContent alignItemWithTrigger={false} side="bottom" align="start">
            {support.providers.map((provider) => (
              <SelectItem key={provider} value={provider}>
                {modelProviderLabel(provider)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </label>
      <p className="text-xs text-foreground-muted">
        {modelKeyHint(draft.provider, showsEndpoint(support, draft.provider))}
      </p>
    </div>
  );
}

/** The model, and the endpoint, region or project where the model provider takes one. */
export function ModelKeyDetails({
  cli,
  support,
  draft,
  disabled,
  onChange,
}: {
  /** The CLI the login is for, whose Bedrock default the model field names. */
  cli: string;
  support: ModelKeySupport;
  draft: ModelKeyDraft;
  disabled: boolean;
  onChange: (draft: ModelKeyDraft) => void;
}) {
  const endpoint = showsEndpoint(support, draft.provider);
  const region = regionKind(draft.provider);
  return (
    <div className="flex flex-wrap gap-2">
      {draft.provider === 'vertex' && (
        <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
          <span>Google Cloud project</span>
          <Input
            aria-label="Google Cloud project"
            autoComplete="off"
            spellCheck={false}
            placeholder="my-gcp-project"
            value={draft.project}
            onChange={(event) => onChange({ ...draft, project: event.target.value })}
            disabled={disabled}
          />
        </label>
      )}
      {support.model !== 'none' && (
        <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
          <span>{support.model === 'required' ? 'Model' : 'Model (optional)'}</span>
          <Input
            aria-label="Model"
            autoComplete="off"
            spellCheck={false}
            placeholder={modelPlaceholder(draft, cli)}
            value={draft.model}
            onChange={(event) => onChange({ ...draft, model: event.target.value })}
            disabled={disabled}
          />
          {draft.provider === 'amazon-bedrock' && support.model === 'optional' && (
            <BedrockModelDefault model={draft.model} region={draft.region} cli={cli} />
          )}
        </label>
      )}
      {region !== null && (
        <label className="w-36 space-y-1 text-xs text-foreground-muted">
          <span>{region === 'aws' ? 'AWS region' : 'Region'}</span>
          <Input
            aria-label={region === 'aws' ? 'AWS region' : 'Region'}
            autoComplete="off"
            spellCheck={false}
            placeholder={region === 'aws' ? 'eu-central-1' : 'europe-west1'}
            value={draft.region}
            onChange={(event) => onChange({ ...draft, region: event.target.value })}
            disabled={disabled}
          />
        </label>
      )}
      {endpoint && (
        <label className="w-full space-y-1 text-xs text-foreground-muted">
          <span>Endpoint (optional, for a gateway or a compatible service)</span>
          <Input
            aria-label="Endpoint"
            autoComplete="off"
            spellCheck={false}
            placeholder={
              draft.provider === 'openai'
                ? 'https://api.openai.com/v1'
                : 'https://api.anthropic.com'
            }
            value={draft.baseUrl}
            onChange={(event) => onChange({ ...draft, baseUrl: event.target.value })}
            disabled={disabled}
          />
        </label>
      )}
    </div>
  );
}
