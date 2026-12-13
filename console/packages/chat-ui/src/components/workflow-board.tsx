import { ChevronDown, ChevronRight, FileText, Lock, Pencil, Plus, Trash2, X } from "lucide-react";
import { type ReactNode, useState } from "react";
import type {
  ConnectorStatusView,
  ConnectorTier,
  WorkflowAgentSpec,
  WorkflowConnectorResourcesView,
  WorkflowRoomSpec,
  WorkflowSpec,
  WorkflowTriggerSpec,
} from "../model/workflow-types";
import { ConnectorLogoOrb } from "./connector-logo-orb";
import { HandoffPill } from "./handoff-pill";

const PROVIDERS = ["claude", "codex", "gemini"] as const;

export interface WorkflowBoardProps {
  spec: WorkflowSpec;
  connectors?: readonly ConnectorStatusView[];
  isSandbox?: boolean;
  activeHandoffKey?: string | null;
  renderConnectorLogo?: (service: string, size: number) => ReactNode;
  onSetConnectorTier?: (roomKey: string, service: string, tier: ConnectorTier, scope?: string) => void;
  onRemoveConnector?: (roomKey: string, service: string) => void;
  onConnectService?: (service: string) => void;
  loadConnectorResources?: (service: string) => Promise<WorkflowConnectorResourcesView>;
  onUpdateRoom?: (roomKey: string, updated: WorkflowRoomSpec) => void;
  onRemoveRoom?: (roomKey: string) => void;
  onRemoveHandoff?: (fromRoom: string, toRoom: string) => void;
  onAddRoom?: () => void;
}

function triggerLabel(trigger: WorkflowTriggerSpec): string {
  if (trigger.label) return trigger.label;
  if (trigger.kind === "url_pattern" && trigger.pattern) {
    return `URL · ${trigger.pattern.replaceAll("_", " ")}`;
  }
  if (trigger.kind === "reaction" && trigger.emojis?.length) {
    return `Reaction · ${trigger.emojis.join(" ")}`;
  }
  if (trigger.kind === "schedule" && trigger.cron) {
    return `Schedule · ${trigger.cron}`;
  }
  return trigger.kind;
}

function providerLabel(provider: string): string {
  if (provider === "claude") return "Claude";
  if (provider === "codex") return "Codex";
  if (provider === "gemini") return "Gemini";
  return provider;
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
  isSandbox = true,
  activeHandoffKey = null,
  renderConnectorLogo,
  onSetConnectorTier,
  onRemoveConnector,
  onConnectService,
  loadConnectorResources,
  onUpdateRoom,
  onRemoveRoom,
  onRemoveHandoff,
  onAddRoom,
}: WorkflowBoardProps) {
  const [expandedKey, setExpandedKey] = useState<string>(spec.rooms[0]?.key ?? "");
  const [editingAgent, setEditingAgent] = useState<{
    roomKey: string;
    index: number;
  } | null>(null);
  const [editingSkill, setEditingSkill] = useState<{
    roomKey: string;
    index: number;
  } | null>(null);
  const [editingBehaviorRoom, setEditingBehaviorRoom] = useState<string | null>(null);
  const [behaviorDraft, setBehaviorDraft] = useState("");
  const [previewDoc, setPreviewDoc] = useState<{
    roomKey: string;
    index: number;
  } | null>(null);
  const [addingSkillRoom, setAddingSkillRoom] = useState<string | null>(null);
  const [newSkillId, setNewSkillId] = useState("");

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
          provider: "claude",
          auto_approve: false,
          addressing: "room",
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
    onUpdateRoom(room.key, {
      ...room,
      skills: room.skills.filter((_, i) => i !== idx),
    });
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
    setNewSkillId("");
    setAddingSkillRoom(null);
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 0 }}>
      {spec.rooms.map((room, roomIndex) => {
        const isExpanded = spec.rooms.length === 1 || expandedKey === room.key;
        const outboundHandoff = spec.handoffs.find(
          (h) => h.from_room === room.key && h.to_room === spec.rooms[roomIndex + 1]?.key,
        );
        const agentCount = room.agents.length;
        const skillCount = room.skills.length;

        return (
          <div key={room.key}>
            <section
              aria-label={`Room ${room.name}`}
              style={{
                borderRadius: 16,
                border: "1px solid var(--sw-border, rgba(27,24,23,0.1))",
                background: "var(--sw-card, #ffffff)",
                boxShadow: "0 6px 24px rgba(27, 24, 23, 0.045)",
                overflow: "visible",
              }}
            >
              {/* Room Card Header */}
              <div
                onClick={() => {
                  if (spec.rooms.length > 1) {
                    setExpandedKey(isExpanded ? "" : room.key);
                  }
                }}
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 12,
                  padding: "14px 16px",
                  cursor: spec.rooms.length > 1 ? "pointer" : "default",
                }}
              >
                <div style={{ minWidth: 0, flex: 1 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    {spec.rooms.length > 1 &&
                      (isExpanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />)}
                    <span style={{ fontSize: 15, fontWeight: 600 }}>{room.name}</span>
                    {room.require_private && (
                      <Lock
                        size={13}
                        aria-label="Private channel required"
                        style={{ opacity: 0.65 }}
                      />
                    )}
                    {!isExpanded && (
                      <span style={{ fontSize: 12, opacity: 0.6, marginLeft: 4 }}>
                        {agentCount} {agentCount === 1 ? "agent" : "agents"} · {skillCount}{" "}
                        {skillCount === 1 ? "skill" : "skills"}
                      </span>
                    )}
                  </div>
                  {room.role && (
                    <div
                      style={{
                        fontSize: 12.5,
                        opacity: 0.72,
                        marginTop: 3,
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: isExpanded ? "normal" : "nowrap",
                      }}
                    >
                      {room.role}
                    </div>
                  )}
                </div>

                {/* Silent Connector Logo Orbs */}
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
                  {room.connectors.map((conn) => (
                    <ConnectorLogoOrb
                      key={conn.service}
                      service={conn.service}
                      tier={conn.tier}
                      scope={conn.scope}
                      status={statusByService.get(conn.service)}
                      isSandbox={isSandbox}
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
                      loadResources={loadConnectorResources}
                    />
                  ))}
                </div>
              </div>

              {/* Expanded 5 Hairline Rows (+ optional Docs) */}
              {isExpanded && (
                <div
                  style={{
                    borderTop: "1px solid var(--sw-border, rgba(27,24,23,0.08))",
                    padding: "4px 16px 12px",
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
                          <div key={`${agent.name}-${idx}`} style={{ position: "relative" }}>
                            <button
                              type="button"
                              onClick={() =>
                                setEditingAgent(
                                  isPopOpen ? null : { roomKey: room.key, index: idx },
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
                                <label style={{ display: "block", fontSize: 11.5, marginBottom: 6 }}>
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
                                <div style={{ fontSize: 11.5, marginBottom: 4 }}>Provider</div>
                                <div style={{ display: "flex", gap: 4, marginBottom: 8 }}>
                                  {PROVIDERS.map((p) => (
                                    <button
                                      key={p}
                                      type="button"
                                      onClick={() => updateAgent(room, idx, { provider: p })}
                                      style={{
                                        ...pillStyle,
                                        fontWeight: agent.provider === p ? 600 : 400,
                                        background:
                                          agent.provider === p
                                            ? "var(--sw-muted, #f6f4f0)"
                                            : "transparent",
                                      }}
                                    >
                                      {providerLabel(p)}
                                    </button>
                                  ))}
                                </div>
                                <label
                                  style={{
                                    display: "flex",
                                    alignItems: "center",
                                    gap: 6,
                                    fontSize: 11.5,
                                    marginBottom: 8,
                                    cursor: "pointer",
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
                                <div style={{ display: "flex", justifyContent: "space-between" }}>
                                  <button
                                    type="button"
                                    onClick={() => removeAgent(room, idx)}
                                    style={{
                                      ...quietActionStyle,
                                      color: "var(--sw-destructive, #dc2626)",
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
                        <button
                          type="button"
                          onClick={() => addAgent(room)}
                          style={addPillStyle}
                        >
                          <Plus size={12} aria-hidden /> Agent
                        </button>
                      )}
                    </div>
                  </div>

                  {/* Row 2: When (Triggers) */}
                  <div style={rowStyle}>
                    <span style={rowLabelStyle}>When</span>
                    <div style={rowValueStyle}>
                      {room.triggers.length === 0 ? (
                        <span style={{ fontSize: 12.5, opacity: 0.6 }}>
                          When mentioned or handed off
                        </span>
                      ) : (
                        room.triggers.map((trigger, idx) => (
                          <span
                            key={`${trigger.kind}-${idx}`}
                            style={{ ...pillStyle, cursor: "default" }}
                          >
                            {triggerLabel(trigger)}
                            {onUpdateRoom && (
                              <button
                                type="button"
                                aria-label={`Remove trigger ${triggerLabel(trigger)}`}
                                title="Remove trigger"
                                onClick={() => removeTrigger(room, idx)}
                                style={{
                                  border: "none",
                                  background: "transparent",
                                  padding: 0,
                                  marginLeft: 2,
                                  display: "inline-flex",
                                  alignItems: "center",
                                  cursor: "pointer",
                                  opacity: 0.55,
                                  color: "inherit",
                                }}
                              >
                                <X size={11} aria-hidden />
                              </button>
                            )}
                          </span>
                        ))
                      )}
                    </div>
                  </div>

                  {/* Row 3: Skills */}
                  <div style={rowStyle}>
                    <span style={rowLabelStyle}>Skills</span>
                    <div style={rowValueStyle}>
                      {room.skills.map((skill, idx) => {
                        const isPopOpen =
                          editingSkill?.roomKey === room.key && editingSkill.index === idx;
                        return (
                          <div key={skill.id} style={{ position: "relative" }}>
                            <button
                              type="button"
                              onClick={() =>
                                setEditingSkill(
                                  isPopOpen ? null : { roomKey: room.key, index: idx },
                                )
                              }
                              style={pillStyle}
                            >
                              {skill.id}
                            </button>
                            {isPopOpen && (
                              <div
                                role="dialog"
                                aria-label={`Skill ${skill.id}`}
                                style={inlinePopoverStyle}
                              >
                                <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                                  {skill.id}
                                </div>
                                <div style={{ fontSize: 11.5, opacity: 0.72, marginBottom: 8 }}>
                                  {Object.keys(skill.overrides).length > 0
                                    ? JSON.stringify(skill.overrides)
                                    : "Using default skill rules."}
                                </div>
                                <div style={{ display: "flex", justifyContent: "space-between" }}>
                                  <button
                                    type="button"
                                    onClick={() => removeSkill(room, idx)}
                                    style={{
                                      ...quietActionStyle,
                                      color: "var(--sw-destructive, #dc2626)",
                                    }}
                                  >
                                    Remove
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => setEditingSkill(null)}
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
                      {addingSkillRoom === room.key ? (
                        <div style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                          <input
                            type="text"
                            placeholder="skill-id"
                            value={newSkillId}
                            onChange={(e) => setNewSkillId(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter") commitNewSkill(room);
                              if (e.key === "Escape") setAddingSkillRoom(null);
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

                  {/* Row 4: Behavior */}
                  <div style={rowStyle}>
                    <span style={rowLabelStyle}>Behavior</span>
                    <div style={{ ...rowValueStyle, justifyContent: "space-between", flex: 1 }}>
                      {editingBehaviorRoom === room.key && onUpdateRoom ? (
                        <div style={{ display: "flex", flexDirection: "column", gap: 6, width: "100%" }}>
                          <textarea
                            aria-label={`Instructions for ${room.name}`}
                            rows={3}
                            value={behaviorDraft}
                            onChange={(e) => setBehaviorDraft(e.target.value)}
                            style={{
                              ...inputStyle,
                              marginTop: 0,
                              resize: "vertical",
                              fontFamily: "inherit",
                              lineHeight: 1.45,
                            }}
                          />
                          <div style={{ display: "flex", justifyContent: "flex-end", gap: 6 }}>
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
                        <>
                          <div style={{ display: "flex", alignItems: "center", gap: 6, flex: 1, minWidth: 160 }}>
                            <span style={{ fontSize: 12.5 }}>
                              {room.role || "No instructions set yet."}
                            </span>
                            {onUpdateRoom && (
                              <button
                                type="button"
                                aria-label={`Edit behavior for ${room.name}`}
                                title="Edit room instructions"
                                onClick={() => {
                                  setBehaviorDraft(room.role ?? "");
                                  setEditingBehaviorRoom(room.key);
                                }}
                                style={{
                                  border: "none",
                                  background: "transparent",
                                  cursor: "pointer",
                                  opacity: 0.52,
                                  padding: 2,
                                  color: "inherit",
                                  display: "inline-flex",
                                }}
                              >
                                <Pencil size={11} aria-hidden />
                              </button>
                            )}
                          </div>
                          {onUpdateRoom && (
                            <label
                              style={{
                                display: "inline-flex",
                                alignItems: "center",
                                gap: 5,
                                fontSize: 11.5,
                                opacity: 0.78,
                                cursor: "pointer",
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
                          )}
                        </>
                      )}
                    </div>
                  </div>

                  {/* Row 5: Access */}
                  <div style={rowStyle}>
                    <span style={rowLabelStyle}>Access</span>
                    <div style={rowValueStyle}>
                      {room.connectors.length === 0 ? (
                        <span style={{ fontSize: 12.5, opacity: 0.6 }}>No connectors attached</span>
                      ) : (
                        room.connectors.map((conn) => {
                          const st = statusByService.get(conn.service);
                          return (
                            <span key={conn.service} style={{ ...pillStyle, cursor: "default" }}>
                              {conn.service}: {conn.tier}
                              {conn.scope ? ` · ${conn.scope}` : ""}
                              {st?.dry_run && conn.tier !== "off" ? " · Sample data" : ""}
                            </span>
                          );
                        })
                      )}
                    </div>
                  </div>

                  {/* Optional Row 6: Docs (shown only when present) */}
                  {room.docs.length > 0 && (
                    <div style={rowStyle}>
                      <span style={rowLabelStyle}>Docs</span>
                      <div style={rowValueStyle}>
                        {room.docs.map((doc, idx) => {
                          const isDocOpen =
                            previewDoc?.roomKey === room.key && previewDoc.index === idx;
                          return (
                            <div key={doc.name} style={{ position: "relative" }}>
                              <button
                                type="button"
                                onClick={() =>
                                  setPreviewDoc(
                                    isDocOpen ? null : { roomKey: room.key, index: idx },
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
                                  style={inlinePopoverStyle}
                                >
                                  <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                                    {doc.name}
                                  </div>
                                  <pre
                                    style={{
                                      margin: 0,
                                      padding: 8,
                                      borderRadius: 8,
                                      background: "var(--sw-muted, #f6f4f0)",
                                      fontSize: 11,
                                      whiteSpace: "pre-wrap",
                                      maxHeight: 140,
                                      overflow: "auto",
                                    }}
                                  >
                                    {doc.template || doc.description || "Empty document template."}
                                  </pre>
                                  <div style={{ marginTop: 8, textAlign: "right" }}>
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
                  {onRemoveRoom && spec.rooms.length > 1 && (
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "flex-end",
                        paddingTop: 8,
                      }}
                    >
                      <button
                        type="button"
                        onClick={() => onRemoveRoom(room.key)}
                        style={{
                          ...quietActionStyle,
                          color: "var(--sw-destructive, #dc2626)",
                          display: "inline-flex",
                          alignItems: "center",
                          gap: 4,
                          fontSize: 11.5,
                        }}
                      >
                        <Trash2 size={11} aria-hidden /> Remove room
                      </button>
                    </div>
                  )}
                </div>
              )}
            </section>

            {outboundHandoff && (
              <HandoffPill
                handoff={outboundHandoff}
                active={activeHandoffKey === `${outboundHandoff.from_room}->${outboundHandoff.to_room}`}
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
        <div style={{ marginTop: 12, display: "flex", justifyContent: "center" }}>
          <button type="button" onClick={onAddRoom} style={addPillStyle}>
            <Plus size={13} aria-hidden /> Add room
          </button>
        </div>
      )}
    </div>
  );
}

const rowStyle: React.CSSProperties = {
  display: "flex",
  alignItems: "flex-start",
  gap: 12,
  padding: "9px 0",
  borderBottom: "1px solid var(--sw-border, rgba(27,24,23,0.06))",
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
  display: "flex",
  flexWrap: "wrap",
  alignItems: "center",
  gap: 6,
  minWidth: 0,
};

const pillStyle: React.CSSProperties = {
  display: "inline-flex",
  alignItems: "center",
  gap: 5,
  padding: "4px 10px",
  borderRadius: 999,
  border: "1px solid var(--sw-border, rgba(27,24,23,0.12))",
  background: "var(--sw-card, #ffffff)",
  fontSize: 12,
  cursor: "pointer",
};

const addPillStyle: React.CSSProperties = {
  display: "inline-flex",
  alignItems: "center",
  gap: 4,
  padding: "4px 10px",
  borderRadius: 999,
  border: "1px dashed var(--sw-border, rgba(27,24,23,0.2))",
  background: "transparent",
  fontSize: 12,
  cursor: "pointer",
  opacity: 0.82,
};

const inlinePopoverStyle: React.CSSProperties = {
  position: "absolute",
  top: 32,
  left: 0,
  zIndex: 45,
  width: 240,
  padding: 12,
  borderRadius: 12,
  border: "1px solid var(--sw-border, rgba(27,24,23,0.14))",
  background: "var(--sw-popover, #ffffff)",
  color: "var(--sw-popover-foreground, #1b1817)",
  boxShadow: "0 14px 36px rgba(27, 24, 23, 0.16)",
};

const inputStyle: React.CSSProperties = {
  width: "100%",
  marginTop: 4,
  padding: "5px 8px",
  borderRadius: 8,
  border: "1px solid var(--sw-border, rgba(27,24,23,0.18))",
  background: "var(--sw-card, #ffffff)",
  fontSize: 12,
};

const quietActionStyle: React.CSSProperties = {
  border: "none",
  background: "transparent",
  fontSize: 12,
  fontWeight: 500,
  cursor: "pointer",
  padding: "3px 6px",
};
