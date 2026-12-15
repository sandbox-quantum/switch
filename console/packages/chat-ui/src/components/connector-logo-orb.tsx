import { ChevronDown, ChevronUp, ExternalLink, Lock, Plug, Trash2, X } from 'lucide-react';
import { type ReactNode, useEffect, useMemo, useRef, useState } from 'react';
import type {
  ConnectorStatusView,
  ConnectorTier,
  WorkflowConnectorResourceItem,
  WorkflowConnectorResourcesView,
} from '../model/workflow-types';

const TIERS: { id: ConnectorTier; label: string }[] = [
  { id: 'off', label: 'Off' },
  { id: 'read', label: 'Read' },
  { id: 'write', label: 'Write' },
  { id: 'destructive', label: 'Destructive' },
];

export interface ConnectorLogoOrbProps {
  service: string;
  label?: string;
  tier: ConnectorTier;
  scope?: string | null;
  status?: ConnectorStatusView;
  isSandbox?: boolean;
  disabled?: boolean;
  trigger?: 'orb' | 'pill';
  pillLabel?: string;
  align?: 'left' | 'right';
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  /** Optional renderer for the real vendor logo mark (e.g. Gateway's BrandTile). */
  renderLogo?: (service: string, size: number) => ReactNode;
  onChangeTier?: (tier: ConnectorTier) => void;
  onChangeScope?: (scope: string) => void;
  onRemoveConnector?: () => void;
  onConnectService?: (service: string) => void;
  onManageAgent?: () => void;
  manageAgentLabel?: string;
  loadResources?: (service: string) => Promise<WorkflowConnectorResourcesView>;
}

function parseScopeList(scope?: string | null): string[] {
  if (!scope) return [];
  return scope
    .split(',')
    .map((s) => s.trim())
    .filter((s) => s.length > 0 && !s.startsWith('<'));
}

function humanizeResourceKind(kind?: string | null): string {
  const cleaned = (kind ?? '').trim();
  if (!cleaned || cleaned.toLowerCase() === 'account') return 'Resources';
  return cleaned
    .replaceAll('_', ' ')
    .replaceAll('-', ' ')
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function defaultMonogram(slug: string): string {
  return slug
    .split('-')
    .map((part) => part[0]?.toUpperCase() ?? '')
    .join('')
    .slice(0, 2);
}

function prettyName(slug: string): string {
  const known: Record<string, string> = {
    github: 'GitHub',
    pagerduty: 'PagerDuty',
    datadog: 'Datadog',
    notion: 'Notion',
    linear: 'Linear',
    sentry: 'Sentry',
  };
  if (known[slug]) return known[slug];
  return slug
    .split('-')
    .map((part) => (part ? part[0].toUpperCase() + part.slice(1) : ''))
    .join(' ');
}

/**
 * Silent connector logo orb acting as both status anchor and tier popover.
 *
 * Enforces the two-level model visually: when an account is linked with a
 * Read-only ceiling, Write and Destructive options are locked with plain copy.
 */
export function ConnectorLogoOrb({
  service,
  label,
  tier,
  scope,
  status,
  isSandbox = true,
  disabled = false,
  trigger = 'orb',
  pillLabel,
  align = 'right',
  open: controlledOpen,
  onOpenChange,
  renderLogo,
  onChangeTier,
  onChangeScope,
  onRemoveConnector,
  onConnectService,
  onManageAgent,
  manageAgentLabel,
  loadResources,
}: ConnectorLogoOrbProps) {
  const [uncontrolledOpen, setUncontrolledOpen] = useState(false);
  const open = controlledOpen ?? uncontrolledOpen;
  const setOpen = (next: boolean | ((prev: boolean) => boolean)) => {
    const resolved = typeof next === 'function' ? next(open) : next;
    if (controlledOpen === undefined) {
      setUncontrolledOpen(resolved);
    }
    onOpenChange?.(resolved);
  };
  const [scopeExpanded, setScopeExpanded] = useState(false);
  const [scopeSearch, setScopeSearch] = useState('');
  const [selectedItems, setSelectedItems] = useState<string[]>(() => parseScopeList(scope));
  const [resourcesMeta, setResourcesMeta] = useState<WorkflowConnectorResourcesView | null>(null);
  const [resourcesLoading, setResourcesLoading] = useState(false);
  const [resourcesLoaded, setResourcesLoaded] = useState(false);
  const [openUpward, setOpenUpward] = useState(false);
  const [resolvedAlign, setResolvedAlign] = useState<'left' | 'right'>(align);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open || !rootRef.current || typeof window === 'undefined') {
      setOpenUpward(false);
      setResolvedAlign(align);
      return;
    }
    const rect = rootRef.current.getBoundingClientRect();
    const spaceBelow = window.innerHeight - rect.bottom;
    const spaceAbove = rect.top;
    setOpenUpward(spaceBelow < 360 && spaceAbove > spaceBelow);
    if (align === 'left' && rect.left + 312 > window.innerWidth - 12) {
      setResolvedAlign('right');
    } else if (align === 'right' && rect.right - 312 < 12) {
      setResolvedAlign('left');
    } else {
      setResolvedAlign(align);
    }
  }, [open, align, scopeExpanded]);
  const displayName = label ?? prettyName(service);
  const connected = status?.connected === true;
  const ceiling = status?.ceiling ?? null;
  const readOnlyCeiling = connected && ceiling === 'read';
  const dryRun =
    status?.dry_run ?? (isSandbox && (!connected || tier === 'write' || tier === 'destructive'));

  useEffect(() => {
    setSelectedItems(parseScopeList(scope));
  }, [scope]);

  useEffect(() => {
    if (!open) {
      setScopeExpanded(false);
      setScopeSearch('');
    }
  }, [open]);

  useEffect(() => {
    if (!open || !connected || !loadResources || resourcesLoaded) return;
    let cancelled = false;
    setResourcesLoading(true);
    loadResources(service)
      .then((res) => {
        if (!cancelled) {
          setResourcesMeta(res);
          setResourcesLoaded(true);
        }
      })
      .catch(() => {
        if (!cancelled) setResourcesLoaded(true);
      })
      .finally(() => {
        if (!cancelled) setResourcesLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, connected, loadResources, service, resourcesLoaded]);

  const resources: WorkflowConnectorResourceItem[] = resourcesMeta?.items ?? [];
  const resourceLabel =
    resourcesMeta?.resource_label ?? humanizeResourceKind(resourcesMeta?.resource_kind);
  const singleGroupOnly = resourcesMeta?.single_group_only === true;

  const groupedResources = useMemo(() => {
    const groups = new Map<string, WorkflowConnectorResourceItem[]>();
    const q = scopeSearch.trim().toLowerCase();
    for (const item of resources) {
      if (
        q &&
        !item.label.toLowerCase().includes(q) &&
        !(item.group ?? '').toLowerCase().includes(q)
      ) {
        continue;
      }
      const gName = item.group?.trim() || 'Available';
      const bucket = groups.get(gName);
      if (bucket) bucket.push(item);
      else groups.set(gName, [item]);
    }
    return [...groups.entries()];
  }, [resources, scopeSearch]);

  const activeGroupName = useMemo(() => {
    if (!singleGroupOnly || selectedItems.length === 0) return null;
    const first = selectedItems[0];
    const match = resources.find((r) => r.label === first);
    return match?.group?.trim() || null;
  }, [singleGroupOnly, selectedItems, resources]);

  const committedScope = parseScopeList(scope).join(', ');
  const draftScope = selectedItems.join(', ');
  const scopeDirty = draftScope !== committedScope;
  const hasResourcePicker = connected && (resources.length > 0 || resourcesLoading);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  const isOff = tier === 'off';
  const ringStyle = isOff
    ? '1px solid var(--sw-border, rgba(27,24,23,0.12))'
    : connected
      ? '1px solid var(--sw-border, rgba(27,24,23,0.18))'
      : '1.5px dashed var(--sw-border, rgba(27,24,23,0.28))';

  return (
    <div ref={rootRef} style={{ position: 'relative', display: 'inline-flex' }}>
      {trigger === 'pill' ? (
        <button
          type="button"
          aria-expanded={open}
          disabled={disabled}
          onMouseDown={(e) => e.stopPropagation()}
          onClick={(e) => {
            e.stopPropagation();
            setOpen((prev) => !prev);
          }}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 5,
            padding: '4px 10px',
            borderRadius: 999,
            border: open
              ? '1px solid var(--sw-primary, #0e90bf)'
              : '1px solid var(--sw-border, rgba(27,24,23,0.12))',
            background: 'var(--sw-card, #ffffff)',
            color: 'var(--sw-foreground, #1b1817)',
            fontSize: 12,
            cursor: disabled ? 'default' : 'pointer',
            maxWidth: '100%',
          }}
          title={`Configure ${displayName} permissions and scope`}
        >
          <span>{pillLabel ?? `${service}: ${tier}`}</span>
          <ChevronDown size={11} style={{ opacity: 0.6 }} aria-hidden />
        </button>
      ) : (
        <button
          type="button"
          aria-label={`${displayName} connector (${tier}${connected ? ', connected' : ', sample data'})`}
          aria-expanded={open}
          disabled={disabled}
          onClick={(e) => {
            e.stopPropagation();
            setOpen((prev) => !prev);
          }}
          style={{
            position: 'relative',
            width: 34,
            height: 34,
            borderRadius: 999,
            border: ringStyle,
            background: 'var(--sw-card, #ffffff)',
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            cursor: disabled ? 'default' : 'pointer',
            opacity: isOff ? 0.45 : 1,
            padding: 0,
          }}
          title={`${displayName} · ${tier}${dryRun ? ' (Sample data · Dry-run)' : ''}`}
        >
          {renderLogo ? (
            renderLogo(service, 20)
          ) : (
            <span style={{ fontSize: 11, fontWeight: 600 }}>{defaultMonogram(service)}</span>
          )}
          {!isOff && (
            <span
              aria-hidden
              style={{
                position: 'absolute',
                right: -1,
                bottom: -1,
                width: 9,
                height: 9,
                borderRadius: 999,
                border: '1.5px solid var(--sw-card, #ffffff)',
                background: connected ? 'var(--sw-success, #15803d)' : 'var(--sw-warning, #b45309)',
              }}
            />
          )}
        </button>
      )}

      {open && (
        <div
          role="dialog"
          aria-label={`${displayName} access settings`}
          onClick={(e) => e.stopPropagation()}
          style={{
            position: 'absolute',
            ...(openUpward
              ? { bottom: trigger === 'pill' ? 34 : 40 }
              : { top: trigger === 'pill' ? 34 : 40 }),
            ...(resolvedAlign === 'left' ? { left: 0 } : { right: 0 }),
            zIndex: 50,
            width: 304,
            maxWidth: 'calc(100vw - 32px)',
            maxHeight: 'min(440px, calc(100vh - 110px))',
            overflowY: 'auto',
            overscrollBehavior: 'contain',
            padding: 14,
            borderRadius: 14,
            border: '1px solid var(--sw-border, rgba(27,24,23,0.14))',
            background: 'var(--sw-popover, #ffffff)',
            color: 'var(--sw-popover-foreground, #1b1817)',
            boxShadow: '0 16px 40px rgba(27, 24, 23, 0.16)',
          }}
        >
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 8,
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
              {renderLogo ? renderLogo(service, 22) : <strong>{defaultMonogram(service)}</strong>}
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: 13.5, fontWeight: 600 }}>{displayName}</div>
                <div
                  style={{
                    fontSize: 11,
                    opacity: 0.72,
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {connected
                    ? `${status?.external_identity || 'Connected'} · ${ceiling === 'read' ? 'Read-only limit' : 'Read & Write limit'}`
                    : 'Not connected · Sample data'}
                </div>
              </div>
            </div>
            <button
              type="button"
              aria-label={`Close ${displayName} access settings`}
              onClick={() => setOpen(false)}
              style={{
                border: 'none',
                background: 'transparent',
                color: 'var(--sw-foreground, #1b1817)',
                opacity: 0.55,
                cursor: 'pointer',
                padding: 3,
                borderRadius: 6,
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                flexShrink: 0,
              }}
            >
              <X size={14} aria-hidden />
            </button>
          </div>

          <div
            role="group"
            aria-label={`${displayName} permission tier`}
            style={{
              marginTop: 10,
              display: 'grid',
              gridTemplateColumns: 'repeat(4, minmax(0, 1fr))',
              gap: 4,
              padding: 3,
              borderRadius: 10,
              background: 'var(--sw-muted, #f6f4f0)',
            }}
          >
            {TIERS.map((option) => {
              const lockedByCeiling =
                readOnlyCeiling && (option.id === 'write' || option.id === 'destructive');
              const active = tier === option.id;
              return (
                <button
                  key={option.id}
                  type="button"
                  disabled={lockedByCeiling || !onChangeTier}
                  aria-pressed={active}
                  onClick={() => {
                    if (!lockedByCeiling && onChangeTier) {
                      onChangeTier(option.id);
                    }
                  }}
                  style={{
                    border: 'none',
                    borderRadius: 8,
                    padding: '6px 4px',
                    fontSize: 11.5,
                    fontWeight: active ? 600 : 500,
                    cursor: lockedByCeiling ? 'not-allowed' : 'pointer',
                    background: active ? 'var(--sw-card, #ffffff)' : 'transparent',
                    opacity: lockedByCeiling ? 0.45 : 1,
                    display: 'inline-flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    gap: 3,
                  }}
                >
                  {lockedByCeiling && <Lock size={10} aria-hidden />}
                  {option.label}
                </button>
              );
            })}
          </div>

          {readOnlyCeiling && (
            <div
              style={{
                marginTop: 8,
                fontSize: 11.5,
                lineHeight: 1.4,
                padding: '6px 8px',
                borderRadius: 8,
                background: 'var(--sw-warning-muted, rgba(180,83,9,0.1))',
              }}
            >
              Write and Destructive are locked by your Read-only account access. Reconnect{' '}
              {displayName} with Write access to unlock.
            </div>
          )}

          {isSandbox && dryRun && !isOff && (
            <div
              style={{
                marginTop: 8,
                fontSize: 11.5,
                lineHeight: 1.4,
                padding: '6px 8px',
                borderRadius: 8,
                background: 'var(--sw-muted, #f6f4f0)',
              }}
            >
              {connected
                ? 'Sandbox safety: Write and Destructive actions run in dry-run mode until you go live.'
                : 'Running on Sample data in Sandbox. Connect before going live.'}
            </div>
          )}

          {onChangeScope && hasResourcePicker && (
            <div style={{ marginTop: 10, display: 'flex', flexDirection: 'column', gap: 8 }}>
              <button
                type="button"
                aria-expanded={scopeExpanded}
                onClick={() => setScopeExpanded((prev) => !prev)}
                style={{
                  width: '100%',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 8,
                  padding: '7px 10px',
                  borderRadius: 10,
                  border: '1px solid var(--sw-border, rgba(27,24,23,0.12))',
                  background: 'var(--sw-muted, #f6f4f0)',
                  color: 'var(--sw-foreground, #1b1817)',
                  fontSize: 12,
                  cursor: 'pointer',
                  textAlign: 'left',
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontWeight: 600 }}>
                    {resourceLabel} ({selectedItems.length})
                  </div>
                  <div
                    style={{
                      fontSize: 11,
                      opacity: 0.68,
                      whiteSpace: 'nowrap',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      maxWidth: 224,
                    }}
                  >
                    {resourcesLoading
                      ? 'Loading...'
                      : selectedItems.length === 0
                        ? `Select ${resourceLabel.toLowerCase()}...`
                        : selectedItems.length <= 2
                          ? selectedItems.join(', ')
                          : `${selectedItems.slice(0, 2).join(', ')} +${selectedItems.length - 2} more`}
                  </div>
                </div>
                {scopeExpanded ? (
                  <ChevronUp size={13} style={{ opacity: 0.6, flexShrink: 0 }} aria-hidden />
                ) : (
                  <ChevronDown size={13} style={{ opacity: 0.6, flexShrink: 0 }} aria-hidden />
                )}
              </button>

              {scopeExpanded && !resourcesLoading && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 7 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    <input
                      type="text"
                      aria-label={`Filter ${resourceLabel.toLowerCase()}`}
                      value={scopeSearch}
                      onChange={(e) => setScopeSearch(e.target.value)}
                      placeholder={`Filter ${resourceLabel.toLowerCase()}...`}
                      style={{
                        flex: 1,
                        minWidth: 0,
                        padding: '5px 8px',
                        borderRadius: 8,
                        border: '1px solid var(--sw-border, rgba(27,24,23,0.16))',
                        background: 'var(--sw-card, #ffffff)',
                        color: 'var(--sw-foreground, #1b1817)',
                        fontSize: 12,
                      }}
                    />
                    {selectedItems.length > 0 && (
                      <button
                        type="button"
                        onClick={() => {
                          setSelectedItems([]);
                          onChangeScope?.('');
                        }}
                        style={{
                          border: 'none',
                          background: 'transparent',
                          color: 'var(--sw-primary, #0e90bf)',
                          fontSize: 11,
                          cursor: 'pointer',
                          padding: '0 2px',
                          flexShrink: 0,
                        }}
                      >
                        Clear
                      </button>
                    )}
                  </div>

                  <div
                    style={{
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 6,
                      maxHeight: 165,
                      overflowY: 'auto',
                      overscrollBehavior: 'contain',
                      paddingRight: 2,
                    }}
                  >
                    {groupedResources.map(([groupLabel, items]) => {
                      const otherGroupLocked =
                        singleGroupOnly &&
                        activeGroupName !== null &&
                        activeGroupName !== groupLabel;
                      return (
                        <div
                          key={groupLabel}
                          style={{
                            border: '1px solid var(--sw-border, rgba(27,24,23,0.1))',
                            borderRadius: 9,
                            flexShrink: 0,
                          }}
                        >
                          {groupedResources.length > 1 && (
                            <div
                              style={{
                                padding: '5px 8px',
                                fontSize: 10.5,
                                fontWeight: 600,
                                opacity: 0.72,
                                background: 'var(--sw-muted, #f6f4f0)',
                                display: 'flex',
                                justifyContent: 'space-between',
                                gap: 6,
                              }}
                            >
                              <span
                                style={{
                                  overflow: 'hidden',
                                  textOverflow: 'ellipsis',
                                  whiteSpace: 'nowrap',
                                }}
                              >
                                {groupLabel}
                              </span>
                              {otherGroupLocked && (
                                <span style={{ fontWeight: 400, opacity: 0.75, flexShrink: 0 }}>
                                  1 group
                                </span>
                              )}
                            </div>
                          )}
                          {items.map((item) => {
                            const checked = selectedItems.includes(item.label);
                            return (
                              <label
                                key={item.id}
                                style={{
                                  display: 'flex',
                                  alignItems: 'center',
                                  gap: 8,
                                  padding: '6px 8px',
                                  fontSize: 12,
                                  borderTop: '1px solid var(--sw-border, rgba(27,24,23,0.06))',
                                  cursor: otherGroupLocked ? 'not-allowed' : 'pointer',
                                  opacity: otherGroupLocked ? 0.45 : 1,
                                }}
                              >
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  disabled={otherGroupLocked}
                                  onChange={(e) => {
                                    const next = e.target.checked
                                      ? selectedItems.includes(item.label)
                                        ? selectedItems
                                        : [...selectedItems, item.label]
                                      : selectedItems.filter((v) => v !== item.label);
                                    setSelectedItems(next);
                                    onChangeScope?.(next.join(', '));
                                  }}
                                />
                                <span
                                  style={{
                                    overflow: 'hidden',
                                    textOverflow: 'ellipsis',
                                    whiteSpace: 'nowrap',
                                  }}
                                >
                                  {item.label}
                                </span>
                              </label>
                            );
                          })}
                        </div>
                      );
                    })}
                    {groupedResources.length === 0 && (
                      <div style={{ fontSize: 11.5, opacity: 0.6, padding: '6px 4px' }}>
                        No matches for "{scopeSearch}".
                      </div>
                    )}
                  </div>
                </div>
              )}

              {scopeDirty && (
                <button
                  type="button"
                  onClick={() => {
                    onChangeScope(draftScope);
                    setScopeExpanded(false);
                  }}
                  style={{
                    width: '100%',
                    height: 30,
                    borderRadius: 999,
                    border: 'none',
                    background: 'var(--sw-primary, #1b1817)',
                    color: 'var(--sw-primary-foreground, #fefdfc)',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  Save &amp; sync
                </button>
              )}
            </div>
          )}

          {onConnectService && (
            <div
              style={{
                marginTop: 10,
                paddingTop: 8,
                borderTop: '1px solid var(--sw-border, rgba(27,24,23,0.08))',
                display: 'flex',
                flexDirection: 'column',
                gap: 6,
              }}
            >
              {!connected ? (
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    onConnectService(service);
                  }}
                  style={{
                    width: '100%',
                    height: 32,
                    borderRadius: 999,
                    border: 'none',
                    background: 'var(--sw-primary, #1b1817)',
                    color: 'var(--sw-primary-foreground, #fefdfc)',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    gap: 6,
                  }}
                >
                  <Plug size={13} aria-hidden />
                  Connect {displayName}
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    onConnectService(service);
                  }}
                  style={{
                    width: '100%',
                    border: 'none',
                    background: 'transparent',
                    color: 'var(--sw-foreground, #1b1817)',
                    fontSize: 11.5,
                    fontWeight: 500,
                    cursor: 'pointer',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    padding: '2px 0',
                    opacity: 0.85,
                  }}
                >
                  <span>Manage {displayName} in Connectors</span>
                  <ExternalLink size={11} aria-hidden />
                </button>
              )}
              {onManageAgent && (
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    onManageAgent();
                  }}
                  style={{
                    width: '100%',
                    border: 'none',
                    background: 'transparent',
                    color: 'var(--sw-foreground, #1b1817)',
                    fontSize: 11.5,
                    cursor: 'pointer',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    padding: '2px 0',
                    opacity: 0.65,
                  }}
                >
                  <span>{manageAgentLabel ?? 'Advanced per-agent permissions'}</span>
                  <ExternalLink size={11} aria-hidden />
                </button>
              )}
            </div>
          )}

          {onRemoveConnector && (
            <div
              style={{
                marginTop: 8,
                paddingTop: 8,
                borderTop: '1px solid var(--sw-border, rgba(27,24,23,0.08))',
                display: 'flex',
                justifyContent: 'flex-end',
              }}
            >
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  onRemoveConnector();
                }}
                style={{
                  border: 'none',
                  background: 'transparent',
                  color: 'var(--sw-destructive, #dc2626)',
                  fontSize: 11.5,
                  fontWeight: 500,
                  cursor: 'pointer',
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '2px 4px',
                }}
              >
                <Trash2 size={11} aria-hidden /> Remove from room
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
