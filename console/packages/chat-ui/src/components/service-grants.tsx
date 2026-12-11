import { useQuery } from '@tanstack/react-query';
import {
  Ban,
  ChevronDown,
  ChevronRight,
  Eye,
  Hand,
  Lock,
  Pencil,
  Power,
  PowerOff,
  TriangleAlert,
} from 'lucide-react';
import { useState } from 'react';
import type {
  DestructiveMode,
  GrantGitHub,
  GrantableService,
  ServiceGrant,
  ToolLevels,
} from '../contracts/service-grants';
import { levelLabel } from '../model/agent-connections';
import { cn } from '../model/cn';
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
import { SegmentedControl } from '../primitives/segmented-control';
import { Switch } from '../primitives/switch';

function accessSummary({
  stands,
  grantLevels,
  level,
  destructiveMode,
  readCount,
  allowedDestructiveCount,
}: {
  stands: boolean;
  grantLevels: boolean;
  level: 'read' | 'write';
  destructiveMode: DestructiveMode;
  readCount: number | null;
  allowedDestructiveCount: number;
}): string {
  if (!stands) return 'Off for this agent';
  if (!grantLevels) return 'On for this agent';
  if (level === 'read') {
    return readCount !== null
      ? `Read only · ${readCount} ${readCount === 1 ? 'tool' : 'tools'}`
      : 'Read only';
  }
  if (destructiveMode === 'off') return 'Read & Write · Destructive off';
  if (destructiveMode === 'ask') return 'Read & Write · Destructive asks';
  return `Read, Write & ${allowedDestructiveCount} destructive allowed`;
}

/**
 * A service whose agents use the owner's own token: the grant is on or off,
 * at the connection's level, and says what that means. For connectors whose
 * tools are classified into Read / Write / Destructive tiers, renders a single
 * stacked permission ladder where each control lives directly with its tools
 * and inactive tiers stay dimmed.
 */
export function OnOffGrant({
  service,
  grant,
  agentName,
  busy,
  hideTitle = false,
  onTurnOn,
  onTurnOff,
  onSetDestructive,
  readToolLevels,
}: {
  service: GrantableService;
  grant: ServiceGrant | null;
  agentName: string;
  busy: boolean;
  /** True inside ConnectionDrawer, where the drawer header already shows the service name. */
  hideTitle?: boolean;
  /** Reads what each level offers; null where the app cannot ask. */
  readToolLevels: (() => Promise<ToolLevels>) | null;
  /** `access` is null to turn it on at the server's default: Read where it has levels. */
  onTurnOn: (access: 'read' | 'write' | null) => void;
  onTurnOff: () => void;
  /** Saves the destructive setting (`off` | `ask` | `allow` + confirmed tool names). */
  onSetDestructive?: (mode: DestructiveMode, allowedTools: string[]) => void;
}) {
  const stands = grantStands(grant);
  const block = onOffGrantBlock(service, stands);
  const level = grant?.access ?? 'read';
  const writeActive = stands && level === 'write';
  const destructiveMode: DestructiveMode = grant?.destructive_mode ?? 'ask';
  const [confirmingAllow, setConfirmingAllow] = useState(false);
  const [showRestricted, setShowRestricted] = useState(false);

  const isTieredLadder = service.grant_levels && service.levels_from_vendor;

  const toolsQuery = useQuery({
    queryKey: ['tool-levels', service.slug],
    queryFn: readToolLevels ?? (async () => ({ read: [], write: [], destructive: [], never: [] })),
    enabled: stands && isTieredLadder && readToolLevels !== null,
    staleTime: 5 * 60_000,
    retry: false,
  });

  const readTools = toolsQuery.data?.read ?? [];
  const writeTools = toolsQuery.data?.write ?? [];
  const destructiveTools = toolsQuery.data?.destructive ?? [];
  const neverTools = toolsQuery.data?.never ?? [];
  const toolsLoaded = toolsQuery.data !== undefined;

  const summary = accessSummary({
    stands,
    grantLevels: service.grant_levels,
    level,
    destructiveMode,
    readCount: toolsLoaded ? readTools.length : null,
    allowedDestructiveCount: (grant?.allowed_destructive_tools ?? []).length,
  });

  if (!isTieredLadder) {
    return (
      <div className={cn(!hideTitle && 'rounded-lg border border-border p-3')}>
        <div className="flex items-center gap-2">
          {hideTitle ? (
            <span className="flex flex-1 items-center gap-1.5 text-sm text-foreground-muted">
              {stands ? (
                <Power className="size-3.5 text-foreground-success" aria-hidden />
              ) : (
                <PowerOff className="size-3.5 text-foreground-muted" aria-hidden />
              )}
              {summary}
            </span>
          ) : (
            <>
              <span className="flex-1 text-sm font-medium">{service.name}</span>
              <Badge variant="outline" className="gap-1">
                {stands ? (
                  <Power className="size-3 text-foreground-success" aria-hidden />
                ) : (
                  <PowerOff className="size-3 text-foreground-muted" aria-hidden />
                )}
                {!stands ? 'Off' : service.grant_levels ? levelLabel(level) : 'On'}
              </Badge>
            </>
          )}
          <Switch
            aria-label={`${service.name} for ${agentName}`}
            checked={stands}
            disabled={busy || block?.blocksOn === true}
            onCheckedChange={(on) => (on ? onTurnOn(null) : onTurnOff())}
          />
        </div>
        {service.grant_levels && stands && (
          <div className="mt-2.5 flex flex-col gap-1.5">
            <SegmentedControl
              ariaLabel={`${service.name} level for ${agentName}`}
              value={level}
              onChange={(next) => {
                if (!busy && next !== level) onTurnOn(next);
              }}
              options={[
                { value: 'read', label: levelLabel('read'), icon: Eye },
                {
                  value: 'write',
                  label: levelLabel('write'),
                  icon: Pencil,
                  disabled: service.read_only_reason !== null,
                },
              ]}
            />
            {service.read_only_reason !== null && (
              <p className="text-xs text-foreground-muted">{service.read_only_reason}</p>
            )}
          </div>
        )}
        {grant && (
          <p className="mt-2 text-sm text-foreground-muted">
            {stands ? grant.summary : accountChangedNote(service.name)}
          </p>
        )}
        {block && <p className="mt-1.5 text-sm text-foreground-muted">{block.reason}</p>}
        <p className="mt-1.5 text-xs text-foreground-muted">{onOffGrantNote(agentName, service)}</p>
      </div>
    );
  }

  return (
    <div
      className={cn('flex flex-col gap-2.5', !hideTitle && 'rounded-lg border border-border p-3')}
    >
      {/* Single master bar: live status summary + master On/Off switch */}
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0 flex-1">
          {!hideTitle && <div className="text-sm font-medium">{service.name}</div>}
          <div className="flex items-center gap-1.5 text-xs text-foreground-muted">
            {stands ? (
              <Power className="size-3.5 shrink-0 text-foreground" aria-hidden />
            ) : (
              <PowerOff className="size-3.5 shrink-0 text-foreground-muted" aria-hidden />
            )}
            <span className="truncate">{summary}</span>
          </div>
        </div>
        <Switch
          aria-label={`${service.name} for ${agentName}`}
          checked={stands}
          disabled={busy || block?.blocksOn === true}
          onCheckedChange={(on) => {
            setConfirmingAllow(false);
            if (on) onTurnOn(null);
            else onTurnOff();
          }}
        />
      </div>

      {!stands ? (
        <div className="rounded-lg border border-dashed border-border bg-background-1 px-3 py-4 text-center text-xs text-foreground-muted">
          Turn {service.name} on above to choose Read, Write, and Destructive permissions for{' '}
          {agentName}.
        </div>
      ) : (
        <div className="flex flex-col gap-2.5">
          {toolsQuery.isError && (
            <p role="alert" className="text-xs text-destructive">
              {failureText(toolsQuery.error, `Could not read ${service.name}'s tools.`)}
            </p>
          )}

          {/* Tier 1: Read (Variant 2 — clean neutral monochrome card, no box fill) */}
          <section className="rounded-lg border border-border bg-background p-3">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span className="inline-flex size-6 items-center justify-center rounded-md bg-background-tertiary text-foreground">
                  <Eye className="size-3.5" aria-hidden />
                </span>
                <span className="text-sm font-medium">Read</span>
                {toolsLoaded && (
                  <span className="text-xs text-foreground-muted">
                    {readTools.length} {readTools.length === 1 ? 'tool' : 'tools'}
                  </span>
                )}
              </div>
              <Badge variant="outline">Included</Badge>
            </div>
            <p className="mt-1.5 text-xs text-foreground-muted">
              Tools {service.name} marks as read-only.
            </p>
            {toolsQuery.isPending && readToolLevels !== null ? (
              <p className="mt-2 text-xs text-foreground-muted">Reading {service.name}'s tools…</p>
            ) : readTools.length > 0 ? (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {readTools.map((tool) => (
                  <code key={tool} className="rounded bg-background-tertiary px-1.5 py-0.5 text-xs">
                    {tool}
                  </code>
                ))}
              </div>
            ) : null}
          </section>

          {/* Tier 2: Write (Variant 2 — clean neutral card, amber accent on icon only) */}
          <section
            onClick={() => {
              if (!writeActive && !busy && service.read_only_reason === null) {
                setConfirmingAllow(false);
                onTurnOn('write');
              }
            }}
            className={cn(
              'rounded-lg border p-3 transition-all',
              writeActive
                ? 'border-border bg-background'
                : 'border-dashed border-border bg-background-1 opacity-60',
              !writeActive &&
                !busy &&
                service.read_only_reason === null &&
                'cursor-pointer hover:opacity-80'
            )}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span
                  className={cn(
                    'inline-flex size-6 items-center justify-center rounded-md',
                    writeActive
                      ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                      : 'bg-background-tertiary text-foreground-muted'
                  )}
                >
                  <Pencil className="size-3.5" aria-hidden />
                </span>
                <span className="text-sm font-medium">Write</span>
                {toolsLoaded && writeTools.length > 0 && (
                  <span className="text-xs text-foreground-muted">
                    +{writeTools.length} {writeTools.length === 1 ? 'tool' : 'tools'}
                  </span>
                )}
              </div>
              <div onClick={(event) => event.stopPropagation()}>
                <Switch
                  aria-label={`Write access for ${service.name}`}
                  checked={writeActive}
                  disabled={busy || service.read_only_reason !== null}
                  onCheckedChange={(enabled) => {
                    setConfirmingAllow(false);
                    onTurnOn(enabled ? 'write' : 'read');
                  }}
                />
              </div>
            </div>
            <p className="mt-1.5 text-xs text-foreground-muted">
              {service.read_only_reason !== null
                ? service.read_only_reason
                : writeActive
                  ? 'Reversible creates and updates (unlabeled tools default here).'
                  : 'Turn on Write to unlock creating and updating records.'}
            </p>
            {writeTools.length > 0 && (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {writeTools.map((tool) => (
                  <code
                    key={tool}
                    className={cn(
                      'rounded bg-background-tertiary px-1.5 py-0.5 text-xs',
                      !writeActive && 'text-foreground-passive'
                    )}
                  >
                    {tool}
                  </code>
                ))}
              </div>
            )}
          </section>

          {/* Tier 3: Destructive (Variant 2 — neutral card, red icon & Allow border/actions only) */}
          {onSetDestructive && (
            <section
              className={cn(
                'rounded-lg border p-3 transition-all',
                !writeActive
                  ? 'border-dashed border-border bg-background-1 opacity-45'
                  : destructiveMode === 'allow'
                    ? 'border-destructive/40 bg-background'
                    : 'border-border bg-background'
              )}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span
                    className={cn(
                      'inline-flex size-6 items-center justify-center rounded-md',
                      writeActive && destructiveMode !== 'off'
                        ? 'bg-destructive/12 text-destructive'
                        : 'bg-background-tertiary text-foreground-muted'
                    )}
                  >
                    <TriangleAlert className="size-3.5" aria-hidden />
                  </span>
                  <span className="text-sm font-medium">Destructive</span>
                  {toolsLoaded && destructiveTools.length > 0 && (
                    <span className="text-xs text-foreground-muted">
                      +{destructiveTools.length}
                    </span>
                  )}
                </div>
                <SegmentedControl
                  ariaLabel={`${service.name} destructive setting for ${agentName}`}
                  value={destructiveMode}
                  onChange={(next) => {
                    if (!writeActive || busy || next === destructiveMode) return;
                    if (next === 'allow') {
                      setConfirmingAllow(true);
                      return;
                    }
                    setConfirmingAllow(false);
                    onSetDestructive(next, []);
                  }}
                  options={[
                    { value: 'off', label: 'Off', icon: Ban, disabled: !writeActive },
                    { value: 'ask', label: 'Ask me', icon: Hand, disabled: !writeActive },
                    {
                      value: 'allow',
                      label: 'Allow',
                      icon: TriangleAlert,
                      disabled: !writeActive,
                    },
                  ]}
                />
              </div>
              <p className="mt-1.5 text-xs text-foreground-muted">
                {!writeActive
                  ? 'Requires Write access above.'
                  : destructiveMode === 'off'
                    ? 'Hidden and refused by the session host.'
                    : destructiveMode === 'ask'
                      ? 'Default: asks you before running any destructive tool below.'
                      : `Confirmed for ${(grant?.allowed_destructive_tools ?? []).length} destructive tool(s); any newly added destructive tool still asks.`}
              </p>
              {destructiveTools.length > 0 && (
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {destructiveTools.map((tool) => (
                    <code
                      key={tool}
                      className={cn(
                        'rounded px-1.5 py-0.5 text-xs',
                        !writeActive || destructiveMode === 'off'
                          ? 'bg-background-tertiary text-foreground-passive'
                          : destructiveMode === 'allow'
                            ? 'bg-destructive/10 text-destructive'
                            : 'bg-background-tertiary'
                      )}
                    >
                      {tool}
                    </code>
                  ))}
                </div>
              )}

              {writeActive && confirmingAllow && (
                <div
                  role="alertdialog"
                  aria-label={`Confirm allowing destructive ${service.name} tools`}
                  className="mt-2.5 flex flex-col gap-2 rounded-md border border-destructive/40 bg-background p-2.5"
                >
                  <p className="text-xs font-medium text-destructive">
                    Allow destructive {service.name} tools without asking?
                  </p>
                  {toolsQuery.isPending ? (
                    <p className="text-xs text-foreground-muted">
                      Reading {service.name}'s destructive tools…
                    </p>
                  ) : toolsQuery.isError ? (
                    <p className="text-xs text-destructive">
                      {failureText(
                        toolsQuery.error,
                        `Could not read ${service.name}'s tools to confirm.`
                      )}
                    </p>
                  ) : destructiveTools.length === 0 ? (
                    <p className="text-xs text-foreground-muted">
                      {service.name} currently reports no destructive tools to allow.
                    </p>
                  ) : (
                    <>
                      <p className="text-xs text-foreground-muted">
                        {agentName} will be allowed to run these exact tools without asking. Any
                        newly added destructive tools will still require confirmation.
                      </p>
                      <div className="flex flex-wrap gap-1.5">
                        {destructiveTools.map((tool) => (
                          <code
                            key={tool}
                            className="rounded bg-destructive/10 px-1.5 py-0.5 text-xs text-destructive"
                          >
                            {tool}
                          </code>
                        ))}
                      </div>
                    </>
                  )}
                  <div className="flex justify-end gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy}
                      onClick={() => setConfirmingAllow(false)}
                    >
                      Cancel
                    </Button>
                    <Button
                      size="sm"
                      variant="destructive"
                      disabled={busy || destructiveTools.length === 0}
                      onClick={() => {
                        setConfirmingAllow(false);
                        onSetDestructive('allow', destructiveTools);
                      }}
                    >
                      Allow {destructiveTools.length}{' '}
                      {destructiveTools.length === 1 ? 'tool' : 'tools'}
                    </Button>
                  </div>
                </div>
              )}
            </section>
          )}

          {/* Compact collapsed footer for Switch-restricted (`never`) tools */}
          {neverTools.length > 0 && (
            <div className="border-t border-border pt-2">
              <button
                type="button"
                aria-expanded={showRestricted}
                onClick={() => setShowRestricted((open) => !open)}
                className="inline-flex items-center gap-1.5 text-xs text-foreground-muted hover:text-foreground"
              >
                <Lock className="size-3.5" aria-hidden />
                <span>
                  {neverTools.length} restricted {neverTools.length === 1 ? 'tool' : 'tools'} always
                  blocked by Switch
                </span>
                {showRestricted ? (
                  <ChevronDown className="size-3.5" aria-hidden />
                ) : (
                  <ChevronRight className="size-3.5" aria-hidden />
                )}
              </button>
              {showRestricted && (
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {neverTools.map((tool) => (
                    <code
                      key={tool}
                      className="rounded bg-background-tertiary px-1.5 py-0.5 text-xs text-foreground-passive line-through"
                    >
                      {tool}
                    </code>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {grant && !stands && (
        <p className="text-xs text-foreground-muted">{accountChangedNote(service.name)}</p>
      )}
      {block && <p className="text-xs text-foreground-muted">{block.reason}</p>}
      <p className="text-xs text-foreground-muted">{onOffGrantNote(agentName, service)}</p>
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
