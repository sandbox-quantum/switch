import {
  templateSkillStatusMeta,
  type TemplateAgentSkillPlan,
  type TemplateSkillStatusTone,
} from '@switch-console/chat-ui/client/templates-client';

const TONE_CLASS: Record<TemplateSkillStatusTone, string> = {
  success: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300',
  warning: 'border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-300',
  info: 'border-blue-500/30 bg-blue-500/10 text-blue-700 dark:text-blue-300',
  default: 'border-border bg-muted/60 text-foreground-muted',
  error: 'border-destructive/40 bg-destructive/10 text-destructive',
};

export function TemplateSkillsPanels({
  skillPlan,
  resolutions,
  onResolutionChange,
  disabled,
}: {
  skillPlan: TemplateAgentSkillPlan[];
  resolutions: Record<string, string>;
  onResolutionChange: (key: string, choice: 'suffix' | 'use_existing') => void;
  disabled?: boolean;
}) {
  const nonEmpty = skillPlan.filter((group) => group.skills.length > 0);
  if (nonEmpty.length === 0) return null;

  return (
    <div className="flex flex-col gap-3">
      {nonEmpty.map((group) => (
        <div
          key={group.agentSlot}
          className="flex flex-col gap-2.5 rounded-lg border border-border bg-background px-4 py-3"
        >
          <div className="flex flex-col gap-0.5">
            <span className="text-[13px] font-normal text-foreground">
              <span className="font-semibold">Skills</span> · attached to {group.agentName}
            </span>
            <span className="text-xs text-foreground-muted">
              Skills the template carries are copied into your Library.
            </span>
          </div>
          <div className="flex flex-col gap-2.5">
            {group.skills.map((row) => {
              const meta = templateSkillStatusMeta(row);
              const resKey = `${group.agentSlot}:${row.slug}`;
              const selected = resolutions[resKey] ?? 'suffix';
              return (
                <div
                  key={resKey}
                  className="flex flex-col gap-1 border-t border-border/60 pt-2 first:border-t-0 first:pt-0"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${TONE_CLASS[meta.tone]}`}
                    >
                      {meta.label}
                    </span>
                    <span className="font-mono text-xs font-semibold text-foreground">
                      {row.slug}
                    </span>
                  </div>
                  <p className="text-xs text-foreground-muted">{meta.description}</p>
                  {row.status === 'clash' && (
                    <div className="mt-1 flex flex-col gap-1.5 pl-1">
                      <label className="flex cursor-pointer items-center gap-2 text-xs text-foreground">
                        <input
                          type="radio"
                          name={`template-skill-${resKey}`}
                          value="suffix"
                          checked={selected === 'suffix'}
                          disabled={disabled}
                          onChange={() => onResolutionChange(resKey, 'suffix')}
                        />
                        <span>Add the template&apos;s as {row.suggestedSlug ?? row.slug}</span>
                      </label>
                      <label className="flex cursor-pointer items-center gap-2 text-xs text-foreground">
                        <input
                          type="radio"
                          name={`template-skill-${resKey}`}
                          value="use_existing"
                          checked={selected === 'use_existing'}
                          disabled={disabled}
                          onChange={() => onResolutionChange(resKey, 'use_existing')}
                        />
                        <span>Use my existing {row.slug} instead</span>
                      </label>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      ))}
    </div>
  );
}
