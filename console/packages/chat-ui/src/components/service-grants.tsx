import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import type {
  GrantGitHub,
  GrantableService,
  ServiceGrant,
  ToolLevels,
} from '../contracts/service-grants';
import { levelLabel, onOffGrantLabel } from '../model/agent-connections';
import { failureText } from '../model/failures';
import {
  accountChangedNote,
  grantCardNote,
  grantStands,
  grantedRepositoryNames,
  onOffGrantBlock,
  onOffGrantNote,
} from '../model/service-grants';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';
import { DisclosureRow } from '../primitives/disclosure-row';
import { SegmentedControl } from '../primitives/segmented-control';
import { Switch } from '../primitives/switch';

/**
 * A service whose agents use the owner's own token: the grant is on or off,
 * at the connection's level, and says what that means. A service that lists
 * its tools by level (`grant_levels`) turns on at Read, and, while on, its
 * level can be changed.
 */
export function OnOffGrant({
  service,
  grant,
  agentName,
  busy,
  onTurnOn,
  onTurnOff,
  readToolLevels,
}: {
  service: GrantableService;
  grant: ServiceGrant | null;
  agentName: string;
  busy: boolean;
  /** Reads what each level offers; null where the app cannot ask. */
  readToolLevels: (() => Promise<ToolLevels>) | null;
  /** `access` is null to turn it on at the server's default: Read where it has levels. */
  onTurnOn: (access: 'read' | 'write' | null) => void;
  onTurnOff: () => void;
}) {
  const stands = grantStands(grant);
  const block = onOffGrantBlock(service, stands);
  const level = grant?.access ?? 'read';
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="flex items-center gap-2">
        <span className="flex-1 text-sm font-medium">{service.name}</span>
        <Badge variant="outline">
          {stands && grant !== null ? onOffGrantLabel(service, grant) : 'Off'}
        </Badge>
        <Switch
          aria-label={`${service.name} for ${agentName}`}
          checked={stands}
          disabled={busy || block?.blocksOn === true}
          onCheckedChange={(on) => (on ? onTurnOn(null) : onTurnOff())}
        />
      </div>
      {service.grant_levels && stands && (
        <div className="mt-2 flex flex-col gap-1">
          <SegmentedControl
            ariaLabel={`${service.name} level for ${agentName}`}
            value={level}
            onChange={(next) => {
              if (!busy && next !== level) onTurnOn(next);
            }}
            options={[
              { value: 'read', label: levelLabel('read') },
              {
                value: 'write',
                label: levelLabel('write'),
                disabled: service.read_only_reason !== null,
              },
            ]}
          />
          {service.read_only_reason !== null && (
            <p className="text-xs text-foreground-muted">{service.read_only_reason}</p>
          )}
          {service.levels_from_vendor && readToolLevels !== null && (
            <ToolLevelsList service={service} level={level} read={readToolLevels} />
          )}
        </div>
      )}
      {grant && (
        <p className="mt-1 text-sm text-foreground-muted">
          {stands ? grant.summary : accountChangedNote(service.name)}
        </p>
      )}
      {block && <p className="mt-1 text-sm text-foreground-muted">{block.reason}</p>}
      <p className="mt-1 text-xs text-foreground-muted">{onOffGrantNote(agentName, service)}</p>
    </div>
  );
}

/**
 * What each level offers, by the vendor's own classifications, shut until opened: it
 * is read from the vendor when first opened, not with the page.
 */
function ToolLevelsList({
  service,
  level,
  read,
}: {
  service: Pick<GrantableService, 'slug' | 'name'>;
  level: 'read' | 'write';
  read: () => Promise<ToolLevels>;
}) {
  const [open, setOpen] = useState(false);
  const levels = useQuery({
    queryKey: ['tool-levels', service.slug],
    queryFn: read,
    enabled: open,
    staleTime: 5 * 60_000,
    retry: false,
  });
  const groups =
    levels.data === undefined
      ? []
      : [
          {
            title: 'Read',
            help: `Tools ${service.name} marks as read-only.`,
            tools: levels.data.read,
            offered: true,
            restricted: false,
          },
          {
            title: 'Read and write adds',
            help: 'All other permitted tools.',
            tools: levels.data.write,
            offered: level === 'write',
            restricted: false,
          },
          {
            title: 'Restricted',
            help: 'Tools blocked by Switch.',
            tools: levels.data.never,
            offered: false,
            restricted: true,
          },
        ].filter((group) => group.tools.length > 0);
  return (
    <div className="mt-1 flex flex-col gap-2">
      <DisclosureRow open={open} title="Available tools" onToggle={() => setOpen(!open)} />
      {open && levels.isPending && (
        <p className="text-xs text-foreground-muted">Reading {service.name}'s tools…</p>
      )}
      {open && levels.isError && (
        <p role="alert" className="text-xs text-destructive">
          {failureText(levels.error, `Could not read ${service.name}'s tools.`)}
        </p>
      )}
      {open &&
        groups.map((group) => (
          <section key={group.title} className="rounded-md border border-border">
            <div className="flex items-baseline gap-2 border-b border-border px-3 py-1.5">
              <span className="flex-1 text-sm font-medium">{group.title}</span>
              <span className="text-xs text-foreground-muted">
                {group.tools.length} {group.tools.length === 1 ? 'tool' : 'tools'}
              </span>
            </div>
            <p className="px-3 pt-1.5 text-xs text-foreground-muted">{group.help}</p>
            <div className="flex flex-wrap gap-1.5 px-3 pt-1.5 pb-2">
              {group.tools.map((tool) => (
                <code
                  key={tool}
                  className={
                    group.restricted
                      ? 'rounded bg-background-tertiary px-1.5 py-0.5 text-xs text-foreground-passive line-through'
                      : group.offered
                        ? 'rounded bg-background-tertiary px-1.5 py-0.5 text-xs'
                        : 'rounded bg-background-tertiary px-1.5 py-0.5 text-xs text-foreground-passive'
                  }
                >
                  {tool}
                </code>
              ))}
            </div>
          </section>
        ))}
      {open && levels.data !== undefined && (
        <p className="text-xs text-foreground-muted">
          Tool classifications follow {service.name}-provided metadata and are refreshed at the
          start of each session. Tools without a read-only designation require write access. Switch
          may restrict certain tools independently.
        </p>
      )}
    </div>
  );
}

export function GrantCard({
  grant,
  github,
  busy,
  onChange,
  removeNote,
  onRemove,
}: {
  grant: ServiceGrant;
  github: GrantGitHub | undefined;
  busy: boolean;
  onChange: (() => void) | null;
  /** What removing it does on the owner's own machine; null in the cloud. */
  removeNote: string | null;
  onRemove: () => void;
}) {
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="flex items-center gap-2">
        <span className="flex-1 text-sm font-medium">{grant.name}</span>
        <Badge variant="outline">
          {!grantStands(grant) ? 'Off' : grant.access === 'write' ? 'Read and push' : 'Read'}
        </Badge>
        {onChange && (
          <Button size="sm" variant="ghost" disabled={busy} onClick={onChange}>
            Change
          </Button>
        )}
        <Button
          size="sm"
          variant="ghost"
          disabled={busy}
          title={removeNote ?? undefined}
          onClick={onRemove}
        >
          Remove
        </Button>
      </div>
      <p className="mt-1 text-sm text-foreground-muted">
        {grantCardNote(grant, onChange !== null)}
      </p>
      {grant.service === 'github' && (
        <p className="mt-1 text-sm">{grantedRepositoryNames(github, grant.resources).join(', ')}</p>
      )}
    </div>
  );
}
