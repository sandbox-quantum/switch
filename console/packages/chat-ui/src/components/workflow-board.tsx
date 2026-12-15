import { ChevronDown, ChevronRight, FileText, Lock, Pencil, Plus, Trash2, X } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import type {
  ConnectorStatusView,
  ConnectorTier,
  WorkflowAgentSpec,
  WorkflowConnectorResourcesView,
  WorkflowRoomSpec,
  WorkflowSpec,
  WorkflowTriggerSpec,
} from '../model/workflow-types';
import { ConnectorLogoOrb } from './connector-logo-orb';
import { HandoffPill } from './handoff-pill';

const PROVIDERS = ['claude', 'codex', 'antigravity', 'gemini'] as const;
const DEFAULT_CONNECTOR_OPTIONS: readonly { service: string; label: string }[] = [
  { service: 'github', label: 'GitHub' },
  { service: 'linear', label: 'Linear' },
  { service: 'notion', label: 'Notion' },
  { service: 'pagerduty', label: 'PagerDuty' },
  { service: 'datadog', label: 'Datadog' },
  { service: 'sentry', label: 'Sentry' },
];

export interface WorkflowBoardProps {
  spec: WorkflowSpec;
  connectors?: readonly ConnectorStatusView[];
  availableConnectors?: readonly { service: string; label?: string }[];
  isSandbox?: boolean;
  activeHandoffKey?: string | null;
  renderConnectorLogo?: (service: string, size: number) => ReactNode;
  onSetConnectorTier?: (
    roomKey: string,
    service: string,
    tier: ConnectorTier,
    scope?: string
  ) => void;
  onRemoveConnector?: (roomKey: string, service: string) => void;
  onConnectService?: (service: string) => void;
  onManageRoomAgents?: (roomKey: string) => void;
  getRoomAgentAction?: (roomKey: string) => { label: string; onClick: () => void } | null;
  loadConnectorResources?: (service: string) => Promise<WorkflowConnectorResourcesView>;
  onUpdateRoom?: (roomKey: string, updated: WorkflowRoomSpec) => void;
  onRemoveRoom?: (roomKey: string) => void;
  onRemoveHandoff?: (fromRoom: string, toRoom: string) => void;
  onAddRoom?: () => void;
}

function triggerLabel(trigger: WorkflowTriggerSpec): string {
  if (trigger.label) return trigger.label;
  if (trigger.kind === 'url_pattern' && trigger.pattern) {
    return `URL · ${trigger.pattern.replaceAll('_', ' ')}`;
  }
  if (trigger.kind === 'reaction' && trigger.emojis?.length) {
    return `Reaction · ${trigger.emojis.join(' ')}`;
  }
  if (trigger.kind === 'schedule' && trigger.cron) {
    return `Schedule · ${trigger.cron}`;
  }
  return trigger.kind;
}

function providerLabel(provider: string): string {
  if (provider === 'claude') return 'Claude';
  if (provider === 'codex') return 'Codex';
  if (provider === 'antigravity') return 'Antigravity';
  if (provider === 'gemini') return 'Gemini';
  return provider;
}

const UPPERCASE_WORDS = new Set(['ui', 'ci', 'pr', 'id', 'url', 'api', 'loc', 'sev']);

function humanizeRuleKey(key: string): string {
  return key
    .split(/[_-]+/)
    .filter(Boolean)
    .map((part, idx) => {
      const lower = part.toLowerCase();
      if (UPPERCASE_WORDS.has(lower)) return lower.toUpperCase();
      if (idx === 0) return lower[0].toUpperCase() + lower.slice(1);
      return lower;
    })
    .join(' ');
}

function renderSkillOverrideValue(value: unknown): ReactNode {
  if (typeof value === 'boolean') {
    return (
      <span
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          padding: '1px 8px',
          borderRadius: 999,
          fontSize: 11,
          fontWeight: 600,
          background: value
            ? 'var(--sw-success-muted, rgba(21,128,61,0.12))'
            : 'var(--sw-muted, #f6f4f0)',
          color: value ? 'var(--sw-success, #15803d)' : 'var(--sw-foreground, #1b1817)',
          opacity: value ? 1 : 0.72,
        }}
      >
        {value ? 'On' : 'Off'}
      </span>
    );
  }
  if (typeof value === 'number' || typeof value === 'string') {
    return (
      <span
        style={{
          fontSize: 12,
          fontWeight: 500,
          overflowWrap: 'anywhere',
          wordBreak: 'break-word',
        }}
      >
        {String(value)}
      </span>
    );
  }
  if (Array.isArray(value)) {
    if (value.length === 0) {
      return <span style={{ fontSize: 11.5, opacity: 0.55 }}>None</span>;
    }
    return (
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, marginTop: 4 }}>
        {value.map((item, i) => (
          <code
            key={`${String(item)}-${i}`}
            style={{
              fontSize: 11,
              lineHeight: 1.35,
              padding: '2px 7px',
              borderRadius: 6,
              background: 'var(--sw-muted, #f6f4f0)',
              border: '1px solid var(--sw-border, rgba(27,24,23,0.08))',
              fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
              maxWidth: '100%',
              overflowWrap: 'anywhere',
              wordBreak: 'break-word',
            }}
          >
            {typeof item === 'string' || typeof item === 'number' || typeof item === 'boolean'
              ? String(item)
              : JSON.stringify(item)}
          </code>
        ))}
      </div>
    );
  }
  if (value === null || value === undefined) {
    return <span style={{ fontSize: 11.5, opacity: 0.55 }}>Not set</span>;
  }
  return (
    <pre
      style={{
        margin: '4px 0 0',
        padding: '6px 8px',
        borderRadius: 8,
        background: 'var(--sw-muted, #f6f4f0)',
        fontSize: 11,
        lineHeight: 1.45,
        whiteSpace: 'pre-wrap',
        overflowWrap: 'anywhere',
        wordBreak: 'break-word',
        maxHeight: 140,
        overflowY: 'auto',
      }}
    >
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

/**
 * Reusable single- or multi-room Spotlight Canvas board.
 *
 * Designed for shared adoption by Gateway Web (`/workflows`) and Switch Console:
 * collapsed multi-room cards stay quiet (`1 agent · 2 skills`), while expanded
 * cards reveal hairline rows for Agents, When, Skills, Behavior, Access, and
 * optional Docs.
 */
export function WorkflowBoard({
  spec,
  connectors = [],
  availableConnectors,
  isSandbox = true,
  activeHandoffKey = null,
  renderConnectorLogo,
  onSetConnectorTier,
  onRemoveConnector,
  onConnectService,
  onManageRoomAgents,
  getRoomAgentAction,
  loadConnectorResources,
  onUpdateRoom,
  onRemoveRoom,
  onRemoveHandoff,
  onAddRoom,
}: WorkflowBoardProps) {
  const [expandedKey, setExpandedKey] = useState<string>(() =>
    spec.rooms.length === 1 ? (spec.rooms[0]?.key ?? '') : ''
  );
  const [editingAgent, setEditingAgent] = useState<{
    roomKey: string;
    index: number;
  } | null>(null);
  const [editingSkill, setEditingSkill] = useState<{
    roomKey: string;
    index: number;
  } | null>(null);
  const [editingSkillJson, setEditingSkillJson] = useState(false);
  const [skillJsonDraft, setSkillJsonDraft] = useState('');
  const [skillJsonError, setSkillJsonError] = useState<string | null>(null);
  const [editingBehaviorRoom, setEditingBehaviorRoom] = useState<string | null>(null);
  const [behaviorDraft, setBehaviorDraft] = useState('');
  const [previewDoc, setPreviewDoc] = useState<{
    roomKey: string;
    index: number;
  } | null>(null);
  const [addingSkillRoom, setAddingSkillRoom] = useState<string | null>(null);
  const [newSkillId, setNewSkillId] = useState('');
  const [openConnector, setOpenConnector] = useState<{
    roomKey: string;
    service: string;
    anchor: 'orb' | 'pill';
  } | null>(null);
  const [addingConnectorRoom, setAddingConnectorRoom] = useState<string | null>(null);
  const boardRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!editingAgent && !editingSkill && !previewDoc && !addingConnectorRoom) return;
    const onDown = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest?.('[role="dialog"]')) return;
      setEditingAgent(null);
      setEditingSkill(null);
      setEditingSkillJson(false);
      setSkillJsonError(null);
      setPreviewDoc(null);
      setAddingConnectorRoom(null);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setEditingAgent(null);
        setEditingSkill(null);
        setEditingSkillJson(false);
        setSkillJsonError(null);
        setPreviewDoc(null);
        setAddingConnectorRoom(null);
      }
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [editingAgent, editingSkill, previewDoc, addingConnectorRoom]);

  const connectorChoices =
    availableConnectors && availableConnectors.length > 0
      ? availableConnectors
      : DEFAULT_CONNECTOR_OPTIONS;

  const statusByService = new Map(connectors.map((c) => [c.service, c]));

  const updateAgent = (room: WorkflowRoomSpec, idx: number, patch: Partial<WorkflowAgentSpec>) => {
    if (!onUpdateRoom) return;
    const nextAgents = room.agents.map((a, i) => (i === idx ? { ...a, ...patch } : a));
    onUpdateRoom(room.key, { ...room, agents: nextAgents });
  };

  const addAgent = (room: WorkflowRoomSpec) => {
    if (!onUpdateRoom) return;
    const nextIdx = room.agents.length + 1;
    onUpdateRoom(room.key, {
      ...room,
      agents: [
        ...room.agents,
        {
          name: `${room.key}-agent-${nextIdx}`,
          provider: 'claude',
          auto_approve: false,
          addressing: 'room',
        },
      ],
    });
  };

  const removeAgent = (room: WorkflowRoomSpec, idx: number) => {
    if (!onUpdateRoom) return;
    setEditingAgent(null);
    onUpdateRoom(room.key, {
      ...room,
      agents: room.agents.filter((_, i) => i !== idx),
    });
  };

  const removeSkill = (room: WorkflowRoomSpec, idx: number) => {
    if (!onUpdateRoom) return;
    setEditingSkill(null);
    setEditingSkillJson(false);
    setSkillJsonError(null);
    onUpdateRoom(room.key, {
      ...room,
      skills: room.skills.filter((_, i) => i !== idx),
    });
  };

  const saveSkillOverrides = (room: WorkflowRoomSpec, idx: number) => {
    if (!onUpdateRoom) return;
    try {
      const parsed = JSON.parse(skillJsonDraft || '{}');
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        setSkillJsonError('Rules must be a JSON object.');
        return;
      }
      const nextSkills = room.skills.map((s, i) =>
        i === idx ? { ...s, overrides: parsed as Record<string, unknown> } : s
      );
      onUpdateRoom(room.key, { ...room, skills: nextSkills });
      setEditingSkillJson(false);
      setSkillJsonError(null);
    } catch {
      setSkillJsonError('Invalid JSON — please check syntax.');
    }
  };

  const removeTrigger = (room: WorkflowRoomSpec, idx: number) => {
    if (!onUpdateRoom) return;
    onUpdateRoom(room.key, {
      ...room,
      triggers: room.triggers.filter((_, i) => i !== idx),
    });
  };

  const commitNewSkill = (room: WorkflowRoomSpec) => {
    const trimmed = newSkillId.trim();
    if (!trimmed || !onUpdateRoom) return;
    if (!room.skills.some((s) => s.id === trimmed)) {
      onUpdateRoom(room.key, {
        ...room,
        skills: [...room.skills, { id: trimmed, overrides: {} }],
      });
    }
    setNewSkillId('');
    setAddingSkillRoom(null);
  };

  const hasMultipleRooms = spec.rooms.length > 1;
  const anyRoomExpanded = hasMultipleRooms && spec.rooms.some((r) => expandedKey === r.key);

  return (
    <div ref={boardRef} style={{ display: 'flex', flexDirection: 'column', gap: 0 }}>
      {hasMultipleRooms && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 8,
            padding: '0 2px 8px',
            fontSize: 12,
            opacity: 0.72,
          }}
        >
          <span>
            <strong>{spec.rooms.length} rooms</strong> ·{' '}
            {anyRoomExpanded ? 'Click header to collapse' : 'Click any room to inspect or edit'}
          </span>
          <button
            type="button"
            onClick={() => setExpandedKey(anyRoomExpanded ? '' : (spec.rooms[0]?.key ?? ''))}
            style={{ ...addPillStyle, padding: '2px 9px', fontSize: 11.5 }}
          >
            {anyRoomExpanded ? 'Collapse all' : 'Expand first'}
          </button>
        </div>
      )}
      {spec.rooms.map((room, roomIndex) => {
        const isExpanded = spec.rooms.length === 1 || expandedKey === room.key;
        const outboundHandoff = spec.handoffs.find(
          (h) => h.from_room === room.key && h.to_room === spec.rooms[roomIndex + 1]?.key
        );
        const showWhenRow = room.triggers.length > 0;
        const showSkillsRow = room.skills.length > 0 || addingSkillRoom === room.key;
        const showAccessRow = room.connectors.length > 0 || addingConnectorRoom === room.key;
        const visibleHeaderAgents = room.agents.slice(0, 2);
        const extraHeaderAgents = Math.max(0, room.agents.length - visibleHeaderAgents.length);
        const firstTrigger = room.triggers[0];

        return (
          <div key={room.key}>
            <section
              aria-label={`Room ${room.name}`}
              style={{
                borderRadius: 14,
                border:
                  isExpanded && hasMultipleRooms
                    ? '1px solid var(--sw-primary, rgba(14,144,191,0.45))'
                    : '1px solid var(--sw-border, rgba(27,24,23,0.1))',
                background: 'var(--sw-card, #ffffff)',
                boxShadow: isExpanded
                  ? '0 6px 20px rgba(27, 24, 23, 0.055)'
                  : '0 2px 8px rgba(27, 24, 23, 0.025)',
                overflow: 'visible',
              }}
            >
              {/* Room Card Header */}
              <div
                onClick={() => {
                  if (spec.rooms.length > 1) {
                    setExpandedKey(isExpanded ? '' : room.key);
                  }
                }}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 12,
                  padding: isExpanded ? '11px 15px' : '10px 14px',
                  cursor: spec.rooms.length > 1 ? 'pointer' : 'default',
                }}
              >
                <div style={{ minWidth: 0, flex: 1 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    {spec.rooms.length > 1 &&
                      (isExpanded ? (
                        <ChevronDown size={14} style={{ opacity: 0.6, flexShrink: 0 }} />
                      ) : (
                        <ChevronRight size={14} style={{ opacity: 0.6, flexShrink: 0 }} />
                      ))}
                    <span style={{ fontSize: 14, fontWeight: 600 }}>{room.name}</span>
                    {room.require_private && (
                      <Lock
                        size={12}
                        aria-label="Private channel required"
                        style={{ opacity: 0.6, flexShrink: 0 }}
                      />
                    )}
                    {!isExpanded &&
                      visibleHeaderAgents.map((agent) => (
                        <span
                          key={agent.name}
                          style={{
                            fontSize: 11,
                            padding: '1px 7px',
                            borderRadius: 999,
                            background: 'var(--sw-muted, #f6f4f0)',
                            opacity: 0.85,
                            whiteSpace: 'nowrap',
                          }}
                        >
                          @{agent.name}
                        </span>
                      ))}
                    {!isExpanded && extraHeaderAgents > 0 && (
                      <span style={{ fontSize: 11, opacity: 0.6 }}>+{extraHeaderAgents}</span>
                    )}
                    {!isExpanded && firstTrigger && (
                      <span
                        style={{
                          fontSize: 11,
                          padding: '1px 7px',
                          borderRadius: 999,
                          background: 'var(--sw-muted, #f6f4f0)',
                          opacity: 0.72,
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {triggerLabel(firstTrigger)}
                      </span>
                    )}
                  </div>
                  {!isExpanded && room.role && (
                    <div
                      style={{
                        fontSize: 12,
                        opacity: 0.68,
                        marginTop: 3,
                        paddingLeft: spec.rooms.length > 1 ? 20 : 0,
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {room.role}
                    </div>
                  )}
                </div>

                {/* Silent Connector Logo Orbs */}
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                  {room.connectors.map((conn) => {
                    const roomAgentAction = getRoomAgentAction?.(room.key) ?? null;
                    return (
                      <ConnectorLogoOrb
                        key={conn.service}
                        service={conn.service}
                        tier={conn.tier}
                        scope={conn.scope}
                        status={statusByService.get(conn.service)}
                        isSandbox={isSandbox}
                        open={
                          openConnector?.roomKey === room.key &&
                          openConnector?.service === conn.service &&
                          openConnector?.anchor === 'orb'
                        }
                        onOpenChange={(nextOpen) => {
                          setOpenConnector(
                            nextOpen
                              ? { roomKey: room.key, service: conn.service, anchor: 'orb' }
                              : null
                          );
                        }}
                        renderLogo={renderConnectorLogo}
                        onChangeTier={
                          onSetConnectorTier
                            ? (tier) => onSetConnectorTier(room.key, conn.service, tier)
                            : undefined
                        }
                        onChangeScope={
                          onSetConnectorTier
                            ? (nextScope) =>
                                onSetConnectorTier(room.key, conn.service, conn.tier, nextScope)
                            : undefined
                        }
                        onRemoveConnector={
                          onRemoveConnector
                            ? () => onRemoveConnector(room.key, conn.service)
                            : undefined
                        }
                        onConnectService={onConnectService}
                        onManageAgent={
                          roomAgentAction
                            ? roomAgentAction.onClick
                            : onManageRoomAgents
                              ? () => onManageRoomAgents(room.key)
                              : undefined
                        }
                        manageAgentLabel={roomAgentAction?.label}
                        loadResources={loadConnectorResources}
                      />
                    );
                  })}
                </div>
              </div>

              {/* Expanded 5 Hairline Rows (+ optional Docs) */}
              {isExpanded && (
                <div
                  style={{
                    borderTop: '1px solid var(--sw-border, rgba(27,24,23,0.08))',
                    padding: '4px 16px 12px',
                  }}
                >
                  {/* Row 1: Agents */}
                  <div style={rowStyle}>
                    <span style={rowLabelStyle}>Agents</span>
                    <div style={rowValueStyle}>
                      {room.agents.map((agent, idx) => {
                        const isPopOpen =
                          editingAgent?.roomKey === room.key && editingAgent.index === idx;
                        return (
                          <div key={`${agent.name}-${idx}`} style={{ position: 'relative' }}>
                            <button
                              type="button"
                              onClick={() =>
                                setEditingAgent(
                                  isPopOpen ? null : { roomKey: room.key, index: idx }
                                )
                              }
                              style={pillStyle}
                            >
                              @{agent.name} · {providerLabel(agent.provider)}
                            </button>
                            {isPopOpen && (
                              <div
                                role="dialog"
                                aria-label={`Edit agent ${agent.name}`}
                                style={inlinePopoverStyle}
                              >
                                <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 8 }}>
                                  Agent settings
                                </div>
                                <label
                                  style={{ display: 'block', fontSize: 11.5, marginBottom: 6 }}
                                >
                                  Name
                                  <input
                                    type="text"
                                    value={agent.name}
                                    onChange={(e) =>
                                      updateAgent(room, idx, { name: e.target.value })
                                    }
                                    style={inputStyle}
                                  />
                                </label>
                                <div style={{ fontSize: 11.5, marginBottom: 5 }}>Provider</div>
                                <div
                                  style={{
                                    display: 'grid',
                                    gridTemplateColumns: 'repeat(2, minmax(0, 1fr))',
                                    gap: 6,
                                    marginBottom: 10,
                                  }}
                                >
                                  {PROVIDERS.map((p) => {
                                    const active = agent.provider === p;
                                    return (
                                      <button
                                        key={p}
                                        type="button"
                                        onClick={() => updateAgent(room, idx, { provider: p })}
                                        style={{
                                          ...pillStyle,
                                          justifyContent: 'center',
                                          whiteSpace: 'nowrap',
                                          padding: '5px 10px',
                                          borderRadius: 9,
                                          fontWeight: active ? 600 : 400,
                                          borderColor: active
                                            ? 'var(--sw-primary, #0e90bf)'
                                            : undefined,
                                          background: active
                                            ? 'var(--sw-muted, #f6f4f0)'
                                            : 'transparent',
                                        }}
                                      >
                                        {providerLabel(p)}
                                      </button>
                                    );
                                  })}
                                </div>
                                <label
                                  style={{
                                    display: 'flex',
                                    alignItems: 'center',
                                    gap: 6,
                                    fontSize: 11.5,
                                    marginBottom: 8,
                                    cursor: 'pointer',
                                  }}
                                >
                                  <input
                                    type="checkbox"
                                    checked={!agent.auto_approve}
                                    onChange={(e) =>
                                      updateAgent(room, idx, {
                                        auto_approve: !e.target.checked,
                                      })
                                    }
                                  />
                                  Ask before running commands (Safe)
                                </label>
                                <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                                  <button
                                    type="button"
                                    onClick={() => removeAgent(room, idx)}
                                    style={{
                                      ...quietActionStyle,
                                      color: 'var(--sw-destructive, #dc2626)',
                                    }}
                                  >
                                    Remove
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => setEditingAgent(null)}
                                    style={quietActionStyle}
                                  >
                                    Done
                                  </button>
                                </div>
                              </div>
                            )}
                          </div>
                        );
                      })}
                      {onUpdateRoom && (
                        <button type="button" onClick={() => addAgent(room)} style={addPillStyle}>
                          <Plus size={12} aria-hidden /> Agent
                        </button>
                      )}
                    </div>
                  </div>

                  {/* Row 2: When (only shown when triggers exist) */}
                  {showWhenRow && (
                    <div style={rowStyle}>
                      <span style={rowLabelStyle}>When</span>
                      <div style={rowValueStyle}>
                        {room.triggers.map((trigger, idx) => (
                          <span
                            key={`${trigger.kind}-${idx}`}
                            style={{ ...pillStyle, cursor: 'default' }}
                          >
                            {triggerLabel(trigger)}
                            {onUpdateRoom && (
                              <button
                                type="button"
                                aria-label={`Remove trigger ${triggerLabel(trigger)}`}
                                title="Remove trigger"
                                onClick={() => removeTrigger(room, idx)}
                                style={{
                                  border: 'none',
                                  background: 'transparent',
                                  padding: 0,
                                  marginLeft: 2,
                                  display: 'inline-flex',
                                  alignItems: 'center',
                                  cursor: 'pointer',
                                  opacity: 0.55,
                                  color: 'inherit',
                                }}
                              >
                                <X size={11} aria-hidden />
                              </button>
                            )}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Row 3: Skills (shown when skills exist or adding one) */}
                  {showSkillsRow && (
                    <div style={rowStyle}>
                      <span style={rowLabelStyle}>Skills</span>
                      <div style={rowValueStyle}>
                        {room.skills.map((skill, idx) => {
                          const isPopOpen =
                            editingSkill?.roomKey === room.key && editingSkill.index === idx;
                          const overrideEntries = Object.entries(skill.overrides ?? {});
                          return (
                            <div key={skill.id} style={{ position: 'relative' }}>
                              <button
                                type="button"
                                onClick={() => {
                                  setEditingSkillJson(false);
                                  setSkillJsonError(null);
                                  setEditingSkill(
                                    isPopOpen ? null : { roomKey: room.key, index: idx }
                                  );
                                }}
                                style={pillStyle}
                              >
                                <span>{skill.id}</span>
                                {overrideEntries.length > 0 && (
                                  <span
                                    style={{
                                      fontSize: 10.5,
                                      opacity: 0.6,
                                      padding: '0 4px',
                                      borderRadius: 999,
                                      background: 'var(--sw-muted, #f6f4f0)',
                                    }}
                                  >
                                    {overrideEntries.length}
                                  </span>
                                )}
                              </button>
                              {isPopOpen && (
                                <div
                                  role="dialog"
                                  aria-label={`Skill ${skill.id}`}
                                  onClick={(e) => e.stopPropagation()}
                                  style={widePopoverStyle}
                                >
                                  <div
                                    style={{
                                      display: 'flex',
                                      alignItems: 'center',
                                      justifyContent: 'space-between',
                                      gap: 8,
                                      paddingBottom: 8,
                                      marginBottom: 8,
                                      borderBottom:
                                        '1px solid var(--sw-border, rgba(27,24,23,0.08))',
                                    }}
                                  >
                                    <div
                                      style={{
                                        display: 'flex',
                                        alignItems: 'center',
                                        gap: 6,
                                        minWidth: 0,
                                      }}
                                    >
                                      <span
                                        style={{
                                          fontSize: 13,
                                          fontWeight: 600,
                                          overflow: 'hidden',
                                          textOverflow: 'ellipsis',
                                          whiteSpace: 'nowrap',
                                        }}
                                      >
                                        {skill.id}
                                      </span>
                                      {overrideEntries.length > 0 && (
                                        <span
                                          style={{
                                            fontSize: 10.5,
                                            opacity: 0.65,
                                            padding: '1px 6px',
                                            borderRadius: 999,
                                            background: 'var(--sw-muted, #f6f4f0)',
                                            flexShrink: 0,
                                          }}
                                        >
                                          {overrideEntries.length}{' '}
                                          {overrideEntries.length === 1 ? 'rule' : 'rules'}
                                        </span>
                                      )}
                                    </div>
                                    {onUpdateRoom && (
                                      <button
                                        type="button"
                                        onClick={() => {
                                          if (editingSkillJson) {
                                            setEditingSkillJson(false);
                                            setSkillJsonError(null);
                                          } else {
                                            setSkillJsonDraft(
                                              JSON.stringify(skill.overrides ?? {}, null, 2)
                                            );
                                            setSkillJsonError(null);
                                            setEditingSkillJson(true);
                                          }
                                        }}
                                        style={{
                                          ...quietActionStyle,
                                          fontSize: 11.5,
                                          opacity: 0.72,
                                        }}
                                      >
                                        {editingSkillJson ? 'View rules' : 'Edit JSON'}
                                      </button>
                                    )}
                                  </div>

                                  {editingSkillJson ? (
                                    <div>
                                      <textarea
                                        aria-label={`JSON rules for ${skill.id}`}
                                        rows={8}
                                        value={skillJsonDraft}
                                        onChange={(e) => setSkillJsonDraft(e.target.value)}
                                        style={{
                                          ...inputStyle,
                                          marginTop: 0,
                                          fontFamily:
                                            'ui-monospace, SFMono-Regular, Menlo, monospace',
                                          fontSize: 11.5,
                                          lineHeight: 1.45,
                                          resize: 'vertical',
                                        }}
                                      />
                                      {skillJsonError && (
                                        <div
                                          style={{
                                            marginTop: 4,
                                            fontSize: 11,
                                            color: 'var(--sw-destructive, #dc2626)',
                                          }}
                                        >
                                          {skillJsonError}
                                        </div>
                                      )}
                                    </div>
                                  ) : overrideEntries.length === 0 ? (
                                    <div
                                      style={{ fontSize: 12, opacity: 0.68, padding: '4px 0 6px' }}
                                    >
                                      Using default skill rules.
                                    </div>
                                  ) : (
                                    <div
                                      style={{
                                        maxHeight: 260,
                                        overflowY: 'auto',
                                        overscrollBehavior: 'contain',
                                        scrollbarGutter: 'stable',
                                        display: 'flex',
                                        flexDirection: 'column',
                                        gap: 8,
                                        paddingRight: 12,
                                      }}
                                    >
                                      {overrideEntries.map(([key, val]) => {
                                        const isBlock =
                                          Array.isArray(val) ||
                                          (val !== null && typeof val === 'object');
                                        return (
                                          <div
                                            key={key}
                                            style={{
                                              display: 'flex',
                                              flexDirection: isBlock ? 'column' : 'row',
                                              alignItems: isBlock ? 'stretch' : 'center',
                                              justifyContent: 'space-between',
                                              gap: isBlock ? 2 : 12,
                                              paddingBottom: 6,
                                              flexShrink: 0,
                                              borderBottom:
                                                '1px solid var(--sw-border, rgba(27,24,23,0.06))',
                                            }}
                                          >
                                            <span
                                              style={{
                                                fontSize: 11.5,
                                                fontWeight: 500,
                                                opacity: 0.68,
                                                flexShrink: 0,
                                              }}
                                            >
                                              {humanizeRuleKey(key)}
                                            </span>
                                            <div style={{ minWidth: 0 }}>
                                              {renderSkillOverrideValue(val)}
                                            </div>
                                          </div>
                                        );
                                      })}
                                    </div>
                                  )}

                                  <div
                                    style={{
                                      display: 'flex',
                                      justifyContent: 'space-between',
                                      alignItems: 'center',
                                      marginTop: 10,
                                      paddingTop: 8,
                                      borderTop: '1px solid var(--sw-border, rgba(27,24,23,0.08))',
                                    }}
                                  >
                                    <button
                                      type="button"
                                      onClick={() => removeSkill(room, idx)}
                                      style={{
                                        ...quietActionStyle,
                                        color: 'var(--sw-destructive, #dc2626)',
                                      }}
                                    >
                                      Remove
                                    </button>
                                    <div style={{ display: 'inline-flex', gap: 6 }}>
                                      {editingSkillJson && onUpdateRoom && (
                                        <button
                                          type="button"
                                          onClick={() => saveSkillOverrides(room, idx)}
                                          style={{ ...quietActionStyle, fontWeight: 600 }}
                                        >
                                          Save rules
                                        </button>
                                      )}
                                      <button
                                        type="button"
                                        onClick={() => {
                                          setEditingSkill(null);
                                          setEditingSkillJson(false);
                                          setSkillJsonError(null);
                                        }}
                                        style={quietActionStyle}
                                      >
                                        Close
                                      </button>
                                    </div>
                                  </div>
                                </div>
                              )}
                            </div>
                          );
                        })}
                        {addingSkillRoom === room.key ? (
                          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                            <input
                              type="text"
                              placeholder="skill-id"
                              value={newSkillId}
                              onChange={(e) => setNewSkillId(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === 'Enter') commitNewSkill(room);
                                if (e.key === 'Escape') setAddingSkillRoom(null);
                              }}
                              style={{ ...inputStyle, width: 130, marginTop: 0 }}
                            />
                            <button
                              type="button"
                              onClick={() => commitNewSkill(room)}
                              style={quietActionStyle}
                            >
                              Add
                            </button>
                            <button
                              type="button"
                              aria-label="Cancel adding skill"
                              onClick={() => setAddingSkillRoom(null)}
                              style={quietActionStyle}
                            >
                              <X size={12} />
                            </button>
                          </div>
                        ) : (
                          onUpdateRoom && (
                            <button
                              type="button"
                              onClick={() => setAddingSkillRoom(room.key)}
                              style={addPillStyle}
                            >
                              <Plus size={12} aria-hidden /> Skill
                            </button>
                          )
                        )}
                      </div>
                    </div>
                  )}

                  {/* Row 4: Behavior */}
                  <div style={rowStyle}>
                    <span style={rowLabelStyle}>Behavior</span>
                    <div style={{ ...rowValueStyle, justifyContent: 'space-between', flex: 1 }}>
                      {editingBehaviorRoom === room.key && onUpdateRoom ? (
                        <div
                          style={{
                            display: 'flex',
                            flexDirection: 'column',
                            gap: 6,
                            width: '100%',
                          }}
                        >
                          <textarea
                            aria-label={`Instructions for ${room.name}`}
                            rows={3}
                            value={behaviorDraft}
                            onChange={(e) => setBehaviorDraft(e.target.value)}
                            style={{
                              ...inputStyle,
                              marginTop: 0,
                              resize: 'vertical',
                              fontFamily: 'inherit',
                              lineHeight: 1.45,
                            }}
                          />
                          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
                            <button
                              type="button"
                              onClick={() => setEditingBehaviorRoom(null)}
                              style={quietActionStyle}
                            >
                              Cancel
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                onUpdateRoom(room.key, {
                                  ...room,
                                  role: behaviorDraft.trim(),
                                });
                                setEditingBehaviorRoom(null);
                              }}
                              style={{ ...quietActionStyle, fontWeight: 600 }}
                            >
                              Save
                            </button>
                          </div>
                        </div>
                      ) : (
                        <div
                          style={{
                            display: 'flex',
                            flexDirection: 'column',
                            gap: 6,
                            width: '100%',
                          }}
                        >
                          <div
                            style={{
                              fontSize: 12.5,
                              lineHeight: 1.5,
                              overflowWrap: 'anywhere',
                              wordBreak: 'break-word',
                            }}
                          >
                            {room.role || 'No instructions set yet.'}
                          </div>
                          {onUpdateRoom && (
                            <div
                              style={{
                                display: 'flex',
                                alignItems: 'center',
                                justifyContent: 'space-between',
                                gap: 10,
                                flexWrap: 'wrap',
                              }}
                            >
                              <button
                                type="button"
                                aria-label={`Edit behavior for ${room.name}`}
                                title="Edit room instructions"
                                onClick={() => {
                                  setBehaviorDraft(room.role ?? '');
                                  setEditingBehaviorRoom(room.key);
                                }}
                                style={{
                                  border: 'none',
                                  background: 'transparent',
                                  cursor: 'pointer',
                                  opacity: 0.62,
                                  padding: 0,
                                  color: 'inherit',
                                  fontSize: 11.5,
                                  fontWeight: 500,
                                  display: 'inline-flex',
                                  alignItems: 'center',
                                  gap: 4,
                                }}
                              >
                                <Pencil size={11} aria-hidden /> Edit instructions
                              </button>
                              <label
                                style={{
                                  display: 'inline-flex',
                                  alignItems: 'center',
                                  gap: 5,
                                  fontSize: 11.5,
                                  opacity: 0.78,
                                  cursor: 'pointer',
                                }}
                              >
                                <input
                                  type="checkbox"
                                  checked={room.require_private}
                                  onChange={(e) =>
                                    onUpdateRoom(room.key, {
                                      ...room,
                                      require_private: e.target.checked,
                                    })
                                  }
                                />
                                Private channel only
                              </label>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  </div>

                  {/* Row 5: Access (shown when connectors exist or adding one) */}
                  {showAccessRow && (
                    <div style={rowStyle}>
                      <span style={rowLabelStyle}>Access</span>
                      <div style={rowValueStyle}>
                        {room.connectors.length === 0 && !onSetConnectorTier ? (
                          <span style={{ fontSize: 12.5, opacity: 0.6 }}>
                            No connectors attached
                          </span>
                        ) : (
                          <>
                            {room.connectors.map((conn) => {
                              const st = statusByService.get(conn.service);
                              const roomAgentAction = getRoomAgentAction?.(room.key) ?? null;
                              const pillText = `${conn.service}: ${conn.tier}${
                                conn.scope ? ` · ${conn.scope}` : ''
                              }${st?.dry_run && conn.tier !== 'off' ? ' · Sample data' : ''}`;
                              return (
                                <ConnectorLogoOrb
                                  key={conn.service}
                                  trigger="pill"
                                  align="left"
                                  pillLabel={pillText}
                                  service={conn.service}
                                  tier={conn.tier}
                                  scope={conn.scope}
                                  status={st}
                                  isSandbox={isSandbox}
                                  open={
                                    openConnector?.roomKey === room.key &&
                                    openConnector?.service === conn.service &&
                                    openConnector?.anchor === 'pill'
                                  }
                                  onOpenChange={(nextOpen) => {
                                    setOpenConnector(
                                      nextOpen
                                        ? {
                                            roomKey: room.key,
                                            service: conn.service,
                                            anchor: 'pill',
                                          }
                                        : null
                                    );
                                  }}
                                  renderLogo={renderConnectorLogo}
                                  onChangeTier={
                                    onSetConnectorTier
                                      ? (tier) => onSetConnectorTier(room.key, conn.service, tier)
                                      : undefined
                                  }
                                  onChangeScope={
                                    onSetConnectorTier
                                      ? (nextScope) =>
                                          onSetConnectorTier(
                                            room.key,
                                            conn.service,
                                            conn.tier,
                                            nextScope
                                          )
                                      : undefined
                                  }
                                  onRemoveConnector={
                                    onRemoveConnector
                                      ? () => onRemoveConnector(room.key, conn.service)
                                      : undefined
                                  }
                                  onConnectService={onConnectService}
                                  onManageAgent={
                                    roomAgentAction
                                      ? roomAgentAction.onClick
                                      : onManageRoomAgents
                                        ? () => onManageRoomAgents(room.key)
                                        : undefined
                                  }
                                  manageAgentLabel={roomAgentAction?.label}
                                  loadResources={loadConnectorResources}
                                />
                              );
                            })}
                            {onSetConnectorTier && (
                              <div style={{ position: 'relative' }}>
                                <button
                                  type="button"
                                  onMouseDown={(e) => e.stopPropagation()}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setAddingConnectorRoom((prev) =>
                                      prev === room.key ? null : room.key
                                    );
                                  }}
                                  style={addPillStyle}
                                >
                                  <Plus size={11} aria-hidden /> Connector
                                </button>
                                {addingConnectorRoom === room.key && (
                                  <div
                                    role="dialog"
                                    aria-label="Add connector to room"
                                    onMouseDown={(e) => e.stopPropagation()}
                                    onClick={(e) => e.stopPropagation()}
                                    style={{
                                      position: 'absolute',
                                      top: 32,
                                      left: 0,
                                      zIndex: 45,
                                      minWidth: 190,
                                      padding: 6,
                                      borderRadius: 12,
                                      border: '1px solid var(--sw-border, rgba(27,24,23,0.14))',
                                      background: 'var(--sw-popover, #ffffff)',
                                      color: 'var(--sw-popover-foreground, #1b1817)',
                                      boxShadow: '0 14px 36px rgba(27, 24, 23, 0.16)',
                                      display: 'flex',
                                      flexDirection: 'column',
                                      gap: 2,
                                    }}
                                  >
                                    {connectorChoices
                                      .filter(
                                        (opt) =>
                                          !room.connectors.some((c) => c.service === opt.service)
                                      )
                                      .map((opt) => (
                                        <button
                                          key={opt.service}
                                          type="button"
                                          onClick={() => {
                                            setAddingConnectorRoom(null);
                                            onSetConnectorTier(room.key, opt.service, 'read');
                                            setOpenConnector({
                                              roomKey: room.key,
                                              service: opt.service,
                                              anchor: 'pill',
                                            });
                                          }}
                                          style={{
                                            display: 'flex',
                                            alignItems: 'center',
                                            gap: 8,
                                            width: '100%',
                                            padding: '6px 8px',
                                            border: 'none',
                                            borderRadius: 8,
                                            background: 'transparent',
                                            color: 'inherit',
                                            fontSize: 12.5,
                                            textAlign: 'left',
                                            cursor: 'pointer',
                                          }}
                                        >
                                          {renderConnectorLogo
                                            ? renderConnectorLogo(opt.service, 16)
                                            : null}
                                          <span>{opt.label ?? opt.service}</span>
                                        </button>
                                      ))}
                                    {connectorChoices.every((opt) =>
                                      room.connectors.some((c) => c.service === opt.service)
                                    ) && (
                                      <div
                                        style={{
                                          padding: '6px 8px',
                                          fontSize: 11.5,
                                          opacity: 0.65,
                                        }}
                                      >
                                        All listed connectors attached.
                                      </div>
                                    )}
                                  </div>
                                )}
                              </div>
                            )}
                          </>
                        )}
                      </div>
                    </div>
                  )}

                  {/* Optional Row 6: Docs (shown only when present) */}
                  {room.docs.length > 0 && (
                    <div style={rowStyle}>
                      <span style={rowLabelStyle}>Docs</span>
                      <div style={rowValueStyle}>
                        {room.docs.map((doc, idx) => {
                          const isDocOpen =
                            previewDoc?.roomKey === room.key && previewDoc.index === idx;
                          return (
                            <div key={doc.name} style={{ position: 'relative' }}>
                              <button
                                type="button"
                                onClick={() =>
                                  setPreviewDoc(
                                    isDocOpen ? null : { roomKey: room.key, index: idx }
                                  )
                                }
                                style={pillStyle}
                              >
                                <FileText size={12} aria-hidden />
                                {doc.name}
                              </button>
                              {isDocOpen && (
                                <div
                                  role="dialog"
                                  aria-label={`Document ${doc.name}`}
                                  onClick={(e) => e.stopPropagation()}
                                  style={widePopoverStyle}
                                >
                                  <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 6 }}>
                                    {doc.name}
                                  </div>
                                  <pre
                                    style={{
                                      margin: 0,
                                      padding: 10,
                                      borderRadius: 8,
                                      background: 'var(--sw-muted, #f6f4f0)',
                                      fontSize: 11.5,
                                      lineHeight: 1.45,
                                      whiteSpace: 'pre-wrap',
                                      overflowWrap: 'anywhere',
                                      wordBreak: 'break-word',
                                      maxHeight: 240,
                                      overflow: 'auto',
                                    }}
                                  >
                                    {doc.template || doc.description || 'Empty document template.'}
                                  </pre>
                                  <div style={{ marginTop: 8, textAlign: 'right' }}>
                                    <button
                                      type="button"
                                      onClick={() => setPreviewDoc(null)}
                                      style={quietActionStyle}
                                    >
                                      Close
                                    </button>
                                  </div>
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}
                  {/* Compact Footer Strip: quick + Skill / + Connector when empty, plus Remove room */}
                  {((!showSkillsRow && onUpdateRoom) ||
                    (!showAccessRow && onSetConnectorTier) ||
                    (onRemoveRoom && spec.rooms.length > 1)) && (
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        flexWrap: 'wrap',
                        paddingTop: 8,
                      }}
                    >
                      <div
                        style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}
                      >
                        {!showSkillsRow && onUpdateRoom && (
                          <button
                            type="button"
                            onClick={() => setAddingSkillRoom(room.key)}
                            style={addPillStyle}
                          >
                            <Plus size={11} aria-hidden /> Skill
                          </button>
                        )}
                        {!showAccessRow && onSetConnectorTier && (
                          <button
                            type="button"
                            onMouseDown={(e) => e.stopPropagation()}
                            onClick={(e) => {
                              e.stopPropagation();
                              setAddingConnectorRoom(room.key);
                            }}
                            style={addPillStyle}
                          >
                            <Plus size={11} aria-hidden /> Connector
                          </button>
                        )}
                      </div>
                      {onRemoveRoom && spec.rooms.length > 1 && (
                        <button
                          type="button"
                          onClick={() => onRemoveRoom(room.key)}
                          style={{
                            ...quietActionStyle,
                            color: 'var(--sw-destructive, #dc2626)',
                            display: 'inline-flex',
                            alignItems: 'center',
                            gap: 4,
                            fontSize: 11.5,
                          }}
                        >
                          <Trash2 size={11} aria-hidden /> Remove room
                        </button>
                      )}
                    </div>
                  )}
                </div>
              )}
            </section>

            {outboundHandoff && (
              <HandoffPill
                handoff={outboundHandoff}
                active={
                  activeHandoffKey === `${outboundHandoff.from_room}->${outboundHandoff.to_room}`
                }
                onRemove={
                  onRemoveHandoff
                    ? () => onRemoveHandoff(outboundHandoff.from_room, outboundHandoff.to_room)
                    : undefined
                }
              />
            )}
          </div>
        );
      })}

      {onAddRoom && (
        <div style={{ marginTop: 12, display: 'flex', justifyContent: 'center' }}>
          <button type="button" onClick={onAddRoom} style={addPillStyle}>
            <Plus size={13} aria-hidden /> Add room
          </button>
        </div>
      )}
    </div>
  );
}

const rowStyle: React.CSSProperties = {
  display: 'flex',
  alignItems: 'flex-start',
  gap: 12,
  padding: '9px 0',
  borderBottom: '1px solid var(--sw-border, rgba(27,24,23,0.06))',
};

const rowLabelStyle: React.CSSProperties = {
  width: 68,
  flexShrink: 0,
  fontSize: 12,
  fontWeight: 500,
  opacity: 0.62,
  paddingTop: 3,
};

const rowValueStyle: React.CSSProperties = {
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: 6,
  minWidth: 0,
};

const pillStyle: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 5,
  padding: '4px 10px',
  borderRadius: 999,
  border: '1px solid var(--sw-border, rgba(27,24,23,0.12))',
  background: 'var(--sw-card, #ffffff)',
  fontSize: 12,
  cursor: 'pointer',
  maxWidth: '100%',
  overflowWrap: 'anywhere',
};

const addPillStyle: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 4,
  padding: '4px 10px',
  borderRadius: 999,
  border: '1px dashed var(--sw-border, rgba(27,24,23,0.2))',
  background: 'transparent',
  fontSize: 12,
  cursor: 'pointer',
  opacity: 0.82,
};

const inlinePopoverStyle: React.CSSProperties = {
  position: 'absolute',
  top: 34,
  left: 0,
  zIndex: 45,
  width: 280,
  maxWidth: 'calc(100vw - 48px)',
  padding: 13,
  borderRadius: 14,
  border: '1px solid var(--sw-border, rgba(27,24,23,0.14))',
  background: 'var(--sw-popover, #ffffff)',
  color: 'var(--sw-popover-foreground, #1b1817)',
  boxShadow: '0 16px 40px rgba(27, 24, 23, 0.16)',
  overflow: 'hidden',
};

const widePopoverStyle: React.CSSProperties = {
  ...inlinePopoverStyle,
  width: 390,
  maxWidth: 'min(390px, calc(100vw - 48px))',
  padding: 14,
};

const inputStyle: React.CSSProperties = {
  width: '100%',
  marginTop: 4,
  padding: '5px 8px',
  borderRadius: 8,
  border: '1px solid var(--sw-border, rgba(27,24,23,0.18))',
  background: 'var(--sw-card, #ffffff)',
  fontSize: 12,
};

const quietActionStyle: React.CSSProperties = {
  border: 'none',
  background: 'transparent',
  fontSize: 12,
  fontWeight: 500,
  cursor: 'pointer',
  padding: '3px 6px',
};
