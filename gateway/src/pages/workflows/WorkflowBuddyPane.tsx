import { ChatPanel } from "@switch-console/chat-ui/components/chat-panel";
import { findBuddy } from "@switch-console/chat-ui/model/buddy";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import type { WorkflowDetailView } from "@switch-console/chat-ui/model/workflow-types";
import {
  ArrowUp,
  Check,
  ChevronDown,
  FlaskConical,
  Maximize2,
  MessageSquarePlus,
  Minimize2,
  RefreshCw,
  Sparkles,
  X,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { type AgentListEntry, loadAgents } from "../../data/api";
import { askBuddy } from "../chats/askBuddy";
import { useWebChats } from "../chats/WebChatHost";
import { WEB_SERVER_ID } from "../chats/webServer";

export interface WorkflowBuddyPaneProps {
  workflow: WorkflowDetailView;
  initialPrompt: string | null;
  busy: boolean;
  width: number;
  expanded?: boolean;
  onToggleExpand?: () => void;
  onClose: () => void;
  onSyncWorkflow: () => Promise<void>;
  onLinkBuddyRoom?: (roomId: string | null) => Promise<void>;
  onQuickAddRoom: () => Promise<void>;
  onQuickRequirePrivate: () => Promise<void>;
  onConsumeInitialPrompt: () => void;
  onBuddyStatusChange?: (online: boolean, name: string | null) => void;
}

interface FallbackTurn {
  id: string;
  role: "buddy" | "user";
  text: string;
}

function storageKey(workflowId: string): string {
  return `switch:workflow-buddy-room:${workflowId}`;
}

function readStoredBuddyRoomId(workflowId: string): string | null {
  try {
    return (
      window.localStorage.getItem(storageKey(workflowId)) ??
      window.sessionStorage.getItem(storageKey(workflowId))
    );
  } catch {
    return null;
  }
}

function writeStoredBuddyRoomId(workflowId: string, roomId: string | null): void {
  try {
    if (roomId) {
      window.localStorage.setItem(storageKey(workflowId), roomId);
    } else {
      window.localStorage.removeItem(storageKey(workflowId));
      window.sessionStorage.removeItem(storageKey(workflowId));
    }
  } catch {
    // Ignore storage quota errors.
  }
}

function buildBuddyPrompt(workflow: WorkflowDetailView, userText: string): string {
  const isFreshBlank =
    workflow.source_template_id === "custom-prompt" ||
    workflow.title === "New Workflow" ||
    workflow.title === "Untitled Workflow";
  const lines = [
    `I am designing Switch workflow "${workflow.title}" (workflow_id: ${workflow.id}, lifecycle: ${workflow.lifecycle}, revision: ${workflow.revision}).`,
    `You have the Switch workflow MCP tools: workflow_get (which also returns recent sandbox_conversations), workflow_update_spec, workflow_set_connector, workflow_inject_sandbox_event, workflow_sweep_sandbox, and workflow_promote.`,
  ];
  if (isFreshBlank) {
    lines.push(
      `This started from a blank custom canvas (placeholder title "${workflow.title}" and room "#workflow-room"). When updating the draft via workflow_update_spec, replace placeholder names with a crisp 2-5 word workflow title and real rooms, agents, triggers, skills, and connectors matching my requirements.`,
    );
  }
  lines.push(
    `Please inspect this workflow with workflow_get and help with my request directly so the live board updates:`,
    userText,
  );
  return lines.join("\n\n");
}

function buildSelfCheckPrompt(workflow: WorkflowDetailView): string {
  const firstRoom = workflow.spec.rooms[0];
  const scenarios = workflow.spec.verification_scenarios ?? [];
  const scenarioLine =
    scenarios.length > 0
      ? `Verification scenarios to test: ${scenarios.join("; ")}.`
      : `Design a realistic test event for ${firstRoom?.name ?? "the primary room"} matching its triggers and instructions.`;
  return [
    `Run a Sandbox Self-Check & Auto-Refine on workflow "${workflow.title}" (workflow_id: ${workflow.id}):`,
    `1. Call workflow_get to inspect the current rooms, triggers, connector access, and instructions.`,
    `2. ${scenarioLine} Post it into Sandbox using workflow_inject_sandbox_event.`,
    `3. Inspect sandbox_conversations returned by workflow_get to verify how the workflow agents responded.`,
    `4. If anything is missing, ambiguous, or needs sharper instructions/triggers, either refine it directly with workflow_update_spec or ask me concise clarifying questions until my requirements are clear.`,
  ].join("\n");
}

export function WorkflowBuddyPane({
  workflow,
  initialPrompt,
  busy,
  width,
  expanded = false,
  onToggleExpand,
  onClose,
  onSyncWorkflow,
  onLinkBuddyRoom,
  onQuickAddRoom,
  onQuickRequirePrivate,
  onConsumeInitialPrompt,
  onBuddyStatusChange,
}: WorkflowBuddyPaneProps) {
  const web = useWebChats();
  const userId = workflow.owner_id;

  const [buddyAgent, setBuddyAgent] = useState<AgentListEntry | null>(null);
  const [buddyChecked, setBuddyChecked] = useState(false);
  const [buddyRoomId, setBuddyRoomId] = useState<string | null>(
    () => workflow.spec.buddy_room_id ?? readStoredBuddyRoomId(workflow.id),
  );
  const [threadMenuOpen, setThreadMenuOpen] = useState(false);
  const [actionsMenuOpen, setActionsMenuOpen] = useState(false);
  const [startingChat, setStartingChat] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  const [draftInput, setDraftInput] = useState("");
  const [fallbackTurns, setFallbackTurns] = useState<FallbackTurn[]>([
    {
      id: "intro",
      role: "buddy",
      text: `Loaded "${workflow.title}" (${workflow.counts.rooms} ${workflow.counts.rooms === 1 ? "room" : "rooms"} · ${workflow.counts.agents} ${workflow.counts.agents === 1 ? "agent" : "agents"}). Tweak anything on the board or pick a quick adjustment below.`,
    },
  ]);

  const autoStartedForRef = useRef<string | null>(null);
  const threadMenuRef = useRef<HTMLDivElement>(null);
  const actionsMenuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!web) return;
    web.start();
    return () => web.stop();
  }, [web]);

  useEffect(() => {
    const resolved = workflow.spec.buddy_room_id ?? readStoredBuddyRoomId(workflow.id);
    setBuddyRoomId(resolved);
    if (resolved) {
      writeStoredBuddyRoomId(workflow.id, resolved);
    }
    setChatError(null);
  }, [workflow.id, workflow.spec.buddy_room_id]);

  useEffect(() => {
    if (!threadMenuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (threadMenuRef.current && !threadMenuRef.current.contains(e.target as Node)) {
        setThreadMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [threadMenuOpen]);

  useEffect(() => {
    if (!web || !userId) {
      setBuddyAgent(null);
      setBuddyChecked(true);
      onBuddyStatusChange?.(false, null);
      return;
    }
    let cancelled = false;
    loadAgents()
      .then((agents) => {
        if (cancelled) return;
        const own = agents.filter((a) => a.owner_id === userId);
        const found = findBuddy(own) ?? findBuddy(agents) ?? null;
        setBuddyAgent(found);
        setBuddyChecked(true);
        onBuddyStatusChange?.(found !== null, found?.name ?? null);
      })
      .catch(() => {
        if (!cancelled) {
          setBuddyAgent(null);
          setBuddyChecked(true);
          onBuddyStatusChange?.(false, null);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [web, userId, onBuddyStatusChange]);

  const linkRoom = async (roomId: string | null) => {
    setBuddyRoomId(roomId);
    writeStoredBuddyRoomId(workflow.id, roomId);
    setThreadMenuOpen(false);
    if (onLinkBuddyRoom) {
      try {
        await onLinkBuddyRoom(roomId);
      } catch {
        // Keep local link even if transient patch fails; next sync reconciles.
      }
    }
  };

  const sendToRealBuddy = async (userMessage: string) => {
    if (!web || !buddyAgent) return;
    setStartingChat(true);
    setChatError(null);
    try {
      if (buddyRoomId) {
        // Always reuse the linked thread without minting duplicates while chats hydrate.
        const timeline = web.chats.timelines.get(WEB_SERVER_ID, buddyRoomId);
        timeline.send({
          body: userMessage,
          threadRootId: null,
          mentionAgentIds: [],
          mentionUserIds: [],
          mentionSpans: [],
          files: [],
          requestId: null,
        });
      } else {
        const roomId = await askBuddy(
          web,
          buddyAgent.id,
          buildBuddyPrompt(workflow, userMessage),
          { title: workflow.title },
        );
        await linkRoom(roomId);
      }
    } catch (err) {
      setChatError(err instanceof Error ? err.message : "Could not reach Switch Buddy.");
    } finally {
      setStartingChat(false);
    }
  };

  useEffect(() => {
    if (!initialPrompt || !web || !buddyAgent || !buddyChecked || buddyRoomId) return;
    if (autoStartedForRef.current === workflow.id) return;
    autoStartedForRef.current = workflow.id;
    onConsumeInitialPrompt();
    void sendToRealBuddy(initialPrompt);
  }, [initialPrompt, web, buddyAgent, buddyChecked, buddyRoomId, workflow.id]);

  useEffect(() => {
    if (!web || !buddyRoomId) return;
    const timer = window.setInterval(() => {
      void onSyncWorkflow();
    }, 2500);
    return () => window.clearInterval(timer);
  }, [web, buddyRoomId, onSyncWorkflow]);

  const liveMode = web !== null && buddyAgent !== null;
  const buddyThreads =
    web && buddyAgent ? web.chats.chatsOfAgent(buddyAgent.id).slice(0, 12) : [];

  useEffect(() => {
    if (!actionsMenuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (actionsMenuRef.current && !actionsMenuRef.current.contains(e.target as Node)) {
        setActionsMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [actionsMenuOpen]);

  const header = (
    <div
      style={{
        height: 38,
        flexShrink: 0,
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        padding: "0 12px",
        borderBottom: "1px solid var(--sw-border)",
        gap: 8,
      }}
    >
      <div style={{ display: "inline-flex", alignItems: "center", gap: 7, minWidth: 0 }}>
        <img
          src="/switch-buddy.png"
          alt=""
          style={{ width: 20, height: 20, borderRadius: 999, objectFit: "cover", flexShrink: 0 }}
        />
        <span
          style={{
            fontSize: 12.5,
            fontWeight: 600,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {buddyAgent ? buddyAgent.name : "Switch Buddy"}
        </span>
        {liveMode && (
          <span
            style={{
              width: 7,
              height: 7,
              borderRadius: 999,
              background: "var(--sw-success, #15803d)",
              flexShrink: 0,
            }}
            title="Live Switch Buddy ready"
          />
        )}
        {liveMode && buddyRoomId && (
          <span
            style={{
              fontSize: 11,
              opacity: 0.55,
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            · Linked
          </span>
        )}
      </div>
      <div style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
        {liveMode && buddyRoomId && (
          <div ref={actionsMenuRef} style={{ position: "relative" }}>
            <button
              type="button"
              disabled={startingChat}
              aria-label="Quick Switch Buddy actions"
              aria-expanded={actionsMenuOpen}
              onClick={() => setActionsMenuOpen((prev) => !prev)}
              title="Run Self-Check or clarify requirements"
              style={{
                height: 25,
                padding: "0 8px",
                borderRadius: 999,
                border: "1px solid var(--sw-border)",
                background: actionsMenuOpen ? "var(--sw-muted)" : "var(--sw-card)",
                color: "var(--sw-foreground)",
                fontSize: 11,
                fontWeight: 500,
                display: "inline-flex",
                alignItems: "center",
                gap: 4,
                cursor: "pointer",
              }}
            >
              <Sparkles size={11} aria-hidden /> Actions
            </button>
            {actionsMenuOpen && (
              <div
                role="menu"
                aria-label="Switch Buddy quick actions"
                style={{
                  position: "absolute",
                  top: 30,
                  right: 0,
                  width: 245,
                  padding: 5,
                  borderRadius: 12,
                  border: "1px solid var(--sw-border)",
                  background: "var(--sw-popover, var(--sw-card))",
                  boxShadow: "0 16px 36px rgba(27, 24, 23, 0.16)",
                  zIndex: 70,
                  display: "flex",
                  flexDirection: "column",
                  gap: 2,
                }}
              >
                <button
                  type="button"
                  role="menuitem"
                  disabled={startingChat}
                  onClick={() => {
                    setActionsMenuOpen(false);
                    void sendToRealBuddy(buildSelfCheckPrompt(workflow));
                  }}
                  style={{
                    border: "none",
                    borderRadius: 8,
                    padding: "7px 9px",
                    background: "transparent",
                    color: "var(--sw-foreground)",
                    fontSize: 12,
                    fontWeight: 500,
                    cursor: "pointer",
                    display: "flex",
                    alignItems: "center",
                    gap: 7,
                    textAlign: "left",
                  }}
                >
                  <FlaskConical size={12} aria-hidden /> Run Self-Check &amp; Auto-Refine
                </button>
                <button
                  type="button"
                  role="menuitem"
                  disabled={startingChat}
                  onClick={() => {
                    setActionsMenuOpen(false);
                    void sendToRealBuddy(
                      "Inspect this workflow with workflow_get and grill me with concise questions until my rules, triggers, and guardrails are completely clear.",
                    );
                  }}
                  style={{
                    border: "none",
                    borderRadius: 8,
                    padding: "7px 9px",
                    background: "transparent",
                    color: "var(--sw-foreground)",
                    fontSize: 12,
                    fontWeight: 500,
                    cursor: "pointer",
                    display: "flex",
                    alignItems: "center",
                    gap: 7,
                    textAlign: "left",
                  }}
                >
                  <Sparkles size={12} aria-hidden /> Clarify requirements
                </button>
              </div>
            )}
          </div>
        )}
        {liveMode && (
          <div ref={threadMenuRef} style={{ position: "relative" }}>
            <button
              type="button"
              aria-label="Switch or link Buddy thread"
              aria-expanded={threadMenuOpen}
              onClick={() => setThreadMenuOpen((prev) => !prev)}
              style={{
                height: 26,
                padding: "0 8px",
                borderRadius: 999,
                border: "1px solid var(--sw-border)",
                background: "var(--sw-card)",
                color: "var(--sw-foreground)",
                fontSize: 11,
                fontWeight: 500,
                display: "inline-flex",
                alignItems: "center",
                gap: 3,
                cursor: "pointer",
              }}
            >
              Threads <ChevronDown size={11} aria-hidden />
            </button>
            {threadMenuOpen && (
              <div
                role="menu"
                aria-label="Switch Buddy threads"
                style={{
                  position: "absolute",
                  top: 32,
                  right: 0,
                  width: 260,
                  maxHeight: 280,
                  overflowY: "auto",
                  padding: 6,
                  borderRadius: 12,
                  border: "1px solid var(--sw-border)",
                  background: "var(--sw-popover, var(--sw-card))",
                  boxShadow: "0 16px 36px rgba(27, 24, 23, 0.16)",
                  zIndex: 70,
                  display: "flex",
                  flexDirection: "column",
                  gap: 2,
                }}
              >
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => void linkRoom(null)}
                  style={{
                    border: "none",
                    borderRadius: 8,
                    padding: "7px 8px",
                    background: "transparent",
                    color: "var(--sw-foreground)",
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: "pointer",
                    display: "flex",
                    alignItems: "center",
                    gap: 6,
                    textAlign: "left",
                  }}
                >
                  <MessageSquarePlus size={13} aria-hidden /> Start fresh thread
                </button>
                {buddyThreads.length > 0 && (
                  <div
                    style={{
                      borderTop: "1px solid var(--sw-border)",
                      margin: "4px 0",
                      paddingTop: 4,
                      fontSize: 10.5,
                      opacity: 0.55,
                      paddingLeft: 8,
                    }}
                  >
                    Link an existing conversation
                  </div>
                )}
                {buddyThreads.map((chat) => {
                  const isLinked = chat.roomId === buddyRoomId;
                  return (
                    <button
                      key={chat.roomId}
                      type="button"
                      role="menuitem"
                      onClick={() => void linkRoom(chat.roomId)}
                      style={{
                        border: "none",
                        borderRadius: 8,
                        padding: "6px 8px",
                        background: isLinked ? "var(--sw-muted)" : "transparent",
                        color: "var(--sw-foreground)",
                        fontSize: 12,
                        cursor: "pointer",
                        display: "flex",
                        alignItems: "flex-start",
                        justifyContent: "space-between",
                        gap: 8,
                        textAlign: "left",
                      }}
                    >
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div
                          style={{
                            fontWeight: isLinked ? 600 : 500,
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {chat.name || "Buddy conversation"}
                        </div>
                        {chat.lastMessage?.preview && (
                          <div
                            style={{
                              fontSize: 11,
                              opacity: 0.6,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {chat.lastMessage.preview}
                          </div>
                        )}
                      </div>
                      {isLinked && <Check size={13} style={{ flexShrink: 0, marginTop: 2 }} />}
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        )}
        {liveMode && (
          <button
            type="button"
            onClick={() => void onSyncWorkflow()}
            title="Sync board from Switch Buddy updates"
            aria-label="Sync board"
            style={iconBtnStyle}
          >
            <RefreshCw size={13} aria-hidden />
          </button>
        )}
        {onToggleExpand && (
          <button
            type="button"
            onClick={onToggleExpand}
            title={expanded ? "Return to split view" : "Expand Switch Buddy full screen"}
            aria-label={expanded ? "Exit full screen Switch Buddy" : "Expand Switch Buddy full screen"}
            style={iconBtnStyle}
          >
            {expanded ? <Minimize2 size={13} aria-hidden /> : <Maximize2 size={13} aria-hidden />}
          </button>
        )}
        <button
          type="button"
          onClick={onClose}
          title="Close Switch Buddy panel"
          aria-label="Close Switch Buddy panel"
          style={iconBtnStyle}
        >
          <X size={14} aria-hidden />
        </button>
      </div>
    </div>
  );

  if (liveMode) {
    return (
      <aside
        aria-label="Switch Buddy"
        style={{
          ...(expanded ? { flex: 1, width: "100%" } : { width, flexShrink: 0 }),
          display: "flex",
          flexDirection: "column",
          minHeight: 0,
          minWidth: 0,
          overflow: "hidden",
          background: "var(--sw-card)",
        }}
      >
        {header}

        {chatError && (
          <div
            role="alert"
            style={{
              margin: "10px 14px 0",
              padding: "8px 10px",
              borderRadius: 10,
              background: "var(--sw-destructive-muted)",
              color: "var(--sw-destructive)",
              fontSize: 12,
            }}
          >
            {chatError}
          </div>
        )}

        {buddyRoomId ? (
          <div className={`${SHARED_UI_CLASS} flex min-h-0 flex-1 flex-col overflow-hidden`}>
            <ChatPanel key={buddyRoomId} serverId={WEB_SERVER_ID} roomId={buddyRoomId} />
          </div>
        ) : (
          <div
            style={{
              flex: 1,
              display: "flex",
              flexDirection: "column",
              padding: 16,
              gap: 12,
              overflowY: "auto",
            }}
          >
            <div
              style={{
                padding: "12px 14px",
                borderRadius: 14,
                background: "var(--sw-muted)",
                fontSize: 13,
                lineHeight: 1.5,
              }}
            >
              <div style={{ fontWeight: 600, marginBottom: 4 }}>
                Co-design with {buddyAgent.name}
              </div>
              Ask Switch Buddy to add rooms, tune triggers, adjust connector permissions, or review
              guardrails. Any changes sync straight onto the live board.
            </div>

            <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
              <button
                type="button"
                disabled={startingChat}
                onClick={() => void sendToRealBuddy(buildSelfCheckPrompt(workflow))}
                style={chipBtnStyle}
              >
                <FlaskConical size={11} aria-hidden /> Self-Check &amp; Auto-Refine
              </button>
              <button
                type="button"
                disabled={startingChat}
                onClick={() =>
                  void sendToRealBuddy(
                    "Review this workflow and ask me concise clarifying questions until my rules, triggers, and connector scopes are sharp.",
                  )
                }
                style={chipBtnStyle}
              >
                <Sparkles size={11} aria-hidden /> Clarify requirements
              </button>
              <button
                type="button"
                disabled={startingChat}
                onClick={() =>
                  void sendToRealBuddy(
                    "Add a private #security-escalations room with a handoff when 🚨 is added.",
                  )
                }
                style={chipBtnStyle}
              >
                Add #security-escalations
              </button>
            </div>

            <form
              onSubmit={(e) => {
                e.preventDefault();
                const text = draftInput.trim();
                if (!text || startingChat) return;
                setDraftInput("");
                void sendToRealBuddy(text);
              }}
              style={{ marginTop: "auto", display: "flex", gap: 6 }}
            >
              <input
                type="text"
                aria-label="Ask Switch Buddy to adjust this workflow"
                value={draftInput}
                onChange={(e) => setDraftInput(e.target.value)}
                placeholder={`Ask ${buddyAgent.name}...`}
                style={inputStyle}
              />
              <button
                type="submit"
                disabled={!draftInput.trim() || startingChat}
                aria-label="Send to Switch Buddy"
                style={sendBtnStyle}
              >
                <ArrowUp size={15} />
              </button>
            </form>
          </div>
        )}
      </aside>
    );
  }

  // Fallback direct-edit mode when no live switch-buddy is present.
  const handleFallbackChip = async (label: string, action: () => Promise<void>) => {
    setFallbackTurns((prev) => [...prev, { id: `u-${Date.now()}`, role: "user", text: label }]);
    await action();
    setFallbackTurns((prev) => [
      ...prev,
      { id: `b-${Date.now() + 1}`, role: "buddy", text: `Updated the board: ${label}.` },
    ]);
  };

  const handleFallbackSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = draftInput.trim();
    if (!text || busy) return;
    setDraftInput("");
    setFallbackTurns((prev) => [...prev, { id: `u-${Date.now()}`, role: "user", text }]);
    const lower = text.toLowerCase();
    if (lower.includes("private")) {
      await onQuickRequirePrivate();
      setFallbackTurns((prev) => [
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
      await onQuickAddRoom();
      setFallbackTurns((prev) => [
        ...prev,
        {
          id: `b-${Date.now() + 1}`,
          role: "buddy",
          text: "Added an escalation room and linked handoff to the board.",
        },
      ]);
      return;
    }
    setFallbackTurns((prev) => [
      ...prev,
      {
        id: `b-${Date.now() + 1}`,
        role: "buddy",
        text: "Noted. You can refine any room card, logo orb, or test it live in Sandbox Room.",
      },
    ]);
  };

  return (
    <aside
      aria-label="Switch Buddy"
      style={{
        width,
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        overflow: "hidden",
        background: "var(--sw-card)",
      }}
    >
      {header}
      <div
        style={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          padding: 14,
          gap: 10,
          overflowY: "auto",
        }}
      >
        {fallbackTurns.map((turn) => (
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

      <div style={{ padding: "0 14px 10px", display: "flex", flexWrap: "wrap", gap: 6 }}>
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleFallbackChip("Add an escalation room", onQuickAddRoom)}
          style={chipBtnStyle}
        >
          Add an escalation room
        </button>
        {workflow.spec.rooms[0] && !workflow.spec.rooms[0].require_private && (
          <button
            type="button"
            disabled={busy}
            onClick={() =>
              void handleFallbackChip("Require private channel", onQuickRequirePrivate)
            }
            style={chipBtnStyle}
          >
            Require private channel
          </button>
        )}
      </div>

      <form
        onSubmit={handleFallbackSubmit}
        style={{
          padding: "10px 14px 14px",
          borderTop: "1px solid var(--sw-border)",
          display: "flex",
          gap: 6,
        }}
      >
        <input
          type="text"
          aria-label="Ask Switch Buddy to adjust this workflow"
          value={draftInput}
          onChange={(e) => setDraftInput(e.target.value)}
          placeholder="Ask Switch Buddy to adjust..."
          style={inputStyle}
        />
        <button
          type="submit"
          disabled={!draftInput.trim() || busy}
          aria-label="Send to Switch Buddy"
          style={sendBtnStyle}
        >
          <ArrowUp size={15} />
        </button>
      </form>
    </aside>
  );
}

const iconBtnStyle: React.CSSProperties = {
  width: 28,
  height: 28,
  borderRadius: 999,
  border: "none",
  background: "transparent",
  color: "var(--sw-foreground)",
  opacity: 0.72,
  display: "inline-flex",
  alignItems: "center",
  justifyContent: "center",
  cursor: "pointer",
};

const chipBtnStyle: React.CSSProperties = {
  padding: "5px 10px",
  borderRadius: 999,
  border: "1px solid var(--sw-border)",
  background: "var(--sw-card)",
  fontSize: 12,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 4,
};

const inputStyle: React.CSSProperties = {
  flex: 1,
  padding: "8px 12px",
  borderRadius: 999,
  border: "1px solid var(--sw-border)",
  background: "var(--sw-card)",
  fontSize: 13,
};

const sendBtnStyle: React.CSSProperties = {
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
};
