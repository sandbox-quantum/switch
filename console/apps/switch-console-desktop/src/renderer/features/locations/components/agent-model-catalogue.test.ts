import type { RepoAgentField } from '@switch-console/core/agents/plugins';
import { describe, expect, it } from 'vitest';
import {
  clearUnsupportedVariants,
  fieldCatalogueState,
  fieldWithCatalogue,
  type ModelCatalogueResult,
} from './agent-model-catalogue';

const modelField: RepoAgentField = {
  key: 'model',
  label: 'Model',
  type: 'text',
  catalogue: { kind: 'model' },
};

const variantField: RepoAgentField = {
  key: 'variant',
  label: 'Reasoning variant',
  type: 'text',
  catalogue: { kind: 'model-variant', modelField: 'model' },
};

const plainField: RepoAgentField = { key: 'instructions', label: 'Instructions', type: 'textarea' };

const CATALOGUE: ModelCatalogueResult = {
  kind: 'available',
  models: [
    { id: 'ollama/gemma4:latest', variants: [] },
    { id: 'google/gemini-2.5-flash', variants: ['high', 'max'] },
    { id: 'anthropic/claude-fable-5-2', variants: null },
  ],
};

describe('fieldCatalogueState', () => {
  it('leaves a field that declares no binding alone', () => {
    expect(fieldCatalogueState(plainField, { instructions: 'hi' }, CATALOGUE)).toEqual({});
  });

  it('explains that the catalogue is loading while allowing a typed model', () => {
    expect(fieldCatalogueState(modelField, { model: 'anything' }, undefined).note).toContain(
      'Loading models'
    );
  });

  describe('the model field', () => {
    it('accepts a model the host offers without comment', () => {
      const state = fieldCatalogueState(modelField, { model: 'ollama/gemma4:latest' }, CATALOGUE);

      expect(state.note).toBeUndefined();
      expect(state.warning).toBeFalsy();
    });

    it('offers the host’s models whatever is currently typed', () => {
      // The list is a way to discover what this host has, not only a check on
      // what was typed, so it is offered for a valid, blank or unknown value.
      for (const model of ['ollama/gemma4:latest', '', 'ollama/typo']) {
        expect(fieldCatalogueState(modelField, { model }, CATALOGUE).suggestions).toEqual(
          CATALOGUE.kind === 'available' ? CATALOGUE.models : []
        );
      }
    });

    it('warns about a model the host does not offer, and still allows it', () => {
      // Warns rather than blocks: the catalogue is a snapshot of a machine that
      // changes without us, and the model may be about to exist.
      const state = fieldCatalogueState(modelField, { model: 'ollama/typo' }, CATALOGUE);

      expect(state.warning).toBe(true);
      expect(state.note).toContain('ollama/typo');
      expect(state.disabled).toBeFalsy();
    });

    it('stays quiet while a name is still being typed', () => {
      // The field is checked on every keystroke. Warning as soon as the value
      // stops matching would put a warning under the box for most of the time
      // the user spends typing a perfectly good name.
      for (const partial of ['g', 'google/', 'google/gemini-2.5-fl']) {
        const state = fieldCatalogueState(modelField, { model: partial }, CATALOGUE);
        expect(state.warning).toBeFalsy();
        expect(state.note).toBeUndefined();
      }
    });

    it('warns once the name can no longer become a real one', () => {
      const state = fieldCatalogueState(modelField, { model: 'google/gemini-9' }, CATALOGUE);
      expect(state.warning).toBe(true);
    });

    it('says nothing about a blank model, which means the host default', () => {
      const state = fieldCatalogueState(modelField, { model: '  ' }, CATALOGUE);

      expect(state.note).toBeUndefined();
      expect(state.warning).toBeFalsy();
    });
  });

  describe('the reasoning-variant field', () => {
    it('offers exactly the variants the chosen model accepts', () => {
      const state = fieldCatalogueState(
        variantField,
        { model: 'google/gemini-2.5-flash' },
        CATALOGUE
      );

      expect(state.options).toEqual([
        { value: '', label: 'Default' },
        { value: 'high', label: 'high' },
        { value: 'max', label: 'max' },
      ]);
      expect(state.disabled).toBeFalsy();
    });

    it('disables itself for a model with no variants, and says why', () => {
      // The Ollama case. OpenCode would accept a variant here and ignore it in
      // silence, so the field says so instead of looking configurable.
      const state = fieldCatalogueState(variantField, { model: 'ollama/gemma4:latest' }, CATALOGUE);

      expect(state.disabled).toBe(true);
      expect(state.note).toContain('no reasoning variants');
    });

    it('stays a plain box for a model whose variants the host cannot list', () => {
      const state = fieldCatalogueState(
        variantField,
        { model: 'anthropic/claude-fable-5-2', variant: 'high' },
        CATALOGUE
      );

      expect(state).toEqual({
        note: "This host doesn't say which reasoning variants anthropic/claude-fable-5-2 accepts.",
      });
    });

    it('warns when a value left over from another model would be ignored', () => {
      const state = fieldCatalogueState(
        variantField,
        { model: 'google/gemini-2.5-flash', variant: 'xhigh' },
        CATALOGUE
      );

      expect(state.warning).toBe(true);
      expect(state.note).toContain('would be ignored');
      expect(state.options).toBeDefined();
    });

    it('asks for a model first rather than guessing which variants apply', () => {
      const state = fieldCatalogueState(variantField, { model: '' }, CATALOGUE);

      expect(state.note).toContain('Choose a model');
      expect(state.warning).toBeFalsy();
    });

    it('stays quiet when the model itself is the problem', () => {
      // The model field already flags it; two warnings for one mistake is noise.
      expect(fieldCatalogueState(variantField, { model: 'ollama/typo' }, CATALOGUE)).toEqual({});
    });
  });

  describe('when the host could not be asked', () => {
    const unavailable: ModelCatalogueResult = { kind: 'unavailable', reason: 'Ran out of coffee.' };

    it('says so on a bound field rather than pretending the value is checked', () => {
      const state = fieldCatalogueState(modelField, { model: 'whatever' }, unavailable);

      expect(state.note).toContain('Ran out of coffee.');
      expect(state.warning).toBeFalsy();
    });

    it('offers no suggestions, so the field stays a plain box', () => {
      expect(
        fieldCatalogueState(modelField, { model: 'x' }, unavailable).suggestions
      ).toBeUndefined();
    });

    it('leaves the field usable, with the type its provider declared', () => {
      const state = fieldCatalogueState(variantField, { model: 'x', variant: 'y' }, unavailable);

      expect(state.disabled).toBeFalsy();
      expect(fieldWithCatalogue(variantField, state).type).toBe('text');
    });
  });
});

describe('fieldWithCatalogue', () => {
  it('turns a field into a select once the catalogue supplies choices', () => {
    const state = fieldCatalogueState(
      variantField,
      { model: 'google/gemini-2.5-flash' },
      CATALOGUE
    );
    const rendered = fieldWithCatalogue(variantField, state);

    expect(rendered.type).toBe('select');
    expect(rendered.options).toEqual(state.options);
  });

  it('leaves the declared type in place when there are no choices to offer', () => {
    expect(fieldWithCatalogue(modelField, {})).toBe(modelField);
  });
});

it('uses the same editable model suggestions even for a legacy select field', () => {
  const field = {
    key: 'model',
    label: 'Model',
    type: 'select' as const,
    catalogue: { kind: 'model' as const },
    options: [],
  };
  const state = fieldCatalogueState(
    field,
    {},
    { kind: 'available', models: [{ id: 'example-model', variants: [] }] }
  );
  expect(state.options).toBeUndefined();
  expect(state.suggestions).toEqual([{ id: 'example-model', variants: [] }]);
});

describe('clearUnsupportedVariants', () => {
  const fields = [modelField, variantField];

  it('clears the variant when the selected model accepts no variants', () => {
    const form = { model: 'ollama/gemma4:latest', variant: 'high' };
    expect(clearUnsupportedVariants(fields, form, CATALOGUE)).toEqual({
      model: 'ollama/gemma4:latest',
      variant: '',
    });
  });

  it('keeps the variant when the selected model supports variants', () => {
    const form = { model: 'google/gemini-2.5-flash', variant: 'high' };
    expect(clearUnsupportedVariants(fields, form, CATALOGUE)).toBe(form);
  });

  it('keeps the variant when the model’s variants are unknown or the catalogue is unavailable', () => {
    const unknownModel = { model: 'anthropic/claude-fable-5-2', variant: 'high' };
    expect(clearUnsupportedVariants(fields, unknownModel, CATALOGUE)).toBe(unknownModel);
    expect(
      clearUnsupportedVariants(
        fields,
        { model: 'ollama/gemma4:latest', variant: 'high' },
        { kind: 'unavailable', reason: 'offline' }
      )
    ).toEqual({ model: 'ollama/gemma4:latest', variant: 'high' });
  });
});
