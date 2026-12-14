import {
  type ModelKeySupport,
  type ModelProvider,
  modelKeyHint,
  modelProviderLabel,
  takesBaseUrl,
} from '../model/model-key-login';
import { Input } from '../primitives/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../primitives/select';

/** What the model provider key form holds besides the key itself. */
export type ModelKeyDraft = {
  provider: ModelProvider;
  model: string;
  baseUrl: string;
  region: string;
};

/** The form's first state: the first model provider the CLI takes, nothing else filled in. */
export function modelKeyDraft(support: ModelKeySupport): ModelKeyDraft {
  const provider = support.providers[0];
  if (!provider) throw new Error('A model provider key is offered for a CLI that takes none.');
  return { provider, model: '', baseUrl: '', region: '' };
}

/** Whether the draft has what the CLI needs beside the key: a model where it needs one, a Bedrock region. */
export function modelKeyDraftReady(support: ModelKeySupport, draft: ModelKeyDraft): boolean {
  if (support.model === 'required' && draft.model.trim() === '') return false;
  if (draft.provider === 'amazon-bedrock' && draft.region.trim() === '') return false;
  return true;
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
              onChange({ ...draft, provider: value as ModelProvider, baseUrl: '', region: '' });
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

/** The model, and the endpoint or region where the model provider takes one. */
export function ModelKeyDetails({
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
  const endpoint = showsEndpoint(support, draft.provider);
  const bedrock = draft.provider === 'amazon-bedrock';
  return (
    <div className="flex flex-wrap gap-2">
      {support.model !== 'none' && (
        <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
          <span>{support.model === 'required' ? 'Model' : 'Model (optional)'}</span>
          <Input
            aria-label="Model"
            autoComplete="off"
            spellCheck={false}
            placeholder={bedrock ? 'eu.anthropic.claude-sonnet-5' : undefined}
            value={draft.model}
            onChange={(event) => onChange({ ...draft, model: event.target.value })}
            disabled={disabled}
          />
        </label>
      )}
      {bedrock && (
        <label className="w-36 space-y-1 text-xs text-foreground-muted">
          <span>AWS region</span>
          <Input
            aria-label="AWS region"
            autoComplete="off"
            spellCheck={false}
            placeholder="eu-central-1"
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
