import { AdvancedConfigSection as SharedAdvancedConfigSection } from '@switch-console/chat-ui/components/new-agent-form';
import type { RepoAgentField } from '@switch-console/core/agents/plugins';
import { DefinitionFieldInput, type FormState, type FormValue } from '../agent-definition-fields';
import { fieldCatalogueState, type ModelCatalogueResult } from '../agent-model-catalogue';

/** Why the advanced configuration is not all the server defines, when it is not. */
export function AdvancedConfigProblem({ problem }: { problem: string | null }) {
  if (!problem) return null;
  return (
    <p role="alert" className="text-xs text-foreground-destructive">
      {problem}
    </p>
  );
}

/**
 * The collapsed section itself, for an agent this Console runs or a managed
 * one: the model and the server's fields for the provider either way.
 */
export function AdvancedConfigSection({
  providerLabel,
  fields,
  form,
  catalogue,
  onFieldChange,
}: {
  providerLabel: string | null;
  fields: RepoAgentField[];
  form: FormState;
  catalogue: ModelCatalogueResult | undefined;
  onFieldChange: (key: string, value: FormValue) => void;
}) {
  return (
    <SharedAdvancedConfigSection
      providerLabel={providerLabel}
      fields={fields}
      fieldNote={(field) => fieldCatalogueState(field, form, catalogue).note}
      renderInput={(field) => (
        <DefinitionFieldInput
          suggestions={fieldCatalogueState(field, form, catalogue).suggestions}
          field={field}
          value={form[field.key] ?? (field.type === 'boolean' ? false : '')}
          onChange={(value) => onFieldChange(field.key, value)}
        />
      )}
    />
  );
}
