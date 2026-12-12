/**
 * Console's template skill clash picker: renders preview rows, hides raw
 * `{param}` placeholders until filled, distinguishes template-sourced vs
 * hand-made reused skills, sends the chosen clash resolution, and shows an
 * error alert when preview fails.
 */
import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { userEvent } from 'vitest/browser';
import type { TemplateSkillPreviewPanel } from '@main/core/switch-servers/gateway-client';
import {
  buildManagedTemplateRunPayload,
  extractGatewayErrorDetail,
} from '@renderer/features/templates/template-use-view';
import { TemplateSkillsPreviewSection } from '@renderer/features/templates/use/template-skills-section';
import { serverSupportsSkillsRev17 } from '@shared/core/switch-servers/gateway-compatibility';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import '@renderer/index.css';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(node: React.ReactNode) {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(node));
}

const SAMPLE_PANELS: TemplateSkillPreviewPanel[] = [
  {
    slot: 'reviewer',
    agentName: '{agent_name}',
    skills: [
      {
        name: 'pr-review',
        kind: 'inline',
        status: 'clash',
        suggestedSlug: 'pr-review-review-kit',
        existingSkillId: 'sk-1',
        reusedFromTemplate: false,
      },
      {
        name: 'deploy-steps',
        kind: 'inline',
        status: 'reused',
        suggestedSlug: null,
        existingSkillId: 'sk-2',
        reusedFromTemplate: true,
      },
      {
        name: 'personal-style',
        kind: 'named',
        status: 'reused',
        suggestedSlug: null,
        existingSkillId: 'sk-3',
        reusedFromTemplate: false,
      },
    ],
  },
];

describe('TemplateSkillsPreviewSection', () => {
  it('renders clash picker, resolves heading once param is filled, and emits chosen resolutions', async () => {
    const onSubmit = vi.fn();

    function Harness() {
      const [values, setValues] = useState<Record<string, string>>({});
      const [resolutions, setResolutions] = useState<Record<string, 'rename' | 'use_existing'>>({
        'pr-review': 'rename',
      });
      return (
        <div>
          <input
            aria-label="Agent name"
            value={values.agent_name ?? ''}
            onChange={(e) => setValues({ agent_name: e.target.value })}
          />
          <TemplateSkillsPreviewSection
            panels={SAMPLE_PANELS}
            templateName="review-kit"
            values={values}
            skillResolutions={resolutions}
            onSelectResolution={(slug, choice) =>
              setResolutions((prev) => ({ ...prev, [slug]: choice }))
            }
          />
          <button type="button" onClick={() => onSubmit(resolutions)}>
            Create
          </button>
        </div>
      );
    }

    await render(<Harness />);
    const text = container!.textContent ?? '';
    expect(text).toContain('Name in use');
    expect(text).not.toContain('{agent_name}');
    expect(text).toContain('Your copy from the last time you used this template.');
    expect(text).toContain('From your Library.');

    const nameInput = container!.querySelector(
      'input[aria-label="Agent name"]'
    ) as HTMLInputElement;
    await userEvent.type(nameInput, 'Code Reviewer');
    expect(container!.textContent).toContain('Skills · attached to Code Reviewer');

    const useExistingRadio = Array.from(container!.querySelectorAll('label'))
      .find((el) => el.textContent?.includes('Use my existing pr-review instead'))
      ?.querySelector('input[type="radio"]') as HTMLInputElement;
    await userEvent.click(useExistingRadio);

    const createBtn = Array.from(container!.querySelectorAll('button')).find(
      (b) => b.textContent === 'Create'
    ) as HTMLButtonElement;
    await userEvent.click(createBtn);
    expect(onSubmit).toHaveBeenCalledWith({ 'pr-review': 'use_existing' });
  });

  it('shows a visible alert when preview fails and shows Updated for willUpdate rows', async () => {
    await render(
      <TemplateSkillsPreviewSection
        panels={[
          {
            slot: 'helper',
            agentName: 'Helper',
            skills: [
              {
                name: 'auto-sync',
                kind: 'inline',
                status: 'reused',
                suggestedSlug: null,
                existingSkillId: 'sk-auto',
                reusedFromTemplate: false,
                willUpdate: true,
              },
            ],
          },
        ]}
        templateName="broken-kit"
        values={{}}
        skillResolutions={{}}
        onSelectResolution={() => {}}
        previewError="Invalid skill name"
      />
    );
    const alert = container!.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain(
      'Could not preview skills for this template: Invalid skill name'
    );
    expect(container!.textContent).toContain('Updated');
    expect(container!.textContent).toContain('Updated in your Library from this template.');
    expect(container!.textContent).not.toContain(
      'Your copy from the last time you used this template.'
    );
  });

  it('hides skill rows and shows muted note naming the selected existing agent', async () => {
    await render(
      <TemplateSkillsPreviewSection
        panels={SAMPLE_PANELS}
        filledSlots={new Map([['reviewer', 'notes-writer']])}
        templateName="review-kit"
        values={{ agent_name: 'Code Reviewer' }}
        skillResolutions={{}}
        onSelectResolution={() => {}}
      />
    );
    const text = container!.textContent ?? '';
    expect(text).toContain("Skills aren't added to an existing agent (notes-writer).");
    expect(text).not.toContain('Skills · attached to Code Reviewer');
    expect(text).not.toContain('pr-review');
    expect(text).not.toContain('Name in use');
  });

  it('omits templateId and skillResolutions on a revision 16 server and formats 422 list details', () => {
    const rev16 = {
      version: '0.41.0',
      contracts: { 'gateway-api': { speaks: 16, accepts: 2 } },
    };
    const rev17 = {
      version: '0.42.0',
      contracts: { 'gateway-api': { speaks: 17, accepts: 2 } },
    };

    const payload16 = buildManagedTemplateRunPayload({
      agents: [],
      yamlText: null,
      inputs: {},
      templateName: 'notes-kit',
      templateId: 'tpl-123',
      skillResolutions: { 'shared-notes': 'rename' },
      skillsRev17Supported: serverSupportsSkillsRev17(rev16),
    });
    expect(payload16).not.toHaveProperty('templateId');
    expect(payload16).not.toHaveProperty('skillResolutions');

    const payload17 = buildManagedTemplateRunPayload({
      agents: [],
      yamlText: null,
      inputs: {},
      templateName: 'notes-kit',
      templateId: 'tpl-123',
      skillResolutions: { 'shared-notes': 'rename' },
      skillsRev17Supported: serverSupportsSkillsRev17(rev17),
    });
    expect(payload17.templateId).toBe('tpl-123');
    expect(payload17.skillResolutions).toEqual({ 'shared-notes': 'rename' });

    const list422 = new RpcError({
      __switchConsoleRpcError: true,
      code: 'GatewayError',
      message: 'Switch gateway returned 422',
      data: {
        status: 422,
        detail: [
          {
            loc: ['body', 'template_id'],
            msg: 'Extra inputs are not permitted',
            type: 'extra_forbidden',
          },
        ],
      },
    });
    expect(extractGatewayErrorDetail(list422)).toBe('Extra inputs are not permitted');
  });
});
