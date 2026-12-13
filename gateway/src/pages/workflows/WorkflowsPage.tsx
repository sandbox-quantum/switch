import { WorkflowBoard } from "@switch-console/chat-ui/components/workflow-board";
import type {
  ConnectorTier,
  RoomChannelBinding,
  SandboxEventResult,
  WorkflowDetailView,
  WorkflowRoomSpec,
  WorkflowSpec,
  WorkflowSummaryView,
} from "@switch-console/chat-ui/model/workflow-types";
import {
  ArrowLeft,
  ArrowUp,
  Code,
  Eraser,
  FlaskConical,
  GitBranch,
  Play,
  RefreshCw,
  Sparkles,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router";
import BrandTile from "../../components/connectors/BrandTile";
import {
  WorkflowApiError,
  applyWorkflowForkToLive,
  createWorkflow,
  forkWorkflowSandbox,
  getWorkflow,
  injectSandboxEvent,
  listWorkflows,
  patchWorkflow,
  promoteWorkflow,
  setWorkflowConnector,
  sweepWorkflowSandbox,
} from "../../data/workflowsApi";
import { GoLiveSheet } from "./GoLiveSheet";
import { WORKFLOW_STARTERS, type WorkflowStarter, buildSpecFromPrompt } from "./starters";

interface BuddyTurn {
  id: string;
  role: "buddy" | "user";
  text: string;
}

interface SandboxEntry {
  id: string;
  roomKey: string;
  body: string;
  matchedTriggers: string[];
  matchedHandoffs: string[];
}

export default function WorkflowsPage() {
  const { workflowId } = useParams<{ workflowId?: string }>();
  const navigate = useNavigate();

  const [workflows, setWorkflows] = useState<WorkflowSummaryView[]>([]);
  const [active, setActive] = useState<WorkflowDetailView | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [promptText, setPromptText] = useState("");
  const [paneMode, setPaneMode] = useState<"board" | "sandbox">("board");
  const [showYaml, setShowYaml] = useState(false);
  const [goLiveOpen, setGoLiveOpen] = useState(false);
  const [goLiveError, setGoLiveError] = useState<string | null>(null);

  const [buddyInput, setBuddyInput] = useState("");
  const [buddyTurns, setBuddyTurns] = useState<BuddyTurn[]>([]);

  const [sandboxRoomKey, setSandboxRoomKey] = useState<string>("");
  const [sandboxInput, setSandboxInput] = useState("");
  const [sandboxEntries, setSandboxEntries] = useState<SandboxEntry[]>([]);
  const [activeHandoffKey, setActiveHandoffKey] = useState<string | null>(null);

  const refreshList = useCallback(async () => {
    const items = await listWorkflows(false);
    setWorkflows(items);
  }, []);

  const loadWorkflow = useCallback(async (id: string) => {
    setLoading(true);
    setError(null);
    try {
      const detail = await getWorkflow(id);
      setActive(detail);
      setSandboxRoomKey(detail.spec.rooms[0]?.key ?? "");
      setBuddyTurns([
        {
          id: "intro",
          role: "buddy",
          text: `Loaded "${detail.title}" (${detail.counts.rooms} ${detail.counts.rooms === 1 ? "room" : "rooms"} · ${detail.counts.agents} ${detail.counts.agents === 1 ? "agent" : "agents"}). Tweak anything on the board or pick a quick adjustment below.`,
        },
      ]);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load workflow.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setLoading(true);
      setError(null);
      try {
        await refreshList();
        if (workflowId && !cancelled) {
          await loadWorkflow(workflowId);
        } else if (!cancelled) {
          setActive(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Could not load workflows.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [workflowId, loadWorkflow, refreshList]);

  const startFromSpec = async (spec: WorkflowSpec, sourceId?: string) => {
    setBusy(true);
    setError(null);
    try {
      const created = await createWorkflow(spec, sourceId ?? null);
      setActive(created);
      setPaneMode("board");
      setSandboxRoomKey(created.spec.rooms[0]?.key ?? "");
      setSandboxEntries([]);
      setActiveHandoffKey(null);
      setBuddyTurns([
        {
          id: "welcome",
          role: "buddy",
          text: `Draft "${created.title}" is ready in Sandbox (${created.counts.rooms} ${created.counts.rooms === 1 ? "room" : "rooms"} · ${created.counts.agents} ${created.counts.agents === 1 ? "agent" : "agents"}). Every change updates the live board and YAML in sync.`,
        },
      ]);
      await refreshList();
      navigate(`/workflows/${created.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create workflow draft.");
    } finally {
      setBusy(false);
    }
  };

  const handlePromptSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!promptText.trim() || busy) return;
    const spec = buildSpecFromPrompt(promptText);
    setPromptText("");
    await startFromSpec(spec);
  };

  const handleSetConnectorTier = async (
    roomKey: string,
    service: string,
    tier: ConnectorTier,
  ) => {
    if (!active || busy) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await setWorkflowConnector(active.id, roomKey, service, tier, {
        expectedRevision: active.revision,
      });
      setActive(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update connector tier.");
    } finally {
      setBusy(false);
    }
  };

  const handleUpdateRoom = async (roomKey: string, updatedRoom: WorkflowRoomSpec) => {
    if (!active || busy) return;
    setBusy(true);
    setError(null);
    try {
      const nextRooms = active.spec.rooms.map((r) => (r.key === roomKey ? updatedRoom : r));
      const updated = await patchWorkflow(active.id, active.revision, { rooms: nextRooms });
      setActive(updated);
    } catch (err) {
      if (err instanceof WorkflowApiError && err.code === "revision_conflict") {
        setError("This workflow changed elsewhere — refreshed to the latest version.");
        await loadWorkflow(active.id);
      } else {
        setError(err instanceof Error ? err.message : "Could not update room.");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleAddRoom = async () => {
    if (!active || busy) return;
    setBusy(true);
    setError(null);
    try {
      const idx = active.spec.rooms.length + 1;
      const newKey = `room_${idx}`;
      const prevRoom = active.spec.rooms[active.spec.rooms.length - 1];
      const newRoom: WorkflowRoomSpec = {
        key: newKey,
        name: `#stage-${idx}`,
        require_private: false,
        role: "Handles escalated follow-ups.",
        agents: [
          {
            name: `stage-${idx}-agent`,
            provider: "claude",
            auto_approve: false,
            addressing: "room",
          },
        ],
        triggers: [],
        skills: [],
        docs: [],
        roles: [],
        kickoff: `Stage ${idx} room is live.`,
        connectors: [],
      };
      const nextHandoffs = prevRoom
        ? [
            ...active.spec.handoffs,
            {
              from_room: prevRoom.key,
              to_room: newKey,
              label: "when escalated",
              deterministic_reactions: ["rotating_light"],
            },
          ]
        : active.spec.handoffs;
      const updated = await patchWorkflow(active.id, active.revision, {
        rooms: [...active.spec.rooms, newRoom],
        handoffs: nextHandoffs,
      });
      setActive(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not add room.");
    } finally {
      setBusy(false);
    }
  };

  const handleBuddyChip = async (label: string, action: () => Promise<void>) => {
    setBuddyTurns((prev) => [...prev, { id: `u-${Date.now()}`, role: "user", text: label }]);
    await action();
    setBuddyTurns((prev) => [
      ...prev,
      { id: `b-${Date.now() + 1}`, role: "buddy", text: `Updated the board: ${label}.` },
    ]);
  };

  const handleBuddySubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = buddyInput.trim();
    if (!text || !active || busy) return;
    setBuddyInput("");
    setBuddyTurns((prev) => [...prev, { id: `u-${Date.now()}`, role: "user", text }]);
    const lower = text.toLowerCase();
    if (lower.includes("private")) {
      const first = active.spec.rooms[0];
      if (first) {
        await handleUpdateRoom(first.key, { ...first, require_private: true });
      }
      setBuddyTurns((prev) => [
        ...prev,
        {
          id: `b-${Date.now() + 1}`,
          role: "buddy",
          text: "Enabled Private channel only on the primary room.",
        },
      ]);
      return;
    }
    if (lower.includes("add room") || lower.includes("escalation")) {
      await handleAddRoom();
      setBuddyTurns((prev) => [
        ...prev,
        {
          id: `b-${Date.now() + 1}`,
          role: "buddy",
          text: "Added an escalation room and linked handoff to the board.",
        },
      ]);
      return;
    }
    setBuddyTurns((prev) => [
      ...prev,
      {
        id: `b-${Date.now() + 1}`,
        role: "buddy",
        text: "Noted. You can refine any room card, logo orb, or test it live in Sandbox Room.",
      },
    ]);
  };

  const handleInjectSandbox = async (roomKey: string, body: string, reaction?: string) => {
    if (!active || busy) return;
    setBusy(true);
    setError(null);
    try {
      const res: SandboxEventResult = await injectSandboxEvent(
        active.id,
        roomKey,
        body,
        reaction ?? null,
      );
      setSandboxEntries((prev) => [
        ...prev,
        {
          id: res.message_id,
          roomKey,
          body,
          matchedTriggers: res.matched_triggers.map(
            (t) => t.pattern || t.reaction || t.kind,
          ),
          matchedHandoffs: res.matched_handoffs.map((h) => `${h.from_room}->${h.to_room}`),
        },
      ]);
      if (res.matched_handoffs[0]) {
        const h = res.matched_handoffs[0];
        setActiveHandoffKey(`${h.from_room}->${h.to_room}`);
      }
      const refreshed = await getWorkflow(active.id);
      setActive(refreshed);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not send sandbox event.");
    } finally {
      setBusy(false);
    }
  };

  const handleSweepSandbox = async () => {
    if (!active || busy) return;
    setBusy(true);
    setError(null);
    try {
      await sweepWorkflowSandbox(active.id);
      setSandboxEntries([]);
      setActiveHandoffKey(null);
      const refreshed = await getWorkflow(active.id);
      setActive(refreshed);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not sweep sandbox.");
    } finally {
      setBusy(false);
    }
  };

  const handlePromote = async (opts: {
    channelBindings: Record<string, RoomChannelBinding>;
    saveAsTemplate: boolean;
    templateName: string | null;
  }) => {
    if (!active) return;
    setBusy(true);
    setGoLiveError(null);
    try {
      const res = await promoteWorkflow(active.id, {
        ...opts,
        expectedRevision: active.revision,
      });
      setActive(res.workflow);
      setGoLiveOpen(false);
      setPaneMode("board");
      await refreshList();
    } catch (err) {
      setGoLiveError(err instanceof Error ? err.message : "Could not go live.");
    } finally {
      setBusy(false);
    }
  };

  const handleForkSandbox = async () => {
    if (!active || busy) return;
    setBusy(true);
    setError(null);
    try {
      const fork = await forkWorkflowSandbox(active.id);
      setActive(fork);
      setPaneMode("board");
      await refreshList();
      navigate(`/workflows/${fork.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not open sandbox fork.");
    } finally {
      setBusy(false);
    }
  };

  const handleApplyToLive = async () => {
    if (!active || busy) return;
    setBusy(true);
    setError(null);
    try {
      const live = await applyWorkflowForkToLive(active.id);
      setActive(live);
      setPaneMode("board");
      await refreshList();
      navigate(`/workflows/${live.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not apply changes to live.");
    } finally {
      setBusy(false);
    }
  };

  const renderConnectorLogo = (slug: string, size: number) => (
    <BrandTile slug={slug} name={slug} size={size} />
  );

  // ── View 1: Spotlight Entry View ──────────────────────────────────────────
  if (!active) {
    return (
      <div
        style={{
          minHeight: "100%",
          padding: "40px 28px 56px",
          maxWidth: 940,
          margin: "0 auto",
        }}
      >
        <div style={{ textAlign: "center", marginBottom: 32 }}>
          <h1 style={{ margin: 0, fontSize: 30, fontWeight: 700, letterSpacing: "-0.03em" }}>
            What should your agents handle?
          </h1>
          <p style={{ margin: "8px 0 0", fontSize: 14.5, opacity: 0.72 }}>
            Describe a workflow or start from a proven setup. Test in a safe Sandbox Room before going live.
          </p>
        </div>

        <form
          onSubmit={handlePromptSubmit}
          style={{
            display: "flex",
            alignItems: "center",
            gap: 10,
            maxWidth: 680,
            margin: "0 auto 36px",
            padding: "8px 10px 8px 18px",
            borderRadius: 999,
            border: "1px solid var(--sw-border)",
            background: "var(--sw-card)",
            boxShadow: "0 10px 30px rgba(27, 24, 23, 0.06)",
          }}
        >
          <input
            type="text"
            aria-label="Describe a workflow"
            value={promptText}
            onChange={(e) => setPromptText(e.target.value)}
            placeholder="e.g. Triage PagerDuty alerts and escalate SEV-1 incidents into a private room"
            style={{
              flex: 1,
              border: "none",
              outline: "none",
              background: "transparent",
              fontSize: 14,
              color: "var(--sw-foreground)",
            }}
          />
          <button
            type="submit"
            disabled={!promptText.trim() || busy}
            aria-label="Start workflow draft"
            style={{
              width: 36,
              height: 36,
              borderRadius: 999,
              border: "none",
              background: "var(--sw-primary)",
              color: "var(--sw-primary-foreground)",
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              cursor: promptText.trim() && !busy ? "pointer" : "not-allowed",
              opacity: promptText.trim() && !busy ? 1 : 0.4,
            }}
          >
            <ArrowUp size={16} />
          </button>
        </form>

        {error && (
          <div
            role="alert"
            style={{
              maxWidth: 680,
              margin: "0 auto 20px",
              padding: "10px 14px",
              borderRadius: 12,
              background: "var(--sw-destructive-muted)",
              color: "var(--sw-destructive)",
              fontSize: 13,
            }}
          >
            {error}
          </div>
        )}

        {/* 3 Logo-Led Starter Cards */}
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))",
            gap: 16,
          }}
        >
          {WORKFLOW_STARTERS.map((starter: WorkflowStarter) => {
            const roomCount = starter.spec.rooms.length;
            const agentCount = starter.spec.rooms.reduce((sum, r) => sum + r.agents.length, 0);
            return (
              <button
                key={starter.id}
                type="button"
                disabled={busy}
                onClick={() => startFromSpec(starter.spec, starter.id)}
                style={{
                  textAlign: "left",
                  padding: 18,
                  borderRadius: 16,
                  border: "1px solid var(--sw-border)",
                  background: "var(--sw-card)",
                  boxShadow: "0 6px 20px rgba(27, 24, 23, 0.04)",
                  cursor: busy ? "wait" : "pointer",
                  display: "flex",
                  flexDirection: "column",
                  gap: 10,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    {starter.logos.length > 0 ? (
                      starter.logos.map((slug) => (
                        <BrandTile key={slug} slug={slug} name={slug} size={28} />
                      ))
                    ) : (
                      <div
                        style={{
                          width: 28,
                          height: 28,
                          borderRadius: 8,
                          border: "1px dashed var(--sw-border)",
                          display: "inline-flex",
                          alignItems: "center",
                          justifyContent: "center",
                          opacity: 0.65,
                        }}
                      >
                        <GitBranch size={14} />
                      </div>
                    )}
                  </div>
                  <span style={{ fontSize: 11.5, opacity: 0.62 }}>
                    {roomCount} {roomCount === 1 ? "room" : "rooms"} · {agentCount}{" "}
                    {agentCount === 1 ? "agent" : "agents"}
                  </span>
                </div>
                <div style={{ fontSize: 15, fontWeight: 600 }}>{starter.title}</div>
                <div style={{ fontSize: 12.5, lineHeight: 1.45, opacity: 0.72 }}>
                  {starter.subtitle}
                </div>
              </button>
            );
          })}
        </div>

        {/* Saved Drafts & Live Workflows */}
        {!loading && workflows.length > 0 && (
          <div style={{ marginTop: 36 }}>
            <h2 style={{ fontSize: 14, fontWeight: 600, opacity: 0.68, marginBottom: 12 }}>
              Your workflows
            </h2>
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {workflows.map((wf) => (
                <button
                  key={wf.id}
                  type="button"
                  onClick={() => navigate(`/workflows/${wf.id}`)}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    padding: "12px 16px",
                    borderRadius: 12,
                    border: "1px solid var(--sw-border)",
                    background: "var(--sw-card)",
                    cursor: "pointer",
                    textAlign: "left",
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                    <span
                      style={{
                        width: 8,
                        height: 8,
                        borderRadius: 999,
                        background:
                          wf.lifecycle === "live"
                            ? "var(--sw-success)"
                            : "var(--sw-warning)",
                      }}
                    />
                    <span style={{ fontSize: 14, fontWeight: 600 }}>{wf.title}</span>
                    <span
                      style={{
                        fontSize: 11.5,
                        padding: "2px 8px",
                        borderRadius: 999,
                        background: "var(--sw-muted)",
                        textTransform: "capitalize",
                      }}
                    >
                      {wf.lifecycle.replace("_", " ")}
                    </span>
                  </div>
                  <span style={{ fontSize: 12, opacity: 0.68 }}>
                    {wf.counts.rooms} {wf.counts.rooms === 1 ? "room" : "rooms"} ·{" "}
                    {wf.counts.agents} {wf.counts.agents === 1 ? "agent" : "agents"}
                  </span>
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    );
  }

  // ── View 2: Split Spotlight Canvas (Board ⇄ Sandbox Room) ─────────────────
  const isSandbox = active.lifecycle !== "live";
  const matchedStarter = WORKFLOW_STARTERS.find((s) => s.id === active.source_template_id);
  const selectedSandboxRoom =
    active.spec.rooms.find((r) => r.key === sandboxRoomKey) ?? active.spec.rooms[0];

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", minHeight: 0 }}>
      {/* Top Canvas Bar */}
      <header
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 12,
          padding: "12px 20px",
          borderBottom: "1px solid var(--sw-border)",
          flexWrap: "wrap",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <button
            type="button"
            aria-label="Back to Workflows"
            onClick={() => {
              setActive(null);
              navigate("/workflows");
            }}
            style={quietBtnStyle}
          >
            <ArrowLeft size={14} /> Workflows
          </button>
          <div>
            <div style={{ fontSize: 15, fontWeight: 600 }}>{active.title}</div>
            <div style={{ fontSize: 12, opacity: 0.65 }}>
              {active.counts.rooms} {active.counts.rooms === 1 ? "room" : "rooms"} ·{" "}
              {active.counts.agents} {active.counts.agents === 1 ? "agent" : "agents"} ·{" "}
              {active.lifecycle === "live"
                ? "Live"
                : active.lifecycle === "sandbox_fork"
                  ? "Sandbox Fork"
                  : "Sandbox Draft"}
            </div>
          </div>
        </div>

        {/* Center Segmented Mode Toggle */}
        <div
          role="tablist"
          aria-label="Workspace view"
          style={{
            display: "inline-flex",
            padding: 3,
            borderRadius: 999,
            border: "1px solid var(--sw-border)",
            background: "var(--sw-muted)",
            gap: 2,
          }}
        >
          <button
            type="button"
            role="tab"
            aria-selected={paneMode === "board"}
            onClick={() => setPaneMode("board")}
            style={segBtnStyle(paneMode === "board")}
          >
            Board
          </button>
          {isSandbox && (
            <button
              type="button"
              role="tab"
              aria-selected={paneMode === "sandbox"}
              onClick={() => setPaneMode("sandbox")}
              style={segBtnStyle(paneMode === "sandbox")}
            >
              <FlaskConical size={13} aria-hidden /> Sandbox Room
            </button>
          )}
        </div>

        {/* Right Primary Actions */}
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <button
            type="button"
            onClick={() => setShowYaml((prev) => !prev)}
            style={quietBtnStyle}
          >
            <Code size={13} aria-hidden /> {showYaml ? "Hide YAML" : "YAML"}
          </button>

          {active.lifecycle === "draft" && (
            <button
              type="button"
              onClick={() => {
                setGoLiveError(null);
                setGoLiveOpen(true);
              }}
              style={solidBtnStyle}
            >
              <Sparkles size={14} aria-hidden /> Clean up &amp; Go Live
            </button>
          )}

          {active.lifecycle === "live" && (
            <button type="button" disabled={busy} onClick={handleForkSandbox} style={solidBtnStyle}>
              <FlaskConical size={14} aria-hidden /> Test change in Sandbox
            </button>
          )}

          {active.lifecycle === "sandbox_fork" && (
            <button type="button" disabled={busy} onClick={handleApplyToLive} style={solidBtnStyle}>
              <RefreshCw size={14} aria-hidden /> Apply changes to Live
            </button>
          )}
        </div>
      </header>

      {error && (
        <div
          role="alert"
          style={{
            margin: "12px 20px 0",
            padding: "10px 14px",
            borderRadius: 10,
            background: "var(--sw-destructive-muted)",
            color: "var(--sw-destructive)",
            fontSize: 12.5,
          }}
        >
          {error}
        </div>
      )}

      {/* Split Canvas Body */}
      <div
        style={{
          flex: 1,
          minHeight: 0,
          display: "grid",
          gridTemplateColumns: "minmax(280px, 360px) minmax(0, 1fr)",
          gap: 0,
        }}
      >
        {/* Left Pane: Calm Switch Buddy Co-Design Chat */}
        <aside
          aria-label="Switch Buddy"
          style={{
            borderRight: "1px solid var(--sw-border)",
            display: "flex",
            flexDirection: "column",
            padding: 16,
            gap: 12,
            overflowY: "auto",
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 600, opacity: 0.78 }}>Switch Buddy</div>

          <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 10 }}>
            {buddyTurns.map((turn) => (
              <div
                key={turn.id}
                style={{
                  alignSelf: turn.role === "user" ? "flex-end" : "flex-start",
                  maxWidth: "92%",
                  padding: "10px 12px",
                  borderRadius: 14,
                  fontSize: 13,
                  lineHeight: 1.45,
                  background: turn.role === "user" ? "var(--sw-primary)" : "var(--sw-muted)",
                  color:
                    turn.role === "user"
                      ? "var(--sw-primary-foreground)"
                      : "var(--sw-foreground)",
                }}
              >
                {turn.text}
              </div>
            ))}
          </div>

          {/* Clickable Quick Co-Design Chips */}
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            <button
              type="button"
              disabled={busy}
              onClick={() => handleBuddyChip("Add an escalation room", handleAddRoom)}
              style={chipBtnStyle}
            >
              Add an escalation room
            </button>
            {active.spec.rooms[0] && !active.spec.rooms[0].require_private && (
              <button
                type="button"
                disabled={busy}
                onClick={() =>
                  handleBuddyChip("Require private channel", async () => {
                    const first = active.spec.rooms[0];
                    if (first) {
                      await handleUpdateRoom(first.key, { ...first, require_private: true });
                    }
                  })
                }
                style={chipBtnStyle}
              >
                Require private channel
              </button>
            )}
          </div>

          <form onSubmit={handleBuddySubmit} style={{ display: "flex", gap: 6 }}>
            <input
              type="text"
              aria-label="Ask Switch Buddy to adjust this workflow"
              value={buddyInput}
              onChange={(e) => setBuddyInput(e.target.value)}
              placeholder="Ask Switch Buddy to adjust..."
              style={{
                flex: 1,
                padding: "8px 12px",
                borderRadius: 999,
                border: "1px solid var(--sw-border)",
                background: "var(--sw-card)",
                fontSize: 13,
              }}
            />
            <button
              type="submit"
              disabled={!buddyInput.trim() || busy}
              aria-label="Send to Switch Buddy"
              style={{
                width: 34,
                height: 34,
                borderRadius: 999,
                border: "none",
                background: "var(--sw-primary)",
                color: "var(--sw-primary-foreground)",
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                cursor: "pointer",
              }}
            >
              <ArrowUp size={15} />
            </button>
          </form>
        </aside>

        {/* Right Pane: Board OR Sandbox Room Switcher */}
        <main style={{ padding: 24, overflowY: "auto", minWidth: 0 }}>
          {paneMode === "board" ? (
            <div style={{ maxWidth: 680, margin: "0 auto" }}>
              <WorkflowBoard
                spec={active.spec}
                connectors={active.connectors}
                isSandbox={isSandbox}
                activeHandoffKey={activeHandoffKey}
                renderConnectorLogo={renderConnectorLogo}
                onSetConnectorTier={handleSetConnectorTier}
                onConnectService={(slug) => navigate(`/connectors/${slug}`)}
                onUpdateRoom={handleUpdateRoom}
                onAddRoom={handleAddRoom}
              />

              {showYaml && (
                <section
                  aria-label="Compiled Template v2 YAML"
                  style={{
                    marginTop: 20,
                    padding: 14,
                    borderRadius: 14,
                    border: "1px solid var(--sw-border)",
                    background: "var(--sw-card)",
                  }}
                >
                  <div style={{ fontSize: 12, fontWeight: 600, opacity: 0.65, marginBottom: 8 }}>
                    Compiled Template v2 YAML
                  </div>
                  <pre
                    style={{
                      margin: 0,
                      fontSize: 12,
                      lineHeight: 1.5,
                      overflowX: "auto",
                      whiteSpace: "pre-wrap",
                    }}
                  >
                    {active.compiled_yaml}
                  </pre>
                </section>
              )}
            </div>
          ) : (
            <div style={{ maxWidth: 720, margin: "0 auto", display: "flex", flexDirection: "column", gap: 14 }}>
              {/* Sandbox Room Switcher + Sample Data Banner + Sweep Clean */}
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  flexWrap: "wrap",
                  gap: 10,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  {active.spec.rooms.map((room) => {
                    const selected = selectedSandboxRoom?.key === room.key;
                    const handoffTarget =
                      activeHandoffKey !== null && activeHandoffKey.endsWith(`->${room.key}`);
                    return (
                      <button
                        key={room.key}
                        type="button"
                        onClick={() => setSandboxRoomKey(room.key)}
                        style={{
                          ...segBtnStyle(selected),
                          border: "1px solid var(--sw-border)",
                        }}
                      >
                        {handoffTarget && (
                          <span
                            aria-label="Escalation received"
                            style={{
                              width: 7,
                              height: 7,
                              borderRadius: 999,
                              background: "var(--sw-success)",
                            }}
                          />
                        )}
                        {room.name}
                      </button>
                    );
                  })}
                </div>

                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <span
                    style={{
                      fontSize: 11.5,
                      fontWeight: 600,
                      padding: "4px 10px",
                      borderRadius: 999,
                      background: "var(--sw-warning-muted)",
                      color: "var(--sw-warning)",
                    }}
                  >
                    Sample data · Dry-run
                  </span>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={handleSweepSandbox}
                    style={quietBtnStyle}
                  >
                    <Eraser size={13} aria-hidden /> Sweep clean
                  </button>
                </div>
              </div>

              {/* 1-Click Sample Event Bar */}
              {selectedSandboxRoom && (
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                    padding: "10px 14px",
                    borderRadius: 12,
                    border: "1px solid var(--sw-border)",
                    background: "var(--sw-card)",
                  }}
                >
                  <span style={{ fontSize: 12.5, opacity: 0.78 }}>
                    Testing in isolated Sandbox Room <strong>{selectedSandboxRoom.name}</strong> (no external writes).
                  </span>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => {
                      const ev = matchedStarter?.sampleEvent;
                      const body =
                        ev && ev.roomKey === selectedSandboxRoom.key
                          ? ev.body
                          : `Sample event in ${selectedSandboxRoom.name}`;
                      const reaction =
                        ev && ev.roomKey === selectedSandboxRoom.key ? ev.reaction : undefined;
                      handleInjectSandbox(selectedSandboxRoom.key, body, reaction);
                    }}
                    style={quietBtnStyle}
                  >
                    <Play size={12} aria-hidden />
                    {matchedStarter?.sampleEvent.roomKey === selectedSandboxRoom.key
                      ? matchedStarter.sampleEvent.label
                      : "Send sample event"}
                  </button>
                </div>
              )}

              {/* Sandbox Message Feed */}
              <div
                style={{
                  minHeight: 260,
                  padding: 16,
                  borderRadius: 16,
                  border: "1px solid var(--sw-border)",
                  background: "var(--sw-card)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 10,
                }}
              >
                {sandboxEntries.filter((e) => e.roomKey === selectedSandboxRoom?.key).length ===
                0 ? (
                  <div style={{ margin: "auto", textAlign: "center", opacity: 0.62, fontSize: 13 }}>
                    No sandbox messages yet. Click Send sample event or type a message below to test triggers and handoffs.
                  </div>
                ) : (
                  sandboxEntries
                    .filter((e) => e.roomKey === selectedSandboxRoom?.key)
                    .map((entry) => (
                      <div
                        key={entry.id}
                        style={{
                          padding: "10px 12px",
                          borderRadius: 12,
                          background: "var(--sw-muted)",
                          fontSize: 13,
                        }}
                      >
                        <div>{entry.body}</div>
                        {(entry.matchedTriggers.length > 0 || entry.matchedHandoffs.length > 0) && (
                          <div style={{ marginTop: 6, display: "flex", gap: 6, flexWrap: "wrap" }}>
                            {entry.matchedTriggers.map((t) => (
                              <span
                                key={t}
                                style={{
                                  fontSize: 11,
                                  padding: "2px 8px",
                                  borderRadius: 999,
                                  background: "var(--sw-card)",
                                  border: "1px solid var(--sw-border)",
                                }}
                              >
                                Matched trigger: {t}
                              </span>
                            ))}
                            {entry.matchedHandoffs.map((h) => (
                              <span
                                key={h}
                                style={{
                                  fontSize: 11,
                                  padding: "2px 8px",
                                  borderRadius: 999,
                                  background: "var(--sw-success-muted)",
                                  color: "var(--sw-success)",
                                  fontWeight: 600,
                                }}
                              >
                                Handoff triggered: {h}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    ))
                )}
              </div>

              {/* Sandbox Message Composer */}
              {selectedSandboxRoom && (
                <form
                  onSubmit={async (e) => {
                    e.preventDefault();
                    if (!sandboxInput.trim() || busy) return;
                    const text = sandboxInput;
                    setSandboxInput("");
                    await handleInjectSandbox(selectedSandboxRoom.key, text);
                  }}
                  style={{ display: "flex", gap: 8 }}
                >
                  <input
                    type="text"
                    aria-label="Send test message to sandbox room"
                    value={sandboxInput}
                    onChange={(e) => setSandboxInput(e.target.value)}
                    placeholder={`Message ${selectedSandboxRoom.name} (sandbox)...`}
                    style={{
                      flex: 1,
                      padding: "9px 14px",
                      borderRadius: 999,
                      border: "1px solid var(--sw-border)",
                      background: "var(--sw-card)",
                      fontSize: 13,
                    }}
                  />
                  <button type="submit" disabled={!sandboxInput.trim() || busy} style={solidBtnStyle}>
                    Send
                  </button>
                </form>
              )}
            </div>
          )}
        </main>
      </div>

      {goLiveOpen && (
        <GoLiveSheet
          workflow={active}
          busy={busy}
          error={goLiveError}
          onClose={() => setGoLiveOpen(false)}
          onConnectService={(slug) => navigate(`/connectors/${slug}`)}
          onPromote={handlePromote}
        />
      )}
    </div>
  );
}

const quietBtnStyle: React.CSSProperties = {
  height: 32,
  padding: "0 12px",
  borderRadius: 999,
  border: "1px solid var(--sw-border)",
  background: "var(--sw-card)",
  fontSize: 12.5,
  fontWeight: 500,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 5,
};

const solidBtnStyle: React.CSSProperties = {
  height: 34,
  padding: "0 16px",
  borderRadius: 999,
  border: "none",
  background: "var(--sw-primary)",
  color: "var(--sw-primary-foreground)",
  fontSize: 12.5,
  fontWeight: 600,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 6,
};

const chipBtnStyle: React.CSSProperties = {
  padding: "5px 10px",
  borderRadius: 999,
  border: "1px solid var(--sw-border)",
  background: "var(--sw-card)",
  fontSize: 12,
  cursor: "pointer",
};

function segBtnStyle(active: boolean): React.CSSProperties {
  return {
    border: "none",
    borderRadius: 999,
    padding: "5px 13px",
    fontSize: 12.5,
    fontWeight: active ? 600 : 500,
    background: active ? "var(--sw-card)" : "transparent",
    color: "var(--sw-foreground)",
    cursor: "pointer",
    display: "inline-flex",
    alignItems: "center",
    gap: 5,
  };
}
