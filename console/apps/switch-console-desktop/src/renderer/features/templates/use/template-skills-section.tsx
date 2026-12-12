import type { TemplateSkillPreviewPanel } from '@main/core/switch-servers/gateway-client';
import { cn } from '@renderer/utils/utils';

export function resolveSkillPanelLabel(
  agentName: string,
  values: Record<string, string | number | boolean | undefined>
): string | null {
  const resolved = agentName.replace(/\{([^{}]+)\}/g, (_, key: string) => {
    const val = values[key.trim()];
    return typeof val === 'string' && val.trim() ? val.trim() : `{${key}}`;
  });
  if (!resolved.trim() || /\{[^{}]+\}/.test(resolved)) {
    return null;
  }
  return resolved.trim();
}

export function resolveSkillPanelHeading(
  agentName: string,
  values: Record<string, string | number | boolean | undefined>
): string {
  const label = resolveSkillPanelLabel(agentName, values);
  if (label === null) {
    return 'Skills';
  }
  return `Skills · attached to ${label}`;
}

export function TemplateSkillsPreviewSection({
  panels,
  filledSlots,
  templateName,
  values,
  skillResolutions,
  onSelectResolution,
  previewError,
}: {
  panels: readonly TemplateSkillPreviewPanel[];
  filledSlots?: ReadonlyMap<string, string>;
  templateName: string;
  values: Record<string, string | number | boolean | undefined>;
  skillResolutions: Record<string, 'rename' | 'use_existing'>;
  onSelectResolution: (slug: string, choice: 'rename' | 'use_existing') => void;
  previewError?: string | null;
}) {
  return (
    <>
      {previewError && (
        <div
          role="alert"
          className="rounded-[11px] border border-amber-500/40 bg-amber-500/10 p-4 text-xs text-amber-900 dark:text-amber-200"
        >
          Could not preview skills for this template: {previewError}
        </div>
      )}
      {panels.map((panel) => {
        const existingAgentName = filledSlots?.get(panel.slot);
        const isFilledExisting = existingAgentName !== undefined;
        return (
          <div
            key={panel.slot}
            className="flex flex-col gap-3 rounded-[11px] border border-border bg-background p-4"
          >
            {isFilledExisting ? (
              <p className="text-xs text-foreground-muted">
                {existingAgentName
                  ? `Skills aren't added to an existing agent (${existingAgentName}).`
                  : "Skills aren't added to an existing agent."}
              </p>
            ) : (
              <>
                <div className="flex flex-col gap-0.5">
                  <h3 className="text-sm font-medium text-foreground">
                    {resolveSkillPanelHeading(panel.agentName, values)}
                  </h3>
                  <p className="text-xs text-foreground-muted">
                    Skills the template carries are copied into your Library.
                  </p>
                </div>
                <div className="flex flex-col gap-3">
                  {panel.skills.map((row) => (
                    <div key={row.name} className="flex flex-col gap-1 text-xs">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={cn(
                            'rounded px-1.5 py-0.5 text-[11px] font-medium',
                            row.status === 'new' &&
                              'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300',
                            row.status === 'clash' &&
                              'bg-amber-500/15 text-amber-800 dark:text-amber-300',
                            row.status === 'reused' &&
                              'bg-sky-500/15 text-sky-700 dark:text-sky-300',
                            row.status === 'built_in' && 'bg-muted text-foreground-muted',
                            row.status === 'not_found' && 'bg-destructive/15 text-destructive'
                          )}
                        >
                          {row.status === 'new'
                            ? 'New'
                            : row.status === 'clash'
                              ? 'Name in use'
                              : row.status === 'reused'
                                ? row.willUpdate
                                  ? 'Updated'
                                  : 'Reused'
                                : row.status === 'built_in'
                                  ? 'Built in'
                                  : 'Not found'}
                        </span>
                        <span className="font-mono text-foreground">{row.name}</span>
                      </div>
                      <p className="text-foreground-muted">
                        {row.status === 'new'
                          ? 'Added to your Library from this template.'
                          : row.status === 'clash'
                            ? 'You already have a different skill with this name.'
                            : row.status === 'reused'
                              ? row.willUpdate
                                ? 'Updated in your Library from this template.'
                                : row.reusedFromTemplate
                                  ? 'Your copy from the last time you used this template.'
                                  : 'From your Library.'
                              : row.status === 'built_in'
                                ? "Switch's own skill."
                                : `This template needs a skill called ${row.name} that you don't have.`}
                      </p>
                      {row.status === 'clash' && (
                        <div className="mt-1 flex flex-col gap-1.5 pl-1">
                          <label className="flex cursor-pointer items-center gap-2 text-foreground">
                            <input
                              type="radio"
                              name={`skill-clash-${panel.slot}-${row.name}`}
                              checked={(skillResolutions[row.name] ?? 'rename') === 'rename'}
                              onChange={() => onSelectResolution(row.name, 'rename')}
                            />
                            <span>
                              Add the template&apos;s as{' '}
                              {row.suggestedSlug ?? `${row.name}-${templateName}`}
                            </span>
                          </label>
                          <label className="flex cursor-pointer items-center gap-2 text-foreground">
                            <input
                              type="radio"
                              name={`skill-clash-${panel.slot}-${row.name}`}
                              checked={skillResolutions[row.name] === 'use_existing'}
                              onChange={() => onSelectResolution(row.name, 'use_existing')}
                            />
                            <span>Use my existing {row.name} instead</span>
                          </label>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </>
            )}
          </div>
        );
      })}
    </>
  );
}
