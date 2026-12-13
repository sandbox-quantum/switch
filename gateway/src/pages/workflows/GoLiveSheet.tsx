import type {
  RoomChannelBinding,
  WorkflowDetailView,
} from "@switch-console/chat-ui/model/workflow-types";
import { CheckCircle2, ChevronDown, ChevronRight, Lock, Plug, Sparkles, X } from "lucide-react";
import { useEffect, useState } from "react";
import BrandTile from "../../components/connectors/BrandTile";
import { type BridgeDetail, fetchBridges } from "../../data/api";

type RoomDestinationDraft =
  | { mode: "switch" }
  | {
      mode: "create";
      bridgeId: string;
      channelType: "channel_public" | "channel_private";
    }
  | {
      mode: "existing";
      bridgeId: string;
      channelType: "channel_public" | "channel_private";
      externalChannelId: string;
    };

function bridgeKindLabel(bridgeType: string): string {
  const known: Record<string, string> = {
    slack: "Slack",
    discord: "Discord",
    mattermost: "Mattermost",
    teams: "Teams",
    telegram: "Telegram",
  };
  return known[bridgeType.toLowerCase()] ?? bridgeType;
}

export interface GoLiveSheetProps {
  workflow: WorkflowDetailView;
  busy: boolean;
  error: string | null;
  onClose: () => void;
  onConnectService: (service: string) => void;
  onPromote: (opts: {
    channelBindings: Record<string, RoomChannelBinding>;
    saveAsTemplate: boolean;
    templateName: string | null;
  }) => void;
}

function serviceDisplayName(slug: string): string {
  const known: Record<string, string> = {
    github: "GitHub",
    pagerduty: "PagerDuty",
    datadog: "Datadog",
    notion: "Notion",
    linear: "Linear",
    sentry: "Sentry",
  };
  if (known[slug]) return known[slug];
  return slug
    .split("-")
    .map((part) => (part ? part[0].toUpperCase() + part.slice(1) : ""))
    .join(" ");
}

export function GoLiveSheet({
  workflow,
  busy,
  error,
  onClose,
  onConnectService,
  onPromote,
}: GoLiveSheetProps) {
  const [saveAsTemplate, setSaveAsTemplate] = useState(false);
  const [templateName, setTemplateName] = useState(workflow.title);
  const [showRuntime, setShowRuntime] = useState(false);
  const [bridges, setBridges] = useState<BridgeDetail[]>([]);
  const [destinations, setDestinations] = useState<Record<string, RoomDestinationDraft>>({});

  useEffect(() => {
    let cancelled = false;
    fetchBridges()
      .then((list) => {
        if (!cancelled && Array.isArray(list)) {
          setBridges(list.filter((b) => b.status !== "error"));
        }
      })
      .catch(() => {
        if (!cancelled) setBridges([]);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const activeConnectors = workflow.connectors.filter((c) =>
    workflow.spec.rooms.some((r) =>
      r.connectors.some((rc) => rc.service === c.service && rc.tier !== "off"),
    ),
  );
  const missingConnectors = activeConnectors.filter((c) => !c.connected);

  const missingChannelIds = workflow.spec.rooms.some((room) => {
    const dest = destinations[room.key];
    return dest?.mode === "existing" && dest.externalChannelId.trim().length === 0;
  });
  const canPromote = missingConnectors.length === 0 && !missingChannelIds && !busy;

  const buildChannelBindings = (): Record<string, RoomChannelBinding> => {
    const out: Record<string, RoomChannelBinding> = {};
    for (const room of workflow.spec.rooms) {
      const dest = destinations[room.key];
      if (!dest || dest.mode === "switch") continue;
      const channelType = room.require_private ? "channel_private" : dest.channelType;
      if (dest.mode === "create") {
        out[room.key] = {
          bridge_id: dest.bridgeId,
          channel_type: channelType,
          external_channel_id: null,
        };
      } else if (dest.mode === "existing" && dest.externalChannelId.trim()) {
        out[room.key] = {
          bridge_id: dest.bridgeId,
          channel_type: channelType,
          external_channel_id: dest.externalChannelId.trim(),
        };
      }
    }
    return out;
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Clean up and Go Live"
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 120,
        background: "rgba(27, 24, 23, 0.36)",
        backdropFilter: "blur(6px)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 20,
      }}
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "100%",
          maxWidth: 520,
          maxHeight: "90vh",
          overflowY: "auto",
          borderRadius: 20,
          border: "1px solid var(--sw-border)",
          background: "var(--sw-card)",
          color: "var(--sw-foreground)",
          boxShadow: "0 24px 64px rgba(27, 24, 23, 0.22)",
          padding: 22,
        }}
      >
        <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 12 }}>
          <div>
            <h2 style={{ margin: 0, fontSize: 19, fontWeight: 600 }}>Clean up &amp; Go Live</h2>
            <p style={{ margin: "4px 0 0", fontSize: 13, opacity: 0.72 }}>
              Clears sandbox test chatter, turns off Sample data, and posts each room&apos;s kickoff message.
            </p>
          </div>
          <button
            type="button"
            aria-label="Close Go Live sheet"
            onClick={onClose}
            style={{
              border: "none",
              background: "transparent",
              cursor: "pointer",
              padding: 4,
              opacity: 0.7,
            }}
          >
            <X size={18} />
          </button>
        </div>

        {/* Section 1: Connectors */}
        <div style={{ marginTop: 18 }}>
          <div style={{ fontSize: 12, fontWeight: 600, opacity: 0.65, marginBottom: 8 }}>
            Connectors
          </div>
          {activeConnectors.length === 0 ? (
            <div style={sheetBoxStyle}>No external connectors required.</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {activeConnectors.map((conn) => (
                <div
                  key={conn.service}
                  style={{
                    ...sheetBoxStyle,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                    <BrandTile slug={conn.service} name={conn.service} size={30} />
                    <div>
                      <div style={{ fontSize: 13, fontWeight: 600 }}>
                        {serviceDisplayName(conn.service)}
                      </div>
                      <div style={{ fontSize: 11.5, opacity: 0.7 }}>
                        {conn.connected
                          ? `${conn.external_identity || "Connected"} · ${conn.ceiling === "read" ? "Read-only limit" : "Read & Write limit"}`
                          : "Not connected yet — required to go live"}
                      </div>
                    </div>
                  </div>
                  {conn.connected ? (
                    <span
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 4,
                        fontSize: 12,
                        color: "var(--sw-success)",
                        fontWeight: 500,
                      }}
                    >
                      <CheckCircle2 size={14} aria-hidden /> Ready
                    </span>
                  ) : (
                    <button
                      type="button"
                      onClick={() => onConnectService(conn.service)}
                      style={{
                        height: 30,
                        padding: "0 12px",
                        borderRadius: 999,
                        border: "1px solid var(--sw-border)",
                        background: "var(--sw-card)",
                        fontSize: 12,
                        fontWeight: 600,
                        cursor: "pointer",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 5,
                      }}
                    >
                      <Plug size={12} aria-hidden /> Connect
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Section 2: Rooms & Channels */}
        <div style={{ marginTop: 18 }}>
          <div style={{ fontSize: 12, fontWeight: 600, opacity: 0.65, marginBottom: 8 }}>
            Rooms &amp; channels
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {workflow.spec.rooms.map((room) => {
              const dest = destinations[room.key] ?? { mode: "switch" as const };
              const selectValue =
                dest.mode === "switch"
                  ? "switch"
                  : `${dest.mode}:${dest.bridgeId}`;

              return (
                <div
                  key={room.key}
                  style={{
                    ...sheetBoxStyle,
                    display: "flex",
                    flexDirection: "column",
                    gap: 8,
                  }}
                >
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 10,
                      flexWrap: "wrap",
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
                      <span style={{ fontSize: 13, fontWeight: 600, whiteSpace: "nowrap" }}>
                        {room.name}
                      </span>
                      {room.require_private && (
                        <span
                          style={{
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 3,
                            fontSize: 11,
                            padding: "2px 7px",
                            borderRadius: 999,
                            background: "var(--sw-muted)",
                            whiteSpace: "nowrap",
                            flexShrink: 0,
                          }}
                        >
                          <Lock size={10} aria-hidden /> Private only
                        </span>
                      )}
                    </div>

                    {bridges.length > 0 ? (
                      <select
                        aria-label={`Destination channel for ${room.name}`}
                        value={selectValue}
                        onChange={(e) => {
                          const raw = e.target.value;
                          if (raw === "switch") {
                            setDestinations((prev) => ({
                              ...prev,
                              [room.key]: { mode: "switch" },
                            }));
                            return;
                          }
                          const [mode, bridgeId] = raw.split(":");
                          const defaultType = room.require_private
                            ? "channel_private"
                            : "channel_public";
                          if (mode === "create") {
                            setDestinations((prev) => ({
                              ...prev,
                              [room.key]: {
                                mode: "create",
                                bridgeId,
                                channelType: defaultType,
                              },
                            }));
                          } else if (mode === "existing") {
                            setDestinations((prev) => ({
                              ...prev,
                              [room.key]: {
                                mode: "existing",
                                bridgeId,
                                channelType: defaultType,
                                externalChannelId: "",
                              },
                            }));
                          }
                        }}
                        style={{
                          maxWidth: 260,
                          padding: "5px 8px",
                          borderRadius: 8,
                          border: "1px solid var(--sw-border)",
                          background: "var(--sw-card)",
                          color: "var(--sw-foreground)",
                          fontSize: 12,
                        }}
                      >
                        <option value="switch">Switch Room (attach Slack / Discord later)</option>
                        {bridges.map((b) => {
                          const canCreate =
                            b.channel_creation_supported &&
                            b.channel_creation_enabled &&
                            (!room.require_private || b.private_channels_supported !== false);
                          const label = `${bridgeKindLabel(b.bridge_type)} · ${b.display_name}`;
                          return (
                            <optgroup key={b.bridge_id} label={label}>
                              {canCreate && (
                                <option value={`create:${b.bridge_id}`}>
                                  Create new channel in {label}
                                </option>
                              )}
                              {!b.channel_ids_refused && (
                                <option value={`existing:${b.bridge_id}`}>
                                  Attach existing channel ID ({label})
                                </option>
                              )}
                            </optgroup>
                          );
                        })}
                      </select>
                    ) : (
                      <span style={{ fontSize: 12, opacity: 0.72, whiteSpace: "nowrap" }}>
                        Switch Room (attach Slack / Discord anytime)
                      </span>
                    )}
                  </div>

                  {dest.mode === "create" && !room.require_private && (
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 10,
                        fontSize: 12,
                        opacity: 0.85,
                      }}
                    >
                      <span>Channel visibility:</span>
                      <label style={{ display: "inline-flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
                        <input
                          type="radio"
                          name={`vis-${room.key}`}
                          checked={dest.channelType === "channel_public"}
                          onChange={() =>
                            setDestinations((prev) => ({
                              ...prev,
                              [room.key]: { ...dest, channelType: "channel_public" },
                            }))
                          }
                        />
                        Public
                      </label>
                      <label style={{ display: "inline-flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
                        <input
                          type="radio"
                          name={`vis-${room.key}`}
                          checked={dest.channelType === "channel_private"}
                          onChange={() =>
                            setDestinations((prev) => ({
                              ...prev,
                              [room.key]: { ...dest, channelType: "channel_private" },
                            }))
                          }
                        />
                        Private
                      </label>
                    </div>
                  )}

                  {dest.mode === "existing" && (
                    <input
                      type="text"
                      aria-label={`Channel ID for ${room.name}`}
                      value={dest.externalChannelId}
                      onChange={(e) =>
                        setDestinations((prev) => ({
                          ...prev,
                          [room.key]: { ...dest, externalChannelId: e.target.value },
                        }))
                      }
                      placeholder="Paste Slack (e.g. C01234567) or Discord channel ID"
                      style={{
                        width: "100%",
                        padding: "6px 9px",
                        borderRadius: 8,
                        border: "1px solid var(--sw-border)",
                        background: "var(--sw-card)",
                        color: "var(--sw-foreground)",
                        fontSize: 12,
                      }}
                    />
                  )}
                </div>
              );
            })}
          </div>
        </div>

        {/* Section 3: Quiet Runtime Disclosure */}
        <div style={{ marginTop: 14 }}>
          <button
            type="button"
            onClick={() => setShowRuntime((prev) => !prev)}
            style={{
              border: "none",
              background: "transparent",
              padding: 0,
              fontSize: 12,
              opacity: 0.72,
              cursor: "pointer",
              display: "inline-flex",
              alignItems: "center",
              gap: 4,
            }}
          >
            {showRuntime ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
            Runs on: Switch Cloud (Auto)
          </button>
          {showRuntime && (
            <div style={{ ...sheetBoxStyle, marginTop: 6, fontSize: 12, opacity: 0.78 }}>
              Agents automatically promote on your online cloud device or Switch Console device with zero reconfiguration.
            </div>
          )}
        </div>

        {/* Section 4: Save as Team Template */}
        <div style={{ marginTop: 16, ...sheetBoxStyle }}>
          <label
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              fontSize: 13,
              fontWeight: 500,
              cursor: "pointer",
            }}
          >
            <input
              type="checkbox"
              checked={saveAsTemplate}
              onChange={(e) => setSaveAsTemplate(e.target.checked)}
            />
            Save as Team Template
          </label>
          {saveAsTemplate && (
            <input
              type="text"
              aria-label="Team template name"
              value={templateName}
              onChange={(e) => setTemplateName(e.target.value)}
              placeholder="Template name"
              style={{
                width: "100%",
                marginTop: 8,
                padding: "7px 10px",
                borderRadius: 8,
                border: "1px solid var(--sw-border)",
                background: "var(--sw-card)",
                fontSize: 13,
              }}
            />
          )}
        </div>

        {error && (
          <div
            role="alert"
            style={{
              marginTop: 14,
              padding: "10px 12px",
              borderRadius: 10,
              background: "var(--sw-destructive-muted)",
              color: "var(--sw-destructive)",
              fontSize: 12.5,
            }}
          >
            {error}
          </div>
        )}

        <div style={{ marginTop: 20, display: "flex", justifyContent: "flex-end", gap: 10 }}>
          <button
            type="button"
            onClick={onClose}
            style={{
              height: 36,
              padding: "0 16px",
              borderRadius: 999,
              border: "1px solid var(--sw-border)",
              background: "var(--sw-card)",
              fontSize: 13,
              cursor: "pointer",
            }}
          >
            Keep testing
          </button>
          <button
            type="button"
            disabled={!canPromote}
            onClick={() =>
              onPromote({
                channelBindings: buildChannelBindings(),
                saveAsTemplate,
                templateName: saveAsTemplate ? templateName.trim() || workflow.title : null,
              })
            }
            style={{
              height: 36,
              padding: "0 18px",
              borderRadius: 999,
              border: "none",
              background: "var(--sw-primary)",
              color: "var(--sw-primary-foreground)",
              fontSize: 13,
              fontWeight: 600,
              cursor: canPromote ? "pointer" : "not-allowed",
              opacity: canPromote ? 1 : 0.45,
              display: "inline-flex",
              alignItems: "center",
              gap: 6,
            }}
          >
            <Sparkles size={14} aria-hidden />
            {busy ? "Going live..." : "Clean up & Go Live"}
          </button>
        </div>
      </div>
    </div>
  );
}

const sheetBoxStyle: React.CSSProperties = {
  padding: "10px 12px",
  borderRadius: 12,
  border: "1px solid var(--sw-border)",
  background: "var(--sw-muted)",
  fontSize: 12.5,
};
