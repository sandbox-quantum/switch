import { failureText } from '@switch-console/switch-client/model/failures';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ArrowRight,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Eye,
  Info,
  Lock,
  Pencil,
  Power,
  PowerOff,
  RefreshCw,
  TriangleAlert,
} from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type {
  DestructiveMode,
  GrantGitHub,
  GrantableService,
  ServiceGrant,
  ToolLevels,
} from '../contracts/service-grants';
import { levelLabel, onOffGrantLabel } from '../model/agent-connections';
import { cn } from '../model/cn';
import {
  accountChangedNote,
  grantCardNote,
  grantStands,
  grantedRepositoryNames,
  onOffGrantBlock,
  onOffGrantNote,
  withheldNotes,
} from '../model/service-grants';
import { Badge } from '../primitives/badge';
import { Button, buttonVariants } from '../primitives/button';
import { SegmentedControl } from '../primitives/segmented-control';
import { Switch } from '../primitives/switch';

const FILTER_THRESHOLD = 15;
const INLINE_NEW_TOOL_LIMIT = 8;
const RECONNECT_ERROR_PATTERN =
  /\breconnect\b|needs a fresh sign-in|sign in again|connector_revoked/i;

export function isReconnectError(error: unknown): boolean {
  if (!error) return false;
  if (
    typeof error === 'object' &&
    'code' in error &&
    (error as { code?: unknown }).code === 'connector_revoked'
  ) {
    return true;
  }
  const raw = error instanceof Error ? error.message : String(error);
  return RECONNECT_ERROR_PATTERN.test(raw) || RECONNECT_ERROR_PATTERN.test(failureText(error, ''));
}

function ReconnectCard({
  serviceName,
  agentName,
  stands,
  onReconnect,
}: {
  serviceName: string;
  agentName: string;
  stands: boolean;
  onReconnect?: () => void;
}) {
  return (
    <div
      role="alert"
      className="rounded-lg border border-border-warning bg-background-warning p-3.5"
    >
      <div className="flex items-start gap-2.5">
        <TriangleAlert className="mt-0.5 size-4 shrink-0 text-foreground-warning" aria-hidden />
        <div className="min-w-0 flex-1 space-y-1">
          <p className="text-sm font-medium text-foreground">Reconnect {serviceName}</p>
          <p className="text-xs text-foreground-muted">
            {stands
              ? `Your ${serviceName} sign-in expired. Reconnect to restore ${agentName}'s access and load tools.`
              : `Your ${serviceName} sign-in expired. Reconnect before turning it on for ${agentName}.`}
          </p>
          {onReconnect && (
            <div className="pt-2">
              <Button size="sm" variant="default" onClick={onReconnect}>
                Reconnect {serviceName}
                <ArrowRight className="size-3.5" aria-hidden />
              </Button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function TierToolDropdown({
  tierLabel,
  tools,
  blockedTools = [],
  triggerSuffix,
  chipClassName,
}: {
  tierLabel: string;
  tools: string[];
  /** Subset of `tools` currently blocked (e.g. newly-added destructive tools awaiting review). */
  blockedTools?: string[];
  /** Optional suffix shown on the collapsed/expanded trigger button, e.g. `(2 blocked)`. */
  triggerSuffix?: string;
  chipClassName?: string;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');

  if (tools.length === 0) return null;

  const trimmed = query.trim().toLowerCase();
  const matches = (tool: string) => !trimmed || tool.toLowerCase().includes(trimmed);
  const hasBlocked = blockedTools.length > 0;
  const blockedSet = hasBlocked ? new Set(blockedTools) : null;
  const visibleBlocked = hasBlocked ? blockedTools.filter(matches) : [];
  const visibleAllowed = hasBlocked
    ? tools.filter((tool) => !blockedSet!.has(tool) && matches(tool))
    : tools.filter(matches);
  const noun = tools.length === 1 ? 'tool' : 'tools';

  return (
    <div className="mt-2 flex flex-col gap-2" onClick={(event) => event.stopPropagation()}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((was) => !was)}
        className="flex w-full items-center justify-between rounded-md border border-border bg-background-1 px-2.5 py-1.5 text-left text-xs font-medium text-foreground-muted transition-colors hover:border-border-1 hover:text-foreground"
      >
        <span>
          {open ? 'Hide' : 'View'} {tools.length} {tierLabel} {noun}
          {triggerSuffix ? ` ${triggerSuffix}` : ''}
        </span>
        {open ? (
          <ChevronDown className="size-3.5 shrink-0" aria-hidden />
        ) : (
          <ChevronRight className="size-3.5 shrink-0" aria-hidden />
        )}
      </button>
      {open && (
        <div className="flex flex-col gap-1.5">
          {tools.length > FILTER_THRESHOLD && (
            <input
              type="search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder={`Filter ${tools.length} ${tierLabel} tools…`}
              aria-label={`Filter ${tierLabel} tools`}
              className="w-full rounded-md border border-border bg-background px-2.5 py-1 text-xs text-foreground placeholder:text-foreground-muted focus:border-border-1 focus:outline-none"
            />
          )}
          {visibleBlocked.length === 0 && visibleAllowed.length === 0 ? (
            <p className="text-xs text-foreground-muted">No matching tools.</p>
          ) : hasBlocked ? (
            <div className="flex flex-col gap-2">
              {visibleBlocked.length > 0 && (
                <div className="flex flex-col gap-1">
                  <span className="text-xs font-medium text-foreground-warning">
                    New — blocked ({visibleBlocked.length})
                  </span>
                  <div className="flex max-h-32 flex-wrap gap-1.5 overflow-y-auto pr-1">
                    {visibleBlocked.map((tool) => (
                      <code
                        key={tool}
                        className="inline-flex items-center gap-1 rounded border border-dashed border-border-warning bg-background-warning px-1.5 py-0.5 text-xs text-foreground-warning"
                      >
                        <Lock className="size-2.5 shrink-0" aria-hidden />
                        {tool}
                      </code>
                    ))}
                  </div>
                </div>
              )}
              {visibleAllowed.length > 0 && (
                <div className="flex flex-col gap-1">
                  <span className="text-xs font-medium text-foreground-muted">
                    Allowed ({visibleAllowed.length})
                  </span>
                  <div className="flex max-h-40 flex-wrap gap-1.5 overflow-y-auto pr-1">
                    {visibleAllowed.map((tool) => (
                      <code
                        key={tool}
                        className={cn(
                          'rounded bg-background-tertiary px-1.5 py-0.5 text-xs',
                          chipClassName
                        )}
                      >
                        {tool}
                      </code>
                    ))}
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="flex max-h-40 flex-wrap gap-1.5 overflow-y-auto pr-1">
              {visibleAllowed.map((tool) => (
                <code
                  key={tool}
                  className={cn(
                    'rounded bg-background-tertiary px-1.5 py-0.5 text-xs',
                    chipClassName
                  )}
                >
                  {tool}
                </code>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function accessSummary({
  stands,
  needsReconnect,
  grantLevels,
  level,
  destructiveMode,
  readCount,
  allowedDestructiveCount,
  newBlockedDestructiveCount,
}: {
  stands: boolean;
  needsReconnect: boolean;
  grantLevels: boolean;
  level: 'read' | 'write';
  destructiveMode: DestructiveMode;
  readCount: number | null;
  allowedDestructiveCount: number;
  newBlockedDestructiveCount: number;
}): string {
  if (needsReconnect) return 'Reconnect needed';
  if (!stands) return 'Off for this agent';
  if (!grantLevels) return 'On for this agent';
  if (level === 'read') {
    return readCount !== null
      ? `Read only · ${readCount} ${readCount === 1 ? 'tool' : 'tools'}`
      : 'Read only';
  }
  if (destructiveMode === 'off') return 'Read & Write · Destructive off';
  if (newBlockedDestructiveCount > 0) {
    return `Read, Write & ${allowedDestructiveCount} destructive (${newBlockedDestructiveCount} new blocked)`;
  }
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
  onReconnect,
  onReconnectNeeded,
  reconnectRequired = false,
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
  /** Saves the destructive setting (`off` | `allow` + confirmed tool names). */
  onSetDestructive?: (mode: DestructiveMode, allowedTools: string[]) => void;
  /** Opens this connector's page so the owner can reconnect it. */
  onReconnect?: () => void;
  /** Called once when a live call reveals the sign-in needs reconnecting (for hosts not backed by React Query). */
  onReconnectNeeded?: () => void;
  /** True when a grant mutation (e.g. turning the connector on) just failed because the sign-in expired. */
  reconnectRequired?: boolean;
}) {
  const queryClient = useQueryClient();
  const stands = grantStands(grant);
  const block = onOffGrantBlock(service, stands);
  const level = grant?.access ?? 'read';
  const writeActive = stands && level === 'write';
  const destructiveMode: DestructiveMode = grant?.destructive_mode ?? 'off';
  const writeBlockedReason =
    service.read_only_reason ??
    (service.consent === 'read'
      ? `Connected as Read only. Reconnect ${service.name} with Read and write to enable Write.`
      : null);
  const [confirmingAllow, setConfirmingAllow] = useState(false);
  const [reviewingNew, setReviewingNew] = useState(false);
  const [showRestricted, setShowRestricted] = useState(false);

  const isTieredLadder = service.grant_levels && service.levels_from_vendor;

  const toolsQuery = useQuery({
    queryKey: ['tool-levels', service.slug, service.consent ?? 'none', service.status],
    queryFn: readToolLevels ?? (async () => ({ read: [], write: [], destructive: [], never: [] })),
    enabled:
      stands &&
      isTieredLadder &&
      readToolLevels !== null &&
      !reconnectRequired &&
      service.status !== 'needs_reauthorization',
    staleTime: 5 * 60_000,
    retry: false,
  });

  const liveReconnectError =
    reconnectRequired || (toolsQuery.isError && isReconnectError(toolsQuery.error));
  const needsReconnect = service.status === 'needs_reauthorization' || liveReconnectError;
  const showBlock =
    block !== null &&
    (!needsReconnect || service.unavailable_reason !== null || service.workspace_enabled === false);

  const onReconnectNeededRef = useRef(onReconnectNeeded);
  useEffect(() => {
    onReconnectNeededRef.current = onReconnectNeeded;
  });

  useEffect(() => {
    if (liveReconnectError && service.status !== 'needs_reauthorization') {
      void queryClient.invalidateQueries({ queryKey: ['service-connections'] });
      void queryClient.invalidateQueries({ queryKey: ['workspace-service-connections'] });
      onReconnectNeededRef.current?.();
    }
  }, [liveReconnectError, queryClient, service.status]);

  const readTools = toolsQuery.data?.read ?? [];
  const writeTools = toolsQuery.data?.write ?? [];
  const destructiveTools = toolsQuery.data?.destructive ?? [];
  const neverTools = toolsQuery.data?.never ?? [];
  const toolsLoaded = toolsQuery.data !== undefined;
  const noDestructiveTools =
    toolsLoaded && destructiveTools.length === 0 && destructiveMode === 'off';
  const allowedDestructiveSet = new Set(grant?.allowed_destructive_tools ?? []);
  const allowedDestructiveTools = destructiveTools.filter((tool) =>
    allowedDestructiveSet.has(tool)
  );
  const newBlockedDestructiveTools =
    writeActive && destructiveMode === 'allow' && toolsLoaded
      ? destructiveTools.filter((tool) => !allowedDestructiveSet.has(tool))
      : [];
  const confirmedDestructiveCount = toolsLoaded
    ? allowedDestructiveTools.length
    : (grant?.allowed_destructive_tools ?? []).length;

  const summary = accessSummary({
    stands,
    needsReconnect,
    grantLevels: service.grant_levels,
    level,
    destructiveMode,
    readCount: toolsLoaded ? readTools.length : null,
    allowedDestructiveCount: confirmedDestructiveCount,
    newBlockedDestructiveCount: newBlockedDestructiveTools.length,
  });

  if (!isTieredLadder) {
    return (
      <div className={cn(!hideTitle && 'rounded-lg border border-border p-3')}>
        <div className="flex items-center gap-2">
          {hideTitle ? (
            <span
              className={cn(
                'flex flex-1 items-center gap-1.5 text-sm',
                needsReconnect ? 'font-medium text-foreground-warning' : 'text-foreground-muted'
              )}
            >
              {needsReconnect ? (
                <TriangleAlert className="size-3.5 text-foreground-warning" aria-hidden />
              ) : stands ? (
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
                {needsReconnect ? (
                  <TriangleAlert className="size-3 text-foreground-warning" aria-hidden />
                ) : stands ? (
                  <Power className="size-3 text-foreground-success" aria-hidden />
                ) : (
                  <PowerOff className="size-3 text-foreground-muted" aria-hidden />
                )}
                {needsReconnect
                  ? 'Reconnect needed'
                  : !stands || grant === null
                    ? 'Off'
                    : onOffGrantLabel(service, grant)}
              </Badge>
            </>
          )}
          <Switch
            aria-label={`${service.name} for ${agentName}`}
            checked={stands}
            disabled={busy || block?.blocksOn === true || (!stands && needsReconnect)}
            onCheckedChange={(on) => (on ? onTurnOn(null) : onTurnOff())}
          />
        </div>
        {needsReconnect ? (
          <div className="mt-2.5">
            <ReconnectCard
              serviceName={service.name}
              agentName={agentName}
              stands={stands}
              onReconnect={onReconnect}
            />
          </div>
        ) : (
          <>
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
                      disabled: writeBlockedReason !== null,
                    },
                  ]}
                />
                {writeBlockedReason !== null && (
                  <p className="text-xs text-foreground-muted">{writeBlockedReason}</p>
                )}
              </div>
            )}
            {grant && (
              <p className="mt-2 text-sm text-foreground-muted">
                {stands ? grant.summary : accountChangedNote(service.name)}
              </p>
            )}
          </>
        )}
        {showBlock && <p className="mt-1.5 text-sm text-foreground-muted">{block.reason}</p>}
        {!needsReconnect && (
          <p className="mt-1.5 text-xs text-foreground-muted">
            {onOffGrantNote(agentName, service)}
          </p>
        )}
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
          <div
            className={cn(
              'flex items-center gap-1.5 text-xs',
              needsReconnect ? 'font-medium text-foreground-warning' : 'text-foreground-muted'
            )}
          >
            {needsReconnect ? (
              <TriangleAlert className="size-3.5 shrink-0 text-foreground-warning" aria-hidden />
            ) : stands ? (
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
          disabled={busy || block?.blocksOn === true || (!stands && needsReconnect)}
          onCheckedChange={(on) => {
            setConfirmingAllow(false);
            setReviewingNew(false);
            if (on) onTurnOn(null);
            else onTurnOff();
          }}
        />
      </div>

      {needsReconnect ? (
        <ReconnectCard
          serviceName={service.name}
          agentName={agentName}
          stands={stands}
          onReconnect={onReconnect}
        />
      ) : !stands ? (
        <div className="rounded-lg border border-dashed border-border bg-background-1 px-3 py-4 text-center text-xs text-foreground-muted">
          Turn {service.name} on above to choose Read, Write, and Destructive permissions for{' '}
          {agentName}.
        </div>
      ) : (
        <div className="flex flex-col gap-2.5">
          {toolsQuery.isError && (
            <div
              role="alert"
              className="flex flex-col gap-2 rounded-lg border border-border-destructive bg-background-destructive/40 p-3"
            >
              <p className="text-xs text-foreground-destructive">
                {failureText(toolsQuery.error, `Could not load ${service.name}'s tools.`)}
              </p>
              <div className="flex flex-wrap items-center gap-2">
                <Button size="sm" variant="outline" onClick={() => void toolsQuery.refetch()}>
                  <RefreshCw className="size-3" aria-hidden />
                  Try again
                </Button>
                {onReconnect && (
                  <Button size="sm" variant="ghost" onClick={onReconnect}>
                    Open {service.name}
                    <ArrowRight className="size-3" aria-hidden />
                  </Button>
                )}
              </div>
            </div>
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
              View and search without making changes.
            </p>
            {toolsQuery.isPending && readToolLevels !== null ? (
              <p className="mt-2 text-xs text-foreground-muted">Reading {service.name}'s tools…</p>
            ) : (
              <TierToolDropdown tierLabel="read" tools={readTools} />
            )}
          </section>

          {/* Tier 2: Write (Variant 2 — clean neutral card, amber accent on icon only) */}
          <section
            onClick={() => {
              if (!writeActive && !busy && writeBlockedReason === null) {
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
                writeBlockedReason === null &&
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
                  disabled={busy || writeBlockedReason !== null}
                  onCheckedChange={(enabled) => {
                    setConfirmingAllow(false);
                    setReviewingNew(false);
                    onTurnOn(enabled ? 'write' : 'read');
                  }}
                />
              </div>
            </div>
            <p className="mt-1.5 text-xs text-foreground-muted">
              {writeBlockedReason !== null
                ? writeBlockedReason
                : writeActive
                  ? 'Create and update items.'
                  : 'Off — turn on to create and update items.'}
            </p>
            <TierToolDropdown
              tierLabel="write"
              tools={writeTools}
              chipClassName={!writeActive ? 'text-foreground-passive' : undefined}
            />
          </section>

          {/* Tier 3: Destructive (Variant 2 — neutral card, red icon & Allow border/actions only) */}
          {onSetDestructive && (
            <section
              className={cn(
                'rounded-lg border p-3 transition-all',
                !writeActive
                  ? 'border-dashed border-border bg-background-1 opacity-45'
                  : destructiveMode === 'allow' || confirmingAllow
                    ? 'border-destructive/40 bg-background'
                    : 'border-dashed border-border bg-background-1 opacity-75'
              )}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <span
                    className={cn(
                      'inline-flex size-6 items-center justify-center rounded-md',
                      writeActive && (destructiveMode === 'allow' || confirmingAllow)
                        ? 'bg-destructive/12 text-destructive'
                        : 'bg-background-tertiary text-foreground-muted'
                    )}
                  >
                    <TriangleAlert className="size-3.5" aria-hidden />
                  </span>
                  <span className="text-sm font-medium">Destructive</span>
                  {toolsLoaded && destructiveTools.length > 0 && (
                    <span className="text-xs text-foreground-muted">
                      +{destructiveTools.length} {destructiveTools.length === 1 ? 'tool' : 'tools'}
                    </span>
                  )}
                  {newBlockedDestructiveTools.length > 0 && (
                    <Badge
                      variant="outline"
                      className="border-border-warning bg-background-warning text-foreground-warning"
                    >
                      {newBlockedDestructiveTools.length} new blocked
                    </Badge>
                  )}
                </div>
                <div onClick={(event) => event.stopPropagation()}>
                  <Switch
                    aria-label={`Destructive access for ${service.name}`}
                    checked={writeActive && (destructiveMode === 'allow' || confirmingAllow)}
                    disabled={!writeActive || busy || noDestructiveTools}
                    onCheckedChange={(enabled) => {
                      if (!writeActive || busy || noDestructiveTools) return;
                      if (enabled) {
                        setReviewingNew(false);
                        setConfirmingAllow(true);
                        return;
                      }
                      setConfirmingAllow(false);
                      setReviewingNew(false);
                      if (destructiveMode === 'allow') {
                        onSetDestructive('off', []);
                      }
                    }}
                  />
                </div>
              </div>
              {writeActive && confirmingAllow ? (
                <div
                  role="alertdialog"
                  aria-label={`Confirm allowing destructive ${service.name} tools`}
                  className="mt-2.5 flex flex-col gap-2.5 rounded-md border border-border-destructive bg-background-destructive/40 p-2.5"
                >
                  {toolsQuery.isPending ? (
                    <p className="text-xs text-foreground-muted">
                      Reading {service.name}'s destructive tools…
                    </p>
                  ) : toolsQuery.isError ? (
                    <p className="text-xs text-foreground-destructive">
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
                    <div className="space-y-1">
                      <p className="text-xs font-medium text-foreground-destructive">
                        Allow {destructiveTools.length} destructive{' '}
                        {destructiveTools.length === 1 ? 'tool' : 'tools'}?
                      </p>
                      <p className="text-xs text-foreground-muted">
                        {agentName} can run the current destructive tools below. Any added later
                        stay blocked.
                      </p>
                    </div>
                  )}
                  <div className="flex items-center justify-end gap-2">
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
                      className="font-medium"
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
              ) : (
                <p className="mt-1.5 text-xs text-foreground-muted">
                  {!writeActive
                    ? 'Requires Write above.'
                    : noDestructiveTools
                      ? 'No destructive tools reported.'
                      : destructiveMode === 'off'
                        ? 'Off — turn on to allow deletes and irreversible changes.'
                        : newBlockedDestructiveTools.length > 0
                          ? `Allowed for ${confirmedDestructiveCount} confirmed ${confirmedDestructiveCount === 1 ? 'tool' : 'tools'}. ${newBlockedDestructiveTools.length} new ${newBlockedDestructiveTools.length === 1 ? 'tool stays' : 'tools stay'} blocked.`
                          : `Allowed for ${confirmedDestructiveCount} confirmed ${confirmedDestructiveCount === 1 ? 'tool' : 'tools'}. New ones stay blocked.`}
                </p>
              )}
              {writeActive &&
                !confirmingAllow &&
                newBlockedDestructiveTools.length > 0 &&
                (reviewingNew ? (
                  <div
                    role="alertdialog"
                    aria-label={`Confirm allowing new destructive ${service.name} tools`}
                    className="mt-2.5 flex flex-col gap-2.5 rounded-md border border-border-destructive bg-background-destructive/40 p-2.5"
                  >
                    <div className="space-y-1">
                      <p className="text-xs font-medium text-foreground-destructive">
                        Allow {newBlockedDestructiveTools.length} new destructive{' '}
                        {newBlockedDestructiveTools.length === 1 ? 'tool' : 'tools'}?
                      </p>
                      <p className="text-xs text-foreground-muted">
                        Added by {service.name} since you last confirmed.
                        {newBlockedDestructiveTools.length > INLINE_NEW_TOOL_LIMIT
                          ? ' Inspect the full list in the dropdown below.'
                          : ''}
                      </p>
                    </div>
                    {newBlockedDestructiveTools.length <= INLINE_NEW_TOOL_LIMIT && (
                      <div className="flex max-h-28 flex-wrap gap-1.5 overflow-y-auto pr-1">
                        {newBlockedDestructiveTools.map((tool) => (
                          <code
                            key={tool}
                            className="rounded border border-dashed border-border-warning bg-background-warning px-1.5 py-0.5 text-xs text-foreground-warning"
                          >
                            {tool}
                          </code>
                        ))}
                      </div>
                    )}
                    <div className="flex items-center justify-end gap-2">
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={busy}
                        onClick={() => setReviewingNew(false)}
                      >
                        Keep blocked
                      </Button>
                      <Button
                        size="sm"
                        variant="destructive"
                        className="font-medium"
                        disabled={busy}
                        onClick={() => {
                          setReviewingNew(false);
                          onSetDestructive('allow', destructiveTools);
                        }}
                      >
                        Allow {newBlockedDestructiveTools.length} new
                      </Button>
                    </div>
                  </div>
                ) : (
                  <div className="mt-2.5 flex items-center justify-between gap-2.5 rounded-md border border-border-warning bg-background-warning px-2.5 py-2">
                    <p className="text-xs text-foreground">
                      <span className="font-medium text-foreground-warning">
                        {newBlockedDestructiveTools.length} new
                      </span>{' '}
                      added by {service.name} — blocked until allowed.
                    </p>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy}
                      onClick={() => setReviewingNew(true)}
                    >
                      Review
                    </Button>
                  </div>
                ))}
              <TierToolDropdown
                tierLabel="destructive"
                tools={destructiveTools}
                blockedTools={newBlockedDestructiveTools}
                triggerSuffix={
                  newBlockedDestructiveTools.length > 0
                    ? `(${newBlockedDestructiveTools.length} blocked)`
                    : undefined
                }
                chipClassName={
                  !writeActive || (destructiveMode === 'off' && !confirmingAllow)
                    ? 'text-foreground-passive'
                    : 'bg-destructive/10 text-destructive'
                }
              />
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

      {grant && !stands && !needsReconnect && (
        <p className="text-xs text-foreground-muted">{accountChangedNote(service.name)}</p>
      )}
      {showBlock && <p className="text-xs text-foreground-muted">{block.reason}</p>}
      {!needsReconnect && (
        <p className="text-xs text-foreground-muted">{onOffGrantNote(agentName, service)}</p>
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
      {grantStands(grant) && <WithheldNotes grant={grant} />}
    </div>
  );
}

/** What the grant's agent goes without for now, each with the page on GitHub where that changes. */
function WithheldNotes({ grant }: { grant: ServiceGrant }) {
  const notes = withheldNotes(grant);
  if (notes.length === 0) return null;
  return (
    <ul className="mt-2 space-y-2">
      {notes.map((note) => (
        <li
          key={note.text}
          className="bg-muted/40 flex items-start gap-2 rounded-md p-2 text-xs text-foreground-muted"
        >
          <Info aria-hidden className="mt-0.5 size-3.5 shrink-0" />
          <span className="min-w-0 flex-1">{note.text}</span>
          {note.link && (
            <a
              className={cn(buttonVariants({ variant: 'outline', size: 'sm' }), 'shrink-0')}
              href={note.link.url}
              target="_blank"
              rel="noopener noreferrer"
            >
              {note.link.label}
              <ExternalLink aria-hidden className="size-3.5" />
            </a>
          )}
        </li>
      ))}
    </ul>
  );
}
