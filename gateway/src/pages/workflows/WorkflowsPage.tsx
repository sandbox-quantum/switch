import { ChatPanel } from "@switch-console/chat-ui/components/chat-panel";
import { WorkflowBoard } from "@switch-console/chat-ui/components/workflow-board";
import { findBuddy } from "@switch-console/chat-ui/model/buddy";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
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
  ArrowUp,
  Bot,
  Check,
  ChevronDown,
  ChevronLeft,
  Code,
  Copy,
  Download,
  Eraser,
  GitBranch,
  Lock,
  Maximize2,
  Minimize2,
  MoreHorizontal,
  RefreshCw,
  Sparkles,
  Trash2,
  Undo2,
  Upload,
  X,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate, useParams } from "react-router";
import BrandTile from "../../components/connectors/BrandTile";
import { createTemplate, loadAgents } from "../../data/api";
import { useTopBarSlot } from "../../layout/topBarSlot";
import {
  WorkflowApiError,
  applyWorkflowForkToLive,
  archiveWorkflow,
  createWorkflow,
  exportWorkflowYaml,
  forkWorkflowSandbox,
  getWorkflow,
  importWorkflowYaml,
  injectSandboxEvent,
  listConnectorResources,
  listWorkflowStarters,
  listWorkflows,
  patchWorkflow,
  promoteWorkflow,
  provisionSandboxAgents,
  restoreWorkflow,
  setWorkflowConnector,
  sweepWorkflowSandbox,
} from "../../data/workflowsApi";
import { useWebChats } from "../chats/WebChatHost";
import { WEB_SERVER_ID } from "../chats/webServer";
import { GoLiveSheet } from "./GoLiveSheet";
import { WorkflowBuddyPane } from "./WorkflowBuddyPane";
import {
  WORKFLOW_AI_SCHEMA_PROMPT,
  WORKFLOW_STARTERS,
  type WorkflowStarter,
  buildSpecFromPrompt,
  starterFromApi,
} from "./starters";

interface SandboxEntry {
  id: string;
  roomKey: string;
  body: string;
  matchedTriggers: string[];
  matchedHandoffs: string[];
}

interface UndoEntry {
  label: string;
  previousSpec: WorkflowSpec;
}

interface ToastState {
  message: string;
  undoLabel?: string;
  onUndo?: () => Promise<void>;
}

const AGENT_AVATAR_PALETTE: { bg: string; fg: string }[] = [
  { bg: "#fce7f3", fg: "#9d174d" },
  { bg: "#e0f2fe", fg: "#0369a1" },
  { bg: "#ede9fe", fg: "#5b21b6" },
  { bg: "#fef3c7", fg: "#92400e" },
];

const BUDDY_WIDTH_KEY = "switch:workflow-buddy-width";
const DEFAULT_BUDDY_WIDTH = 480;

function readStoredBuddyWidth(): number {
  try {
    const raw = window.localStorage.getItem(BUDDY_WIDTH_KEY);
    const parsed = raw ? Number(raw) : NaN;
    if (Number.isFinite(parsed) && parsed >= 340 && parsed <= 760) {
      return parsed;
    }
  } catch {
    // Ignore storage access errors.
  }
  return DEFAULT_BUDDY_WIDTH;
}

function agentInitials(name: string): string {
  const parts = name.split(/[-_\s]+/).filter(Boolean);
  if (parts.length >= 2) {
    return `${parts[0][0] ?? ""}${parts[1][0] ?? ""}`.toUpperCase();
  }
  return name.slice(0, 2).toUpperCase();
}

export default function WorkflowsPage() {
  const { workflowId } = useParams<{ workflowId?: string }>();
  const navigate = useNavigate();
  const web = useWebChats();
  const topBarSlot = useTopBarSlot();

  const [workflows, setWorkflows] = useState<WorkflowSummaryView[]>([]);
  const [listTab, setListTab] = useState<"active" | "drafts" | "archived">("active");
  const [confirmPermanentDeleteId, setConfirmPermanentDeleteId] = useState<string | null>(null);
  const [starters, setStarters] = useState<readonly WorkflowStarter[]>(WORKFLOW_STARTERS);
  const [active, setActive] = useState<WorkflowDetailView | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [promptText, setPromptText] = useState("");
  const [pendingBuddyPrompt, setPendingBuddyPrompt] = useState<string | null>(null);
  const [paneMode, setPaneMode] = useState<"board" | "sandbox">("board");
  const [showYaml, setShowYaml] = useState(false);
  const [goLiveOpen, setGoLiveOpen] = useState(false);
  const [goLiveError, setGoLiveError] = useState<string | null>(null);
  const [saveTemplateOpen, setSaveTemplateOpen] = useState(false);
  const [saveTemplateName, setSaveTemplateName] = useState("");
  const [saveTemplateError, setSaveTemplateError] = useState<string | null>(null);

  // Right-hand resizable Switch Buddy drawer state (open by default when entering a workflow)
  const [buddyOpen, setBuddyOpen] = useState(true);
  const [buddyWidth, setBuddyWidth] = useState<number>(() => readStoredBuddyWidth());
  const [buddyOnline, setBuddyOnline] = useState(false);
  const [draggingSplit, setDraggingSplit] = useState(false);
  const [hoveringSplit, setHoveringSplit] = useState(false);
  const [expandedPane, setExpandedPane] = useState<"main" | "buddy" | null>(null);

  // Sandbox room switcher & actions
  const [sandboxRoomKey, setSandboxRoomKey] = useState<string>("");
  const [overflowRoomsOpen, setOverflowRoomsOpen] = useState(false);
  const [actionsMenuOpen, setActionsMenuOpen] = useState(false);
  const [toolbarWidth, setToolbarWidth] = useState<number>(() =>
    typeof window !== "undefined" ? window.innerWidth : 1200,
  );

  useEffect(() => {
    const target = topBarSlot;
    if (!target || typeof ResizeObserver === "undefined") {
      if (typeof window === "undefined") return;
      const onResize = () =>
        setToolbarWidth(target ? Math.max(360, window.innerWidth - 520) : window.innerWidth);
      onResize();
      window.addEventListener("resize", onResize);
      return () => window.removeEventListener("resize", onResize);
    }
    const updateWidth = () => {
      const w = target.getBoundingClientRect().width;
      if (w > 0) setToolbarWidth(w);
    };
    updateWidth();
    const ro = new ResizeObserver(updateWidth);
    ro.observe(target);
    return () => ro.disconnect();
  }, [topBarSlot]);
  const [sandboxInput, setSandboxInput] = useState("");
  const [sandboxEntries, setSandboxEntries] = useState<SandboxEntry[]>([]);
  const [activeHandoffKey, setActiveHandoffKey] = useState<string | null>(null);
  const [provisioningAgents, setProvisioningAgents] = useState(false);
  const [provisionNotes, setProvisionNotes] = useState<string[]>([]);

  // Import YAML modal, AI schema copy, Undo stack & toast
  const [importOpen, setImportOpen] = useState(false);
  const [importYamlText, setImportYamlText] = useState("");
  const [importError, setImportError] = useState<string | null>(null);
  const [schemaCopied, setSchemaCopied] = useState(false);
  const [undoStack, setUndoStack] = useState<UndoEntry[]>([]);
  const [toast, setToast] = useState<ToastState | null>(null);

  const overflowRef = useRef<HTMLDivElement>(null);
  const actionsMenuRef = useRef<HTMLDivElement>(null);
  const toastTimerRef = useRef<number | null>(null);
  const lastLoadedWorkflowIdRef = useRef<string | null>(null);

  const showToast = useCallback((next: ToastState) => {
    setToast(next);
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    toastTimerRef.current = window.setTimeout(() => {
      setToast(null);
      toastTimerRef.current = null;
    }, 8500);
  }, []);

  useEffect(() => {
    return () => {
      if (toastTimerRef.current !== null) {
        window.clearTimeout(toastTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!web || !active) {
      setBuddyOnline(false);
      return;
    }
    let cancelled = false;
    loadAgents()
      .then((agents) => {
        if (cancelled) return;
        const own = agents.filter((a) => a.owner_id === active.owner_id);
        setBuddyOnline((findBuddy(own) ?? findBuddy(agents)) !== null);
      })
      .catch(() => {
        if (!cancelled) setBuddyOnline(false);
      });
    return () => {
      cancelled = true;
    };
  }, [web, active]);

  useEffect(() => {
    if (!overflowRoomsOpen && !actionsMenuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (overflowRef.current && !overflowRef.current.contains(e.target as Node)) {
        setOverflowRoomsOpen(false);
      }
      if (actionsMenuRef.current && !actionsMenuRef.current.contains(e.target as Node)) {
        setActionsMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [overflowRoomsOpen, actionsMenuOpen]);

  const refreshList = useCallback(async () => {
    const [items, remoteStarters] = await Promise.all([
      listWorkflows(true),
      listWorkflowStarters(),
    ]);
    setWorkflows(items);
    const blankCard = WORKFLOW_STARTERS.find((s) => s.id === "blank");
    setStarters([
      ...remoteStarters.map(starterFromApi),
      ...(blankCard ? [blankCard] : []),
    ]);
  }, []);

  useEffect(() => {
    if (!expandedPane) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setExpandedPane(null);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [expandedPane]);

  const loadWorkflow = useCallback(async (id: string) => {
    setLoading(true);
    setError(null);
    try {
      const detail = await getWorkflow(id);
      setActive(detail);
      setSandboxRoomKey(detail.spec.rooms[0]?.key ?? "");
      if (lastLoadedWorkflowIdRef.current !== detail.id) {
        lastLoadedWorkflowIdRef.current = detail.id;
        setExpandedPane(null);
        setBuddyOpen(true);
        const hasStartedSandboxAgents = detail.rooms.some(
          (r) => (r.agent_names?.length ?? 0) > 0,
        );
        if (
          detail.lifecycle === "sandbox_fork" ||
          (detail.lifecycle === "draft" && hasStartedSandboxAgents)
        ) {
          setPaneMode("sandbox");
        } else {
          setPaneMode("board");
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load workflow.");
    } finally {
      setLoading(false);
    }
  }, []);

  const syncActiveWorkflow = useCallback(async () => {
    if (!active) return;
    try {
      const latest = await getWorkflow(active.id);
      setActive((prev) => {
        if (
          prev &&
          prev.id === latest.id &&
          prev.revision === latest.revision &&
          prev.lifecycle === latest.lifecycle &&
          prev.compiled_yaml === latest.compiled_yaml
        ) {
          return prev;
        }
        return latest;
      });
    } catch {
      // Ignore transient poll errors; explicit actions surface errors cleanly.
    }
  }, [active]);

  const handleBuddyStatusChange = useCallback((online: boolean) => {
    setBuddyOnline(online);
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
          lastLoadedWorkflowIdRef.current = null;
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

  const startFromSpec = async (
    spec: WorkflowSpec,
    sourceId?: string,
    userPromptForBuddy?: string,
  ) => {
    setBusy(true);
    setError(null);
    try {
      const created = await createWorkflow(spec, sourceId ?? null);
      lastLoadedWorkflowIdRef.current = created.id;
      setActive(created);
      setPaneMode("board");
      setSandboxRoomKey(created.spec.rooms[0]?.key ?? "");
      setSandboxEntries([]);
      setActiveHandoffKey(null);
      setExpandedPane(null);
      setPendingBuddyPrompt(userPromptForBuddy ?? null);
      setBuddyOpen(true);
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
    const rawPrompt = promptText.trim();
    const spec = buildSpecFromPrompt(rawPrompt);
    setPromptText("");
    await startFromSpec(spec, undefined, rawPrompt);
  };

  const pushUndo = useCallback((label: string, previousSpec: WorkflowSpec) => {
    setUndoStack((prev) => [...prev.slice(-14), { label, previousSpec }]);
  }, []);

  const restoreSpecSnapshot = useCallback(
    async (workflowIdToRestore: string, revision: number, snapshot: WorkflowSpec, msg: string) => {
      setBusy(true);
      setError(null);
      try {
        const restored = await patchWorkflow(workflowIdToRestore, revision, {
          title: snapshot.title,
          description: snapshot.description,
          rooms: snapshot.rooms,
          handoffs: snapshot.handoffs,
        });
        setActive(restored);
        setToast(null);
        showToast({ message: `Undid: ${msg}` });
      } catch (err) {
        setError(err instanceof Error ? err.message : "Could not undo last change.");
      } finally {
        setBusy(false);
      }
    },
    [showToast],
  );

  const handleUndoBoardEdit = async () => {
    if (!active || busy || undoStack.length === 0) return;
    const last = undoStack[undoStack.length - 1];
    setUndoStack((prev) => prev.slice(0, -1));
    await restoreSpecSnapshot(active.id, active.revision, last.previousSpec, last.label);
  };

  const handleSetConnectorTier = async (
    roomKey: string,
    service: string,
    tier: ConnectorTier,
    scope?: string,
  ) => {
    if (!active || busy) return;
    const previousSpec = active.spec;
    setBusy(true);
    setError(null);
    try {
      const updated = await setWorkflowConnector(active.id, roomKey, service, tier, {
        scope,
        expectedRevision: active.revision,
      });
      pushUndo(`Updated ${service}`, previousSpec);
      setActive(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update connector access.");
    } finally {
      setBusy(false);
    }
  };

  const handleRemoveConnector = async (roomKey: string, service: string) => {
    if (!active || busy) return;
    const previousSpec = active.spec;
    setBusy(true);
    setError(null);
    try {
      const nextRooms = active.spec.rooms.map((r) =>
        r.key === roomKey
          ? { ...r, connectors: r.connectors.filter((c) => c.service !== service) }
          : r,
      );
      const updated = await patchWorkflow(active.id, active.revision, { rooms: nextRooms });
      pushUndo(`Removed ${service}`, previousSpec);
      setActive(updated);
      showToast({
        message: `Removed ${service} from room`,
        undoLabel: "Undo",
        onUndo: () => restoreSpecSnapshot(updated.id, updated.revision, previousSpec, `Removed ${service}`),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not remove connector.");
    } finally {
      setBusy(false);
    }
  };

  const handleUpdateRoom = async (roomKey: string, updatedRoom: WorkflowRoomSpec) => {
    if (!active || busy) return;
    const previousSpec = active.spec;
    const prevRoom = previousSpec.rooms.find((r) => r.key === roomKey);
    const removedSomething =
      prevRoom !== undefined &&
      (updatedRoom.agents.length < prevRoom.agents.length ||
        updatedRoom.skills.length < prevRoom.skills.length ||
        updatedRoom.triggers.length < prevRoom.triggers.length);
    setBusy(true);
    setError(null);
    try {
      const nextRooms = active.spec.rooms.map((r) => (r.key === roomKey ? updatedRoom : r));
      const updated = await patchWorkflow(active.id, active.revision, { rooms: nextRooms });
      pushUndo(`Updated ${updatedRoom.name}`, previousSpec);
      setActive(updated);
      if (removedSomething) {
        showToast({
          message: `Updated ${updatedRoom.name}`,
          undoLabel: "Undo",
          onUndo: () =>
            restoreSpecSnapshot(updated.id, updated.revision, previousSpec, `Updated ${updatedRoom.name}`),
        });
      }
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

  const handleRemoveRoom = async (roomKey: string) => {
    if (!active || busy || active.spec.rooms.length <= 1) return;
    const previousSpec = active.spec;
    const target = previousSpec.rooms.find((r) => r.key === roomKey);
    const label = `Removed ${target?.name ?? roomKey}`;
    setBusy(true);
    setError(null);
    try {
      const nextRooms = active.spec.rooms.filter((r) => r.key !== roomKey);
      const nextHandoffs = active.spec.handoffs.filter(
        (h) => h.from_room !== roomKey && h.to_room !== roomKey,
      );
      const updated = await patchWorkflow(active.id, active.revision, {
        rooms: nextRooms,
        handoffs: nextHandoffs,
      });
      pushUndo(label, previousSpec);
      setActive(updated);
      if (sandboxRoomKey === roomKey) {
        setSandboxRoomKey(updated.spec.rooms[0]?.key ?? "");
      }
      showToast({
        message: label,
        undoLabel: "Undo",
        onUndo: () => restoreSpecSnapshot(updated.id, updated.revision, previousSpec, label),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not remove room.");
    } finally {
      setBusy(false);
    }
  };

  const handleRemoveHandoff = async (fromRoom: string, toRoom: string) => {
    if (!active || busy) return;
    const previousSpec = active.spec;
    const label = "Removed handoff";
    setBusy(true);
    setError(null);
    try {
      const nextHandoffs = active.spec.handoffs.filter(
        (h) => !(h.from_room === fromRoom && h.to_room === toRoom),
      );
      const updated = await patchWorkflow(active.id, active.revision, {
        handoffs: nextHandoffs,
      });
      pushUndo(label, previousSpec);
      setActive(updated);
      showToast({
        message: label,
        undoLabel: "Undo",
        onUndo: () => restoreSpecSnapshot(updated.id, updated.revision, previousSpec, label),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not remove handoff.");
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteWorkflow = async (
    wf: { id: string; title: string; lifecycle: string },
    exitWorkspace = false,
  ) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setActionsMenuOpen(false);
    try {
      await archiveWorkflow(wf.id);
      if (exitWorkspace) {
        setActive(null);
        setUndoStack([]);
        navigate("/workflows");
      }
      await refreshList();
      const verb = wf.lifecycle === "live" ? "Archived" : "Deleted";
      showToast({
        message: `${verb} "${wf.title}"`,
        undoLabel: "Undo",
        onUndo: async () => {
          const restored = await restoreWorkflow(wf.id);
          await refreshList();
          setToast(null);
          if (exitWorkspace) {
            setActive(restored);
            navigate(`/workflows/${restored.id}`);
          }
        },
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete workflow.");
    } finally {
      setBusy(false);
    }
  };

  const handleRestoreArchived = async (wfId: string, openAfter = false) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setConfirmPermanentDeleteId(null);
    try {
      const restored = await restoreWorkflow(wfId);
      await refreshList();
      if (openAfter || active?.id === wfId) {
        setActive(restored);
        navigate(`/workflows/${restored.id}`);
      } else {
        setListTab("drafts");
      }
      showToast({ message: `Restored "${restored.title}" as a draft` });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not restore workflow.");
    } finally {
      setBusy(false);
    }
  };

  const handlePermanentDelete = async (wf: { id: string; title: string }) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setConfirmPermanentDeleteId(null);
    try {
      await archiveWorkflow(wf.id, true);
      if (active?.id === wf.id) {
        setActive(null);
        navigate("/workflows");
      }
      await refreshList();
      showToast({ message: `Permanently deleted "${wf.title}"` });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not permanently delete workflow.");
    } finally {
      setBusy(false);
    }
  };

  const handleImportYamlSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = importYamlText.trim();
    if (!text || busy) return;
    setBusy(true);
    setImportError(null);
    try {
      const created = await importWorkflowYaml(text);
      lastLoadedWorkflowIdRef.current = created.id;
      setImportOpen(false);
      setImportYamlText("");
      setActive(created);
      setUndoStack([]);
      setPaneMode("board");
      setSandboxRoomKey(created.spec.rooms[0]?.key ?? "");
      setSandboxEntries([]);
      await refreshList();
      navigate(`/workflows/${created.id}`);
      showToast({ message: `Imported "${created.title}"` });
    } catch (err) {
      setImportError(err instanceof Error ? err.message : "Could not import workflow YAML.");
    } finally {
      setBusy(false);
    }
  };

  const handleSaveAsTemplateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!active || busy) return;
    const name = saveTemplateName.trim();
    if (!name) {
      setSaveTemplateError("Template name is required.");
      return;
    }
    setBusy(true);
    setSaveTemplateError(null);
    try {
      await createTemplate({
        name,
        description: active.spec.description || `Workflow template for ${active.title}`,
        kind: active.spec.rooms.length > 1 ? "group" : "room",
        content: active.compiled_yaml,
        use_case: null,
        read_visibility: "public",
        write_visibility: "private",
      });
      setSaveTemplateOpen(false);
      await refreshList();
      showToast({ message: `Saved "${name}" as a reusable template` });
    } catch (err) {
      setSaveTemplateError(
        err instanceof Error ? err.message : "Could not save workflow as template.",
      );
    } finally {
      setBusy(false);
    }
  };

  const handleExportYaml = async () => {
    if (!active || busy) return;
    setActionsMenuOpen(false);
    try {
      const exported = await exportWorkflowYaml(active.id);
      const blob = new Blob([exported.yaml_text], { type: "application/x-yaml" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = exported.filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      showToast({ message: `Exported ${exported.filename}` });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not export workflow YAML.");
    }
  };

  const handleCopyAiSchema = async () => {
    try {
      await navigator.clipboard.writeText(WORKFLOW_AI_SCHEMA_PROMPT);
      setSchemaCopied(true);
      window.setTimeout(() => setSchemaCopied(false), 2200);
      showToast({
        message: "Prompt copied — paste into your AI, then paste the YAML here",
      });
    } catch {
      setError("Could not copy to clipboard.");
    }
  };

  const handleLinkBuddyRoom = useCallback(
    async (roomId: string | null) => {
      if (!active) return;
      try {
        const updated = await patchWorkflow(active.id, active.revision, {
          buddy_room_id: roomId,
        });
        setActive(updated);
      } catch {
        // Non-fatal: localStorage retains the thread link until next sync.
      }
    },
    [active],
  );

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

  const handleRequirePrivateFirstRoom = async () => {
    if (!active) return;
    const first = active.spec.rooms[0];
    if (first && !first.require_private) {
      await handleUpdateRoom(first.key, { ...first, require_private: true });
    }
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
          matchedTriggers: res.matched_triggers.map((t) => t.pattern || t.reaction || t.kind),
          matchedHandoffs: res.matched_handoffs.map((h) => `${h.from_room}->${h.to_room}`),
        },
      ]);
      if (res.matched_handoffs[0]) {
        const h = res.matched_handoffs[0];
        setActiveHandoffKey(`${h.from_room}->${h.to_room}`);
      }
      const refreshed = await getWorkflow(active.id);
      setActive(refreshed);
      if (web) {
        web.chats.timelines.reload(WEB_SERVER_ID);
      }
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
      if (web) {
        for (const room of active.rooms) {
          if (room.room_id) {
            web.chats.timelines.clearRoom(WEB_SERVER_ID, room.room_id);
          }
        }
        web.chats.timelines.reload(WEB_SERVER_ID);
      }
      const refreshed = await getWorkflow(active.id);
      setActive(refreshed);
      showToast({ message: "Sandbox messages cleared" });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not sweep sandbox.");
    } finally {
      setBusy(false);
    }
  };

  const handleProvisionSandboxAgents = async () => {
    if (!active || provisioningAgents) return;
    setProvisioningAgents(true);
    setError(null);
    try {
      const res = await provisionSandboxAgents(active.id);
      setProvisionNotes(res.notes);
      const refreshed = await getWorkflow(active.id);
      setActive(refreshed);
      if (web) {
        web.chats.timelines.reload(WEB_SERVER_ID);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start sandbox agents.");
    } finally {
      setProvisioningAgents(false);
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
      const parentSummary = active.parent_workflow_id
        ? workflows.find((w) => w.id === active.parent_workflow_id)
        : undefined;
      const live = await applyWorkflowForkToLive(
        active.id,
        parentSummary?.revision,
      );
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

  const startResizeBuddy = (e: React.MouseEvent) => {
    e.preventDefault();
    setDraggingSplit(true);
    const startX = e.clientX;
    const startWidth = buddyWidth;
    let latestWidth = startWidth;
    const onMove = (ev: MouseEvent) => {
      const next = Math.min(760, Math.max(340, startWidth - (ev.clientX - startX)));
      latestWidth = next;
      setBuddyWidth(next);
    };
    const onUp = () => {
      setDraggingSplit(false);
      try {
        window.localStorage.setItem(BUDDY_WIDTH_KEY, String(Math.round(latestWidth)));
      } catch {
        // Ignore storage errors.
      }
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  };

  const renderConnectorLogo = (slug: string, size: number) => (
    <BrandTile slug={slug} name={slug} size={size} />
  );

  // ── View 1: Spotlight Entry View ──────────────────────────────────────────
  if (!active) {
    return (
      <div style={{ flex: 1, minHeight: 0, overflowY: "auto", width: "100%" }}>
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
            margin: "0 auto 14px",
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

        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 8,
            flexWrap: "wrap",
            marginBottom: 30,
          }}
        >
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setImportError(null);
              setImportOpen(true);
            }}
            style={quietBtnStyle}
          >
            <Upload size={12} aria-hidden /> Import YAML
          </button>
        </div>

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

        {(() => {
          const builtinStarters = starters.filter(
            (s) => s.source !== "template" && s.id !== "blank",
          );
          const savedTemplateStarters = starters.filter((s) => s.source === "template");
          const blankStarter = starters.find((s) => s.id === "blank");
          const unifiedStarters = [
            ...savedTemplateStarters,
            ...builtinStarters,
            ...(blankStarter ? [blankStarter] : []),
          ];

          return (
            <div>
              {savedTemplateStarters.length > 0 && (
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "flex-end",
                    marginBottom: 10,
                  }}
                >
                  <button
                    type="button"
                    onClick={() => navigate("/templates")}
                    style={{
                      border: "none",
                      background: "transparent",
                      color: "var(--sw-foreground)",
                      opacity: 0.62,
                      fontSize: 12,
                      fontWeight: 500,
                      cursor: "pointer",
                      padding: "2px 4px",
                    }}
                  >
                    Manage templates ↗
                  </button>
                </div>
              )}
              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))",
                  gap: 16,
                }}
              >
              {unifiedStarters.map((starter: WorkflowStarter) => {
                const roomCount = starter.spec.rooms.length;
                const agentCount = starter.spec.rooms.reduce((sum, r) => sum + r.agents.length, 0);
                const isSavedTemplate = starter.source === "template";
                return (
                  <button
                    key={starter.id}
                    type="button"
                    disabled={busy}
                    onClick={() => startFromSpec(starter.spec, starter.templateId ?? starter.id)}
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
                      minWidth: 0,
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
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
                              flexShrink: 0,
                            }}
                          >
                            <GitBranch size={14} />
                          </div>
                        )}
                        {isSavedTemplate && (
                          <span
                            style={{
                              fontSize: 10.5,
                              fontWeight: 600,
                              padding: "2px 7px",
                              borderRadius: 999,
                              background: "var(--sw-muted)",
                              opacity: 0.8,
                              whiteSpace: "nowrap",
                            }}
                          >
                            Saved
                          </span>
                        )}
                      </div>
                      <span style={{ fontSize: 11.5, opacity: 0.62, whiteSpace: "nowrap" }}>
                        {roomCount} {roomCount === 1 ? "room" : "rooms"} · {agentCount}{" "}
                        {agentCount === 1 ? "agent" : "agents"}
                      </span>
                    </div>
                    <div
                      style={{
                        fontSize: 15,
                        fontWeight: 600,
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                      title={starter.title}
                    >
                      {starter.title}
                    </div>
                    <div
                      title={starter.subtitle}
                      style={{
                        fontSize: 12.5,
                        lineHeight: 1.45,
                        opacity: 0.72,
                        display: "-webkit-box",
                        WebkitLineClamp: 2,
                        WebkitBoxOrient: "vertical",
                        overflow: "hidden",
                      }}
                    >
                      {starter.subtitle}
                    </div>
                  </button>
                );
              })}
              </div>
            </div>
          );
        })()}

        {!loading && workflows.length > 0 && (() => {
          const activeWorkflows = workflows.filter((w) => w.lifecycle !== "archived");
          const draftWorkflows = workflows.filter(
            (w) => w.lifecycle === "draft" || w.lifecycle === "sandbox_fork",
          );
          // Hide completed applied test copies (archived rows that were temporary forks of a live workflow).
          const archivedWorkflows = workflows.filter(
            (w) => w.lifecycle === "archived" && !w.parent_workflow_id,
          );
          const visibleWorkflows =
            listTab === "active"
              ? activeWorkflows
              : listTab === "drafts"
                ? draftWorkflows
                : archivedWorkflows;

          const platformLabel = (platform?: string) => {
            if (!platform || platform === "switch") return "Switch";
            return platform[0].toUpperCase() + platform.slice(1);
          };

          return (
            <div style={{ marginTop: 36 }}>
              <div
                style={{
                  display: "flex",
                  flexWrap: "wrap",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 10,
                  marginBottom: 12,
                }}
              >
                <h2 style={{ fontSize: 14, fontWeight: 600, opacity: 0.68, margin: 0 }}>
                  Your workflows
                </h2>
                <div
                  role="tablist"
                  aria-label="Filter workflows"
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 2,
                    padding: 3,
                    borderRadius: 999,
                    border: "1px solid var(--sw-border)",
                    background: "var(--sw-muted)",
                  }}
                >
                  {(
                    [
                      { id: "active", label: `Active (${activeWorkflows.length})` },
                      { id: "drafts", label: `Drafts (${draftWorkflows.length})` },
                      { id: "archived", label: `Archived (${archivedWorkflows.length})` },
                    ] as const
                  ).map((tab) => {
                    const selected = listTab === tab.id;
                    return (
                      <button
                        key={tab.id}
                        type="button"
                        role="tab"
                        aria-selected={selected}
                        onClick={() => setListTab(tab.id)}
                        style={{
                          border: "none",
                          borderRadius: 999,
                          padding: "4px 11px",
                          fontSize: 12,
                          fontWeight: selected ? 600 : 500,
                          background: selected ? "var(--sw-card)" : "transparent",
                          color: "var(--sw-foreground)",
                          opacity: selected ? 1 : 0.68,
                          boxShadow: selected ? "0 1px 2px rgba(27, 24, 23, 0.08)" : "none",
                          cursor: "pointer",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {tab.label}
                      </button>
                    );
                  })}
                </div>
              </div>

              {listTab === "archived" && (
                <p style={{ fontSize: 12.5, opacity: 0.68, margin: "0 0 12px" }}>
                  Only workflows you archived appear here (completed sandbox test copies are cleaned up automatically). Restore any workflow to pick up where you left off.
                </p>
              )}

              {visibleWorkflows.length === 0 ? (
                <div
                  style={{
                    padding: "20px 16px",
                    borderRadius: 12,
                    border: "1px dashed var(--sw-border)",
                    fontSize: 12.5,
                    opacity: 0.68,
                    textAlign: "center",
                  }}
                >
                  {listTab === "archived"
                    ? "No archived workflows."
                    : listTab === "drafts"
                      ? "No drafts in progress."
                      : "No active workflows yet. Pick a starter above to begin."}
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  {visibleWorkflows.map((wf) => {
                    const isWfLive = wf.lifecycle === "live";
                    const isWfArchived = wf.lifecycle === "archived";
                    const roomsList = wf.room_summaries ?? [];
                    const agentsSummary =
                      wf.agent_names && wf.agent_names.length > 0
                        ? wf.agent_names.map((n) => `@${n}`).join(", ")
                        : `${wf.counts.agents} ${wf.counts.agents === 1 ? "agent" : "agents"}`;

                    return (
                      <div
                        key={wf.id}
                        style={{
                          display: "flex",
                          alignItems: "center",
                          justifyContent: "space-between",
                          gap: 12,
                          padding: "11px 14px",
                          borderRadius: 12,
                          border: "1px solid var(--sw-border)",
                          background: isWfArchived ? "var(--sw-muted)" : "var(--sw-card)",
                          opacity: isWfArchived ? 0.85 : 1,
                        }}
                      >
                        <div style={{ flex: 1, minWidth: 0 }}>
                          <div style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
                            <span
                              style={{
                                width: 8,
                                height: 8,
                                borderRadius: 999,
                                flexShrink: 0,
                                background: isWfLive
                                  ? "var(--sw-success)"
                                  : isWfArchived
                                    ? "var(--sw-foreground)"
                                    : "var(--sw-warning)",
                                opacity: isWfArchived ? 0.35 : 1,
                              }}
                            />
                            <button
                              type="button"
                              onClick={() => navigate(`/workflows/${wf.id}`)}
                              style={{
                                border: "none",
                                background: "transparent",
                                padding: 0,
                                color: "var(--sw-foreground)",
                                fontSize: 14,
                                fontWeight: 600,
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                                cursor: "pointer",
                                textAlign: "left",
                              }}
                            >
                              {wf.title}
                            </button>
                            <span
                              style={{
                                fontSize: 11,
                                fontWeight: 600,
                                padding: "2px 8px",
                                borderRadius: 999,
                                background: isWfLive
                                  ? "var(--sw-success-muted, rgba(21,128,61,0.12))"
                                  : isWfArchived
                                    ? "var(--sw-card)"
                                    : "rgba(245, 158, 11, 0.14)",
                                color: isWfLive
                                  ? "var(--sw-success, #15803d)"
                                  : isWfArchived
                                    ? "var(--sw-foreground)"
                                    : "var(--sw-warning, #b45309)",
                                opacity: isWfArchived ? 0.7 : 1,
                                textTransform: "capitalize",
                                flexShrink: 0,
                              }}
                            >
                              {wf.lifecycle === "sandbox_fork"
                                ? "Test copy"
                                : wf.lifecycle.replace("_", " ")}
                            </span>
                          </div>

                          <div
                            style={{
                              display: "flex",
                              flexWrap: "wrap",
                              alignItems: "center",
                              gap: 6,
                              marginTop: 5,
                              fontSize: 12,
                              opacity: 0.75,
                            }}
                          >
                            {isWfLive && roomsList.length > 0 ? (
                              roomsList.map((room) => (
                                <button
                                  key={room.key}
                                  type="button"
                                  disabled={!room.room_id}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    if (room.room_id) {
                                      navigate(`/chats/rooms/${room.room_id}`);
                                    }
                                  }}
                                  style={{
                                    display: "inline-flex",
                                    alignItems: "center",
                                    gap: 4,
                                    padding: "1px 8px",
                                    borderRadius: 999,
                                    border: "1px solid var(--sw-border)",
                                    background: "var(--sw-muted)",
                                    color: "var(--sw-foreground)",
                                    fontSize: 11.5,
                                    fontWeight: 500,
                                    cursor: room.room_id ? "pointer" : "default",
                                    whiteSpace: "nowrap",
                                  }}
                                  title={`Open ${room.name} (${platformLabel(room.platform)})`}
                                >
                                  {room.name} · {platformLabel(room.platform)} ↗
                                </button>
                              ))
                            ) : (
                              <span>
                                {roomsList.length > 0
                                  ? roomsList.map((r) => r.name).join(", ")
                                  : `${wf.counts.rooms} ${wf.counts.rooms === 1 ? "room" : "rooms"}`}
                              </span>
                            )}
                            <span>·</span>
                            <span>
                              {isWfArchived ? "Sandbox agents removed" : agentsSummary}
                            </span>
                          </div>
                        </div>

                        <div
                          style={{
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 6,
                            flexShrink: 0,
                            whiteSpace: "nowrap",
                          }}
                        >
                          {isWfArchived ? (
                            confirmPermanentDeleteId === wf.id ? (
                              <>
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() => setConfirmPermanentDeleteId(null)}
                                  style={{ ...quietBtnStyle, height: 28, padding: "0 10px" }}
                                >
                                  Cancel
                                </button>
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() => void handlePermanentDelete(wf)}
                                  style={{
                                    ...solidBtnStyle,
                                    height: 28,
                                    padding: "0 12px",
                                    background: "var(--sw-destructive, #dc2626)",
                                    color: "#ffffff",
                                  }}
                                >
                                  Confirm delete
                                </button>
                              </>
                            ) : (
                              <>
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() => void handleRestoreArchived(wf.id, false)}
                                  style={{ ...solidBtnStyle, height: 28, padding: "0 12px" }}
                                >
                                  Restore
                                </button>
                                <button
                                  type="button"
                                  disabled={busy}
                                  aria-label={`Delete ${wf.title} permanently`}
                                  title="Delete permanently"
                                  onClick={() => setConfirmPermanentDeleteId(wf.id)}
                                  style={{
                                    ...quietBtnStyle,
                                    height: 28,
                                    padding: "0 10px",
                                    color: "var(--sw-destructive, #dc2626)",
                                  }}
                                >
                                  <Trash2 size={12} aria-hidden /> Delete
                                </button>
                              </>
                            )
                          ) : (
                            <>
                              <button
                                type="button"
                                onClick={() => navigate(`/workflows/${wf.id}`)}
                                style={{ ...solidBtnStyle, height: 28, padding: "0 12px" }}
                              >
                                {isWfLive ? "Open" : "Continue"}
                              </button>
                              <button
                                type="button"
                                disabled={busy}
                                aria-label={
                                  isWfLive ? `Archive ${wf.title}` : `Delete ${wf.title}`
                                }
                                title={isWfLive ? "Archive workflow" : "Delete draft"}
                                onClick={() => void handleDeleteWorkflow(wf, false)}
                                style={{
                                  width: 28,
                                  height: 28,
                                  borderRadius: 8,
                                  border: "none",
                                  background: "transparent",
                                  color: "var(--sw-foreground)",
                                  opacity: 0.45,
                                  display: "inline-flex",
                                  alignItems: "center",
                                  justifyContent: "center",
                                  cursor: "pointer",
                                  flexShrink: 0,
                                }}
                              >
                                <Trash2 size={14} aria-hidden />
                              </button>
                            </>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          );
        })()}

        {importOpen && (
          <div
            role="dialog"
            aria-modal="true"
            aria-label="Import workflow YAML"
            style={{
              position: "fixed",
              inset: 0,
              zIndex: 80,
              background: "rgba(27, 24, 23, 0.42)",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              padding: 20,
            }}
            onClick={() => setImportOpen(false)}
          >
            <form
              onSubmit={handleImportYamlSubmit}
              onClick={(e) => e.stopPropagation()}
              style={{
                width: "100%",
                maxWidth: 560,
                borderRadius: 18,
                border: "1px solid var(--sw-border)",
                background: "var(--sw-card)",
                padding: 20,
                boxShadow: "0 24px 60px rgba(27, 24, 23, 0.24)",
                display: "flex",
                flexDirection: "column",
                gap: 12,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <div>
                  <div style={{ fontSize: 16, fontWeight: 600 }}>Import workflow YAML</div>
                  <div style={{ fontSize: 12.5, opacity: 0.68, marginTop: 2 }}>
                    Paste or upload a portable <code>switch.workflow/v1</code> bundle. Connectors stay optional.
                  </div>
                </div>
                <button
                  type="button"
                  aria-label="Close import dialog"
                  onClick={() => setImportOpen(false)}
                  style={{
                    border: "none",
                    background: "transparent",
                    cursor: "pointer",
                    opacity: 0.6,
                    padding: 4,
                  }}
                >
                  <X size={16} />
                </button>
              </div>

              <div
                style={{
                  padding: "10px 12px",
                  borderRadius: 12,
                  background: "var(--sw-muted)",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 10,
                  flexWrap: "wrap",
                }}
              >
                <span style={{ fontSize: 12, opacity: 0.78, lineHeight: 1.4 }}>
                  Building with Claude, ChatGPT, or Cursor? Copy the prompt, then paste the YAML below.
                </span>
                <button
                  type="button"
                  onClick={() => void handleCopyAiSchema()}
                  style={{
                    ...quietBtnStyle,
                    height: 28,
                    fontSize: 11.5,
                    flexShrink: 0,
                  }}
                >
                  {schemaCopied ? (
                    <>
                      <Check size={12} aria-hidden /> Prompt copied
                    </>
                  ) : (
                    <>
                      <Copy size={12} aria-hidden /> Copy prompt for your own AI
                    </>
                  )}
                </button>
              </div>

              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <label
                  style={{
                    ...quietBtnStyle,
                    cursor: "pointer",
                  }}
                >
                  <Upload size={12} aria-hidden /> Choose .yaml file
                  <input
                    type="file"
                    accept=".yaml,.yml,text/yaml,text/plain"
                    style={{ display: "none" }}
                    onChange={(e) => {
                      const file = e.target.files?.[0];
                      if (!file) return;
                      file.text().then((content) => setImportYamlText(content)).catch(() => {
                        setImportError("Could not read selected file.");
                      });
                    }}
                  />
                </label>
              </div>

              <textarea
                aria-label="Workflow YAML content"
                rows={11}
                value={importYamlText}
                onChange={(e) => setImportYamlText(e.target.value)}
                placeholder={"schema: switch.workflow/v1\ntitle: My Workflow\nrooms:\n  - key: main\n    name: \"#main\"\n    role: Describe what agents should handle."}
                style={{
                  width: "100%",
                  borderRadius: 12,
                  border: "1px solid var(--sw-border)",
                  background: "var(--sw-muted)",
                  color: "var(--sw-foreground)",
                  padding: 12,
                  fontSize: 12,
                  fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
                  lineHeight: 1.5,
                  resize: "vertical",
                }}
              />

              {importError && (
                <div
                  role="alert"
                  style={{
                    padding: "8px 10px",
                    borderRadius: 10,
                    background: "var(--sw-destructive-muted)",
                    color: "var(--sw-destructive)",
                    fontSize: 12,
                  }}
                >
                  {importError}
                </div>
              )}

              <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                <button
                  type="button"
                  onClick={() => setImportOpen(false)}
                  style={quietBtnStyle}
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={!importYamlText.trim() || busy}
                  style={{
                    ...solidBtnStyle,
                    opacity: importYamlText.trim() && !busy ? 1 : 0.45,
                  }}
                >
                  <Upload size={12} aria-hidden /> Import workflow
                </button>
              </div>
            </form>
          </div>
        )}

        {toast && (
          <div
            role="status"
            aria-live="polite"
            style={toastContainerStyle}
          >
            <span>{toast.message}</span>
            {toast.undoLabel && toast.onUndo && (
              <button
                type="button"
                onClick={() => void toast.onUndo?.()}
                style={toastUndoBtnStyle}
              >
                <Undo2 size={12} aria-hidden /> {toast.undoLabel}
              </button>
            )}
            <button
              type="button"
              aria-label="Dismiss notification"
              onClick={() => setToast(null)}
              style={{ border: "none", background: "transparent", color: "inherit", opacity: 0.65, cursor: "pointer", padding: 2 }}
            >
              <X size={12} />
            </button>
          </div>
        )}
      </div>
      </div>
    );
  }

  // ── View 2: Rehearsal Stage (Option 1A) ───────────────────────────────────
  const isArchived = active.lifecycle === "archived";
  const isSandbox = active.lifecycle === "draft" || active.lifecycle === "sandbox_fork";
  const allRooms = active.spec.rooms;
  const selectedSandboxRoom =
    allRooms.find((r) => r.key === sandboxRoomKey) ?? allRooms[0];
  const selectedSandboxRoomView = active.rooms.find(
    (r) => r.key === selectedSandboxRoom?.key,
  );
  const liveSandboxRoomId =
    web && selectedSandboxRoomView?.room_id ? selectedSandboxRoomView.room_id : null;

  const liveAgentsInRoom = selectedSandboxRoomView?.agent_names ?? [];
  const liveGrantsInRoom = selectedSandboxRoomView?.granted_connectors ?? [];
  const totalLiveAgents = active.rooms.reduce((sum, r) => sum + (r.agent_names?.length ?? 0), 0);
  const visibleAgents = liveAgentsInRoom.slice(0, 3);
  const extraAgentsCount = Math.max(0, liveAgentsInRoom.length - visibleAgents.length);
  const roomEntries = sandboxEntries.filter((e) => e.roomKey === selectedSandboxRoom?.key);
  const latestEntry = roomEntries[roomEntries.length - 1];
  const activeConnectorsOnBoard = active.spec.rooms.flatMap((r) =>
    r.connectors.filter((c) => c.tier !== "off").map((c) => ({ roomKey: r.key, ...c })),
  );

  const compactToolbar = toolbarWidth < 760;
  const tightToolbar = toolbarWidth < 600;

  // Adaptive top room switcher (1A): 1 room = plain label; 2–3 = direct pills; 4+ = 2 pills + clean room-only overflow menu.
  const renderCenterAnchor = () => {
    if (paneMode === "board" || !selectedSandboxRoom) {
      return (
        <div
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 8,
            minWidth: 0,
          }}
        >
          <span
            style={{
              fontSize: 13.5,
              fontWeight: 600,
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {active.title}
          </span>
          <span style={{ fontSize: 11.5, opacity: 0.55, whiteSpace: "nowrap" }}>
            {active.lifecycle === "live"
              ? "Live"
              : active.lifecycle === "sandbox_fork"
                ? "Test Copy"
                : active.lifecycle === "archived"
                  ? "Archived"
                  : "Draft"}
          </span>
        </div>
      );
    }

    if (allRooms.length === 1) {
      return (
        <span
          style={{
            fontSize: 13.5,
            fontWeight: 600,
            letterSpacing: "-0.01em",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
            maxWidth: "100%",
          }}
        >
          {selectedSandboxRoom.name}
        </span>
      );
    }

    const isDirect = !compactToolbar && allRooms.length <= 3;
    const primaryTwo = allRooms.slice(0, 2);
    const visibleRooms = compactToolbar
      ? [selectedSandboxRoom]
      : isDirect
        ? allRooms
        : primaryTwo.some((r) => r.key === selectedSandboxRoom.key)
          ? primaryTwo
          : [primaryTwo[0], selectedSandboxRoom];
    const overflowCount = allRooms.length - visibleRooms.length;

    return (
      <div
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 2,
          padding: 3,
          borderRadius: 10,
          background: "var(--sw-muted)",
        }}
      >
        {visibleRooms.map((room) => {
          const isCurrent = room.key === selectedSandboxRoom.key;
          const handoffHit =
            activeHandoffKey !== null && activeHandoffKey.endsWith(`->${room.key}`);
          return (
            <button
              key={room.key}
              type="button"
              onClick={() => setSandboxRoomKey(room.key)}
              style={{
                border: "none",
                borderRadius: 7,
                padding: "4px 10px",
                fontSize: 12.5,
                fontWeight: isCurrent ? 600 : 500,
                background: isCurrent ? "var(--sw-card)" : "transparent",
                color: "var(--sw-foreground)",
                opacity: isCurrent ? 1 : 0.68,
                boxShadow: isCurrent ? "0 1px 2px rgba(27, 24, 23, 0.08)" : "none",
                cursor: "pointer",
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                whiteSpace: "nowrap",
              }}
            >
              {room.name}
              {room.require_private && <Lock size={11} aria-hidden style={{ opacity: 0.6 }} />}
              {handoffHit && (
                <span
                  aria-label="Escalation received"
                  style={{
                    width: 6,
                    height: 6,
                    borderRadius: 999,
                    background: "var(--sw-success, #15803d)",
                  }}
                />
              )}
            </button>
          );
        })}

        {overflowCount > 0 && (
          <div ref={overflowRef} style={{ position: "relative" }}>
            <button
              type="button"
              aria-expanded={overflowRoomsOpen}
              onClick={() => setOverflowRoomsOpen((prev) => !prev)}
              style={{
                border: "none",
                borderRadius: 7,
                padding: "4px 9px",
                fontSize: 12.5,
                fontWeight: 500,
                background: overflowRoomsOpen ? "var(--sw-card)" : "transparent",
                color: "var(--sw-foreground)",
                opacity: 0.78,
                cursor: "pointer",
                display: "inline-flex",
                alignItems: "center",
                gap: 3,
                whiteSpace: "nowrap",
              }}
            >
              +{overflowCount} <ChevronDown size={12} aria-hidden />
            </button>

            {overflowRoomsOpen && (
              <div
                role="menu"
                aria-label="All workflow rooms"
                style={{
                  position: "absolute",
                  top: 34,
                  right: 0,
                  minWidth: 210,
                  padding: 5,
                  borderRadius: 12,
                  border: "1px solid var(--sw-border)",
                  background: "var(--sw-card)",
                  boxShadow: "0 16px 40px rgba(27, 24, 23, 0.16)",
                  zIndex: 60,
                  display: "flex",
                  flexDirection: "column",
                  gap: 2,
                }}
              >
                {allRooms.map((room) => {
                  const isCurrent = room.key === selectedSandboxRoom.key;
                  const handoffHit =
                    activeHandoffKey !== null && activeHandoffKey.endsWith(`->${room.key}`);
                  return (
                    <button
                      key={room.key}
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setSandboxRoomKey(room.key);
                        setOverflowRoomsOpen(false);
                      }}
                      style={{
                        border: "none",
                        borderRadius: 8,
                        padding: "7px 10px",
                        fontSize: 12.5,
                        fontWeight: isCurrent ? 600 : 500,
                        background: isCurrent ? "var(--sw-muted)" : "transparent",
                        color: "var(--sw-foreground)",
                        cursor: "pointer",
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 10,
                        textAlign: "left",
                      }}
                    >
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                        {room.name}
                        {room.require_private && <Lock size={11} aria-hidden style={{ opacity: 0.6 }} />}
                      </span>
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 11, opacity: 0.6 }}>
                        {handoffHit && (
                          <span
                            style={{
                              width: 6,
                              height: 6,
                              borderRadius: 999,
                              background: "var(--sw-success, #15803d)",
                            }}
                          />
                        )}
                        {room.agents.length}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </div>
    );
  };

  const studioToolbarContent = (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 6,
        width: "100%",
        minWidth: 0,
      }}
    >
      {/* Left: Quiet Back Link + Segmented Mode Pill */}
      <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
        <button
          type="button"
          aria-label="Back to Workflows"
          title="Back to Workflows"
          onClick={() => {
            setActive(null);
            navigate("/workflows");
          }}
          style={{
            ...backLinkStyle,
            padding: tightToolbar ? "0 4px" : backLinkStyle.padding,
          }}
        >
          <ChevronLeft size={15} aria-hidden /> {!tightToolbar && "Workflows"}
        </button>

        <div
          role="tablist"
          aria-label="Workspace view"
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 2,
            padding: 2,
            borderRadius: 999,
            border: "1px solid var(--sw-border)",
            background: topBarSlot ? "rgba(255, 255, 255, 0.55)" : "var(--sw-muted)",
          }}
        >
          <button
            type="button"
            role="tab"
            aria-selected={paneMode === "board"}
            onClick={() => {
              setPaneMode("board");
              setExpandedPane(null);
            }}
            style={segmentedTabStyle(paneMode === "board")}
          >
            Board
          </button>
          {isSandbox && (
            <button
              type="button"
              role="tab"
              aria-selected={paneMode === "sandbox"}
              onClick={() => {
                setPaneMode("sandbox");
                setExpandedPane(null);
              }}
              style={segmentedTabStyle(paneMode === "sandbox")}
            >
              {compactToolbar ? "Sandbox" : "Sandbox Room"}
            </button>
          )}
        </div>
      </div>

      {/* Center: Adaptive Room Pills (in Sandbox, moved to amber strip when tight) or Workflow Title (in Board, hidden when compact) */}
      <div
        style={{
          flex: "1 1 0",
          minWidth: 0,
          overflow: paneMode === "board" ? "hidden" : "visible",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        {(paneMode === "board" && compactToolbar) || (paneMode === "sandbox" && tightToolbar)
          ? null
          : renderCenterAnchor()}
      </div>

      {/* Right: Quiet YAML (Board only) + Overflow Menu + Primary CTA + Switch Buddy Toggle */}
      <div style={{ display: "flex", alignItems: "center", justifyContent: "flex-end", gap: 5, flexShrink: 0 }}>
        {paneMode === "board" && !compactToolbar && undoStack.length > 0 && (
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleUndoBoardEdit()}
            title={`Undo: ${undoStack[undoStack.length - 1]?.label ?? "last edit"}`}
            style={quietBtnStyle}
          >
            <Undo2 size={12} aria-hidden /> Undo
          </button>
        )}

        {paneMode === "board" && !tightToolbar && (
          <button
            type="button"
            onClick={() => setShowYaml((prev) => !prev)}
            style={quietBtnStyle}
          >
            <Code size={13} aria-hidden /> {showYaml ? "Hide YAML" : "YAML"}
          </button>
        )}

        <div ref={actionsMenuRef} style={{ position: "relative" }}>
          <button
            type="button"
            aria-label="Workflow actions"
            aria-expanded={actionsMenuOpen}
            onClick={() => setActionsMenuOpen((prev) => !prev)}
            style={{
              ...quietBtnStyle,
              padding: "0 8px",
            }}
          >
            <MoreHorizontal size={14} aria-hidden />
          </button>
          {actionsMenuOpen && (
            <div
              role="menu"
              aria-label="Workflow actions"
              style={{
                position: "absolute",
                top: 34,
                right: 0,
                minWidth: 210,
                padding: 5,
                borderRadius: 12,
                border: "1px solid var(--sw-border)",
                background: "var(--sw-popover, var(--sw-card))",
                boxShadow: "0 16px 40px rgba(27, 24, 23, 0.16)",
                zIndex: 70,
                display: "flex",
                flexDirection: "column",
                gap: 2,
              }}
            >
              <button
                type="button"
                role="menuitem"
                disabled={undoStack.length === 0 || busy}
                onClick={() => {
                  setActionsMenuOpen(false);
                  void handleUndoBoardEdit();
                }}
                style={{
                  ...menuItemStyle,
                  opacity: undoStack.length === 0 ? 0.45 : 1,
                }}
              >
                <Undo2 size={13} aria-hidden /> Undo last edit
              </button>
              <button
                type="button"
                role="menuitem"
                disabled={busy}
                onClick={() => {
                  setActionsMenuOpen(false);
                  setSaveTemplateName(active.title);
                  setSaveTemplateError(null);
                  setSaveTemplateOpen(true);
                }}
                style={menuItemStyle}
              >
                <Sparkles size={13} aria-hidden /> Save as template
              </button>
              <button
                type="button"
                role="menuitem"
                disabled={busy}
                onClick={() => {
                  setActionsMenuOpen(false);
                  void startFromSpec(
                    {
                      ...active.spec,
                      title: `${active.title} (Copy)`,
                      buddy_room_id: null,
                      rooms: active.spec.rooms.map((r) => ({ ...r, room_id: null })),
                    },
                    active.source_template_id ?? undefined,
                  );
                }}
                style={menuItemStyle}
              >
                <Copy size={13} aria-hidden /> Duplicate to new draft
              </button>
              {paneMode === "board" && tightToolbar && (
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setActionsMenuOpen(false);
                    setShowYaml((prev) => !prev);
                  }}
                  style={menuItemStyle}
                >
                  <Code size={13} aria-hidden /> {showYaml ? "Hide YAML" : "View YAML"}
                </button>
              )}
              <button
                type="button"
                role="menuitem"
                onClick={() => void handleExportYaml()}
                style={menuItemStyle}
              >
                <Download size={13} aria-hidden /> Export .workflow.yaml
              </button>
              {isSandbox && (
                <button
                  type="button"
                  role="menuitem"
                  disabled={busy}
                  onClick={() => {
                    setActionsMenuOpen(false);
                    void handleSweepSandbox();
                  }}
                  style={menuItemStyle}
                >
                  <Eraser size={13} aria-hidden /> Sweep sandbox messages
                </button>
              )}
              {!isArchived && (
                <>
                  <div style={{ borderTop: "1px solid var(--sw-border)", margin: "4px 0" }} />
                  <button
                    type="button"
                    role="menuitem"
                    disabled={busy}
                    onClick={() => void handleDeleteWorkflow(active, true)}
                    style={{
                      ...menuItemStyle,
                      color: "var(--sw-destructive, #dc2626)",
                    }}
                  >
                    <Trash2 size={13} aria-hidden />
                    {active.lifecycle === "live" ? "Archive workflow" : "Delete draft"}
                  </button>
                </>
              )}
            </div>
          )}
        </div>

        {active.lifecycle === "draft" && (
          <button
            type="button"
            aria-label="Clean up & Go Live"
            onClick={() => {
              setGoLiveError(null);
              setGoLiveOpen(true);
            }}
            style={solidBtnStyle}
          >
            <Sparkles size={13} aria-hidden /> {compactToolbar ? "Go Live" : "Clean up & Go Live"}
          </button>
        )}

        {active.lifecycle === "live" && (
          <>
            {active.rooms[0]?.room_id && (
              <button
                type="button"
                onClick={() => navigate(`/chats/rooms/${active.rooms[0].room_id}`)}
                style={quietBtnStyle}
              >
                Open Live Room →
              </button>
            )}
            <button type="button" disabled={busy} onClick={handleForkSandbox} style={solidBtnStyle}>
              Test change in Sandbox
            </button>
          </>
        )}

        {active.lifecycle === "sandbox_fork" && (
          <button type="button" disabled={busy} onClick={handleApplyToLive} style={solidBtnStyle}>
            <RefreshCw size={13} aria-hidden /> Apply changes to Live
          </button>
        )}

        <button
          type="button"
          aria-label="Toggle Switch Buddy"
          aria-pressed={buddyOpen}
          title={buddyOpen ? "Hide Switch Buddy" : "Open Switch Buddy"}
          onClick={() => {
            setBuddyOpen((prev) => {
              const next = !prev;
              if (!next && expandedPane === "buddy") setExpandedPane(null);
              return next;
            });
          }}
          style={{
            position: "relative",
            width: 30,
            height: 30,
            padding: 0,
            borderRadius: 999,
            border: buddyOpen
              ? "1.5px solid var(--sw-primary)"
              : "1.5px solid var(--sw-border)",
            background: "var(--sw-card)",
            boxShadow: buddyOpen ? "0 0 0 3px rgba(14, 144, 191, 0.16)" : "none",
            cursor: "pointer",
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            flexShrink: 0,
          }}
        >
          <img
            src="/switch-buddy.png"
            alt="Switch Buddy"
            style={{ width: 24, height: 24, borderRadius: 999, objectFit: "cover", display: "block" }}
          />
          {buddyOnline && (
            <span
              aria-hidden
              style={{
                position: "absolute",
                right: -1,
                bottom: -1,
                width: 8,
                height: 8,
                borderRadius: 999,
                background: "var(--sw-success, #15803d)",
                border: "2px solid var(--sw-card)",
              }}
            />
          )}
        </button>
      </div>
    </div>
  );

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
        overflow: "hidden",
        position: "relative",
      }}
    >
      {/* Portal studio navigation into the blue TopBar when mounted inside PageShell;
          fall back to a slim 44px inline header in standalone unit tests. */}
      {topBarSlot ? (
        createPortal(studioToolbarContent, topBarSlot)
      ) : (
        <header
          style={{
            height: 44,
            flexShrink: 0,
            padding: "0 14px",
            borderBottom: "1px solid var(--sw-border)",
            background: "var(--sw-card)",
            display: "flex",
            alignItems: "center",
          }}
        >
          {studioToolbarContent}
        </header>
      )}

      {isArchived && (
        <div
          role="status"
          style={{
            padding: "10px 18px",
            background: "var(--sw-muted)",
            borderBottom: "1px solid var(--sw-border)",
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexShrink: 0,
            fontSize: 12.5,
          }}
        >
          <div>
            <strong>
              {active.parent_workflow_id
                ? "These changes were published to your live workflow."
                : "This workflow draft is archived."}
            </strong>{" "}
            <span style={{ opacity: 0.72 }}>
              {active.parent_workflow_id
                ? "This temporary sandbox test copy is read-only and its sandbox agents were cleaned up."
                : "Read-only snapshot — sandbox agents were cleaned up, so no edits or syncs can run here."}
            </span>
          </div>
          {active.parent_workflow_id ? (
            <button
              type="button"
              onClick={() => navigate(`/workflows/${active.parent_workflow_id}`)}
              style={{ ...solidBtnStyle, height: 28, padding: "0 12px" }}
            >
              Go to Live Workflow →
            </button>
          ) : (
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleRestoreArchived(active.id, true)}
              style={{ ...solidBtnStyle, height: 28, padding: "0 12px" }}
            >
              Restore Draft
            </button>
          )}
        </div>
      )}

      {error && (
        <div
          role="alert"
          style={{
            margin: "10px 18px 0",
            padding: "9px 14px",
            borderRadius: 10,
            background: "var(--sw-destructive-muted)",
            color: "var(--sw-destructive)",
            fontSize: 12.5,
            flexShrink: 0,
          }}
        >
          {error}
        </div>
      )}

      {/* Main Split: Center Stage (Board or Full-Height Rehearsal Sandbox) + Resizable Right Buddy Panel */}
      <div
        style={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          overflow: "hidden",
          userSelect: draggingSplit ? "none" : "auto",
        }}
      >
        {expandedPane !== "buddy" && (
        <div
          role="region"
          aria-label="Workflow stage"
          style={{
            flex: 1,
            minWidth: 0,
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            overflow: paneMode === "board" ? "auto" : "hidden",
          }}
        >
          {paneMode === "board" ? (
            <div style={{ maxWidth: 700, width: "100%", margin: "0 auto", padding: "18px 24px 220px" }}>
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 10,
                  marginBottom: 12,
                }}
              >
                <h1
                  style={{
                    margin: 0,
                    fontSize: 18,
                    fontWeight: 600,
                    letterSpacing: "-0.02em",
                    lineHeight: 1.3,
                  }}
                >
                  {active.title}
                </h1>
              </div>
              {/* Pattern I: Calm, Non-Blocking Inline Readiness Strip (connectors remain strictly optional) */}
              {isSandbox && (
                <div
                  aria-label="Workflow readiness"
                  style={{
                    marginBottom: 14,
                    padding: "9px 14px",
                    borderRadius: 12,
                    border: "1px solid var(--sw-border)",
                    background: "var(--sw-card)",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                    flexWrap: "wrap",
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", fontSize: 12 }}>
                    {activeConnectorsOnBoard.length === 0 ? (
                      <span style={{ opacity: 0.65 }}>No external connectors required</span>
                    ) : (
                      activeConnectorsOnBoard.slice(0, 4).map((c) => {
                        const st = active.connectors.find((s) => s.service === c.service);
                        const isConn = st?.connected === true;
                        return (
                          <span
                            key={`${c.roomKey}-${c.service}`}
                            style={{
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 5,
                              padding: "2px 9px",
                              borderRadius: 999,
                              background: "var(--sw-muted)",
                              fontSize: 11.5,
                            }}
                          >
                            <span
                              aria-hidden
                              style={{
                                width: 6,
                                height: 6,
                                borderRadius: 999,
                                background: isConn
                                  ? "var(--sw-success, #15803d)"
                                  : "var(--sw-warning, #b45309)",
                              }}
                            />
                            <strong>{c.service}</strong>
                            <span style={{ opacity: 0.72 }}>
                              {c.scope
                                ? `${c.scope} (${c.tier})`
                                : isConn
                                  ? `${c.tier} · optional scope`
                                  : "optional · sample data"}
                            </span>
                          </span>
                        );
                      })
                    )}
                    <span style={{ opacity: 0.55 }}>
                      {totalLiveAgents > 0
                        ? `${totalLiveAgents} sandbox ${totalLiveAgents === 1 ? "agent" : "agents"} live`
                        : "Sandbox agents ready to start"}
                    </span>
                  </div>

                  <div style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                    <button
                      type="button"
                      disabled={provisioningAgents || busy}
                      onClick={handleProvisionSandboxAgents}
                      style={quietBtnStyle}
                    >
                      <Bot size={12} aria-hidden />
                      {provisioningAgents
                        ? "Starting..."
                        : totalLiveAgents > 0
                          ? "Sync agents"
                          : "Start agents"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setPaneMode("sandbox")}
                      style={subtleInlineActionStyle}
                    >
                      Open Sandbox Room →
                    </button>
                  </div>
                </div>
              )}

              {!isArchived &&
                active.source_template_id === "custom-prompt" &&
                active.revision === 1 &&
                active.title === "New Workflow" && (
                  <div
                    role="status"
                    style={{
                      marginBottom: 14,
                      padding: "11px 14px",
                      borderRadius: 12,
                      border: "1px solid var(--sw-border)",
                      background: "var(--sw-muted)",
                      fontSize: 12.5,
                      lineHeight: 1.5,
                    }}
                  >
                    <strong>Shaping your workflow from your requirements.</strong>{" "}
                    <span style={{ opacity: 0.75 }}>
                      Switch Buddy on the right will update this board with rooms, agents, and
                      access as you align — or edit this blank board directly.
                    </span>
                  </div>
                )}

              <WorkflowBoard
                spec={active.spec}
                connectors={active.connectors}
                isSandbox={isSandbox}
                activeHandoffKey={activeHandoffKey}
                renderConnectorLogo={renderConnectorLogo}
                onSetConnectorTier={isArchived ? undefined : handleSetConnectorTier}
                onRemoveConnector={isArchived ? undefined : handleRemoveConnector}
                onConnectService={(slug) =>
                  navigate(`/connectors/${slug}`, {
                    state: {
                      back: {
                        label: active.title,
                        to: `/workflows/${active.id}`,
                      },
                    },
                  })
                }
                getRoomAgentAction={(roomKey) => {
                  const roomView = active.rooms.find((r) => r.key === roomKey);
                  const firstAgentId = roomView?.agent_ids?.[0];
                  if (!firstAgentId) return null;
                  const agentName = roomView?.agent_names?.[0];
                  return {
                    label: agentName ? `@${agentName} permissions` : "Agent permissions",
                    onClick: () =>
                      navigate(
                        `/chats/agents/${encodeURIComponent(firstAgentId)}?section=connectors`,
                      ),
                  };
                }}
                loadConnectorResources={listConnectorResources}
                onUpdateRoom={isArchived ? undefined : handleUpdateRoom}
                onRemoveRoom={isArchived ? undefined : handleRemoveRoom}
                onRemoveHandoff={isArchived ? undefined : handleRemoveHandoff}
                onAddRoom={isArchived ? undefined : handleAddRoom}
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
                      maxHeight: 380,
                      overflowY: "auto",
                      overflowX: "auto",
                      whiteSpace: "pre-wrap",
                      overflowWrap: "anywhere",
                      wordBreak: "break-word",
                    }}
                  >
                    {active.compiled_yaml}
                  </pre>
                </section>
              )}
            </div>
          ) : (
            /* Edge-to-Edge Full-Height Sandbox Stage (single unified 38px amber-tinted strip) */
            <div
              style={{
                flex: 1,
                minHeight: 0,
                width: "100%",
                display: "flex",
                flexDirection: "column",
                overflow: "hidden",
                background: "var(--sw-card)",
              }}
            >
              {/* Single Unified 38px Sandbox + Agent Strip */}
              {selectedSandboxRoom && (
                <div
                  style={{
                    height: 38,
                    flexShrink: 0,
                    padding: "0 14px",
                    backgroundColor: "rgba(245, 158, 11, 0.06)",
                    backgroundImage:
                      "radial-gradient(rgba(180, 120, 42, 0.16) 1px, transparent 1px)",
                    backgroundSize: "14px 14px",
                    borderBottom: "1px solid rgba(217, 119, 6, 0.22)",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                  }}
                >
                  <div
                    style={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 8,
                      minWidth: 0,
                      overflow: "hidden",
                    }}
                  >
                    <span
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 5,
                        fontSize: 10.5,
                        fontWeight: 700,
                        letterSpacing: "0.05em",
                        textTransform: "uppercase",
                        color: "var(--sw-warning, #b45309)",
                        whiteSpace: "nowrap",
                        flexShrink: 0,
                      }}
                    >
                      <span
                        aria-hidden
                        style={{
                          width: 6,
                          height: 6,
                          borderRadius: 999,
                          background: "var(--sw-warning, #b45309)",
                        }}
                      />
                      {tightToolbar ? "Sandbox" : "Sandbox · Dry-run"}
                    </span>
                    {tightToolbar && allRooms.length > 1 && (
                      <select
                        aria-label="Sandbox room"
                        value={selectedSandboxRoom.key}
                        onChange={(e) => setSandboxRoomKey(e.target.value)}
                        style={{
                          height: 24,
                          maxWidth: 130,
                          borderRadius: 6,
                          border: "1px solid var(--sw-border)",
                          background: "var(--sw-card)",
                          color: "var(--sw-foreground)",
                          fontSize: 11.5,
                          fontWeight: 600,
                          padding: "0 6px",
                          flexShrink: 0,
                        }}
                      >
                        {allRooms.map((r) => (
                          <option key={r.key} value={r.key}>
                            {r.name}
                          </option>
                        ))}
                      </select>
                    )}
                    <span aria-hidden style={{ opacity: 0.28 }}>|</span>
                    {visibleAgents.length > 0 ? (
                      <div style={{ display: "inline-flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                        {visibleAgents.map((name, idx) => {
                          const pal = AGENT_AVATAR_PALETTE[idx % AGENT_AVATAR_PALETTE.length];
                          return (
                            <span
                              key={name}
                              style={{
                                display: "inline-flex",
                                alignItems: "center",
                                gap: 5,
                                fontSize: 12,
                                fontWeight: 500,
                                padding: "2px 8px 2px 3px",
                                borderRadius: 999,
                                background: "var(--sw-card)",
                                border: "1px solid var(--sw-border)",
                                whiteSpace: "nowrap",
                              }}
                            >
                              <span
                                aria-hidden
                                style={{
                                  width: 17,
                                  height: 17,
                                  borderRadius: 999,
                                  background: pal.bg,
                                  color: pal.fg,
                                  fontSize: 8.5,
                                  fontWeight: 700,
                                  display: "inline-flex",
                                  alignItems: "center",
                                  justifyContent: "center",
                                }}
                              >
                                {agentInitials(name)}
                              </span>
                              @{name}
                            </span>
                          );
                        })}
                        {extraAgentsCount > 0 && (
                          <span style={{ fontSize: 11.5, opacity: 0.55 }}>
                            +{extraAgentsCount}
                          </span>
                        )}
                        {liveGrantsInRoom.map((grantLabel) => (
                          <span
                            key={grantLabel}
                            style={{
                              fontSize: 11,
                              fontWeight: 500,
                              padding: "2px 7px",
                              borderRadius: 999,
                              background: "var(--sw-success-muted, rgba(21,128,61,0.12))",
                              color: "var(--sw-success, #15803d)",
                              whiteSpace: "nowrap",
                            }}
                            title="Active connector grant on room agents"
                          >
                            ✓ {grantLabel}
                          </span>
                        ))}
                      </div>
                    ) : (
                      <span
                        style={{
                          fontSize: 12,
                          opacity: 0.65,
                          whiteSpace: "nowrap",
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                        }}
                      >
                        {selectedSandboxRoom.agents.map((a) => `@${a.name}`).join(" · ")} (not started)
                      </span>
                    )}
                  </div>

                  <div style={{ display: "inline-flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
                    {!isArchived && (
                      <>
                        <button
                          type="button"
                          disabled={provisioningAgents || busy}
                          onClick={handleProvisionSandboxAgents}
                          style={liveAgentsInRoom.length > 0 ? subtleInlineActionStyle : compactSolidBtnStyle}
                        >
                          <Bot size={12} aria-hidden />
                          {provisioningAgents
                            ? "Starting..."
                            : liveAgentsInRoom.length > 0
                              ? "Sync agents"
                              : tightToolbar
                                ? "Start agents"
                                : "Start Sandbox agents"}
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={handleSweepSandbox}
                          style={matActionBtnStyle}
                          title="Clear simulated messages from this sandbox"
                        >
                          <Eraser size={11} aria-hidden /> Reset
                        </button>
                      </>
                    )}
                    <button
                      type="button"
                      onClick={() =>
                        setExpandedPane((prev) => (prev === "main" ? null : "main"))
                      }
                      style={subtleInlineActionStyle}
                      aria-label={expandedPane === "main" ? "Exit full screen sandbox" : "Expand sandbox full screen"}
                      title={expandedPane === "main" ? "Return to split view (Esc)" : "Expand Sandbox full screen"}
                    >
                      {expandedPane === "main" ? (
                        <Minimize2 size={12} aria-hidden />
                      ) : (
                        <Maximize2 size={12} aria-hidden />
                      )}
                    </button>
                  </div>
                </div>
              )}

              {/* Full-Height Rehearsal Content */}
              <div
                style={{
                  flex: 1,
                  minHeight: 0,
                  width: "100%",
                  display: "flex",
                  flexDirection: "column",
                  overflow: "hidden",
                }}
              >

                {/* Compact Trigger/Handoff Confirmation Whisper (shown only when matched) */}
                {(provisionNotes.length > 0 ||
                  (latestEntry &&
                    (latestEntry.matchedTriggers.length > 0 ||
                      latestEntry.matchedHandoffs.length > 0))) && (
                  <div
                    style={{
                      padding: "6px 16px",
                      borderBottom: "1px solid var(--sw-border)",
                      background: "var(--sw-muted)",
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 8,
                      flexWrap: "wrap",
                      flexShrink: 0,
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                      {latestEntry?.matchedTriggers.map((t) => (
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
                      {latestEntry?.matchedHandoffs.map((h) => (
                        <span
                          key={h}
                          style={{
                            fontSize: 11,
                            padding: "2px 8px",
                            borderRadius: 999,
                            background: "var(--sw-success-muted, rgba(21,128,61,0.12))",
                            color: "var(--sw-success, #15803d)",
                            fontWeight: 600,
                          }}
                        >
                          Handoff triggered: {h}
                        </span>
                      ))}
                      {provisionNotes.length > 0 && (
                        <>
                          <span style={{ fontSize: 11.5, opacity: 0.78 }}>
                            {provisionNotes.join(" ")}
                          </span>
                          {provisionNotes.some((n) =>
                            /Could not grant|Choose one|repositories|scope/i.test(n),
                          ) && (
                            <button
                              type="button"
                              onClick={() => setPaneMode("board")}
                              style={{
                                fontSize: 11,
                                fontWeight: 500,
                                padding: "2px 9px",
                                borderRadius: 999,
                                border: "1px solid var(--sw-border)",
                                background: "var(--sw-card)",
                                color: "var(--sw-text)",
                                cursor: "pointer",
                              }}
                            >
                              Configure on Board →
                            </button>
                          )}
                        </>
                      )}
                    </div>
                    <button
                      type="button"
                      aria-label="Dismiss status banner"
                      onClick={() => {
                        setProvisionNotes([]);
                        setSandboxEntries([]);
                      }}
                      style={{
                        border: "none",
                        background: "transparent",
                        cursor: "pointer",
                        opacity: 0.55,
                        padding: 2,
                      }}
                    >
                      <X size={12} />
                    </button>
                  </div>
                )}

                {/* Full-Height Live ChatPanel (stretches to 100% of remaining sheet height!) */}
                {liveSandboxRoomId ? (
                  <div className={`${SHARED_UI_CLASS} flex min-h-0 flex-1 flex-col overflow-hidden`}>
                    <ChatPanel
                      key={liveSandboxRoomId}
                      serverId={WEB_SERVER_ID}
                      roomId={liveSandboxRoomId}
                    />
                  </div>
                ) : (
                  /* Lightweight Test Feed when rendered outside WebChatHost (unit tests) */
                  <div
                    style={{
                      flex: 1,
                      minHeight: 0,
                      display: "flex",
                      flexDirection: "column",
                      padding: 16,
                      gap: 10,
                    }}
                  >
                    <div
                      style={{
                        flex: 1,
                        overflowY: "auto",
                        display: "flex",
                        flexDirection: "column",
                        gap: 10,
                      }}
                    >
                      {roomEntries.length === 0 ? (
                        <div style={{ margin: "auto", textAlign: "center", opacity: 0.6, fontSize: 13 }}>
                          No sandbox messages yet. Type a message below, hover to react, or ask Switch Buddy to run a rehearsal.
                        </div>
                      ) : (
                        roomEntries.map((entry) => (
                          <div
                            key={entry.id}
                            style={{
                              padding: "10px 12px",
                              borderRadius: 12,
                              background: "var(--sw-muted)",
                              fontSize: 13,
                            }}
                          >
                            {entry.body}
                          </div>
                        ))
                      )}
                    </div>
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
              </div>
            </div>
          )}
        </div>
        )}

        {/* Draggable Vertical Splitter + Resizable Right-Hand Switch Buddy Panel */}
        {buddyOpen && expandedPane !== "main" && (
          <>
            {expandedPane !== "buddy" && (
              <div
                role="separator"
                aria-orientation="vertical"
                aria-label="Resize Switch Buddy panel"
                onMouseDown={startResizeBuddy}
                onMouseEnter={() => setHoveringSplit(true)}
                onMouseLeave={() => setHoveringSplit(false)}
                style={{
                  width: 6,
                  flexShrink: 0,
                  cursor: "col-resize",
                  background: draggingSplit
                    ? "rgba(14, 144, 191, 0.28)"
                    : hoveringSplit
                      ? "rgba(14, 144, 191, 0.12)"
                      : "transparent",
                  borderLeft: "1px solid var(--sw-border)",
                  transition: "background 0.15s ease",
                }}
              />
            )}
            <WorkflowBuddyPane
              workflow={active}
              initialPrompt={pendingBuddyPrompt}
              busy={busy}
              width={buddyWidth}
              expanded={expandedPane === "buddy"}
              onToggleExpand={() =>
                setExpandedPane((prev) => (prev === "buddy" ? null : "buddy"))
              }
              onClose={() => {
                setBuddyOpen(false);
                setExpandedPane(null);
              }}
              onSyncWorkflow={syncActiveWorkflow}
              onLinkBuddyRoom={handleLinkBuddyRoom}
              onQuickAddRoom={handleAddRoom}
              onQuickRequirePrivate={handleRequirePrivateFirstRoom}
              onConsumeInitialPrompt={() => setPendingBuddyPrompt(null)}
              onBuddyStatusChange={handleBuddyStatusChange}
            />
          </>
        )}

        {/* Subtle Floating Pill when Switch Buddy is Collapsed so Users Always Know They Can Chat */}
        {!buddyOpen && (
          <button
            type="button"
            onClick={() => {
              setBuddyOpen(true);
              setExpandedPane(null);
            }}
            style={{
              position: "absolute",
              right: 16,
              bottom: 66,
              zIndex: 25,
              display: "inline-flex",
              alignItems: "center",
              gap: 7,
              height: 34,
              padding: "0 13px",
              borderRadius: 999,
              border: "1px solid var(--sw-border)",
              background: "var(--sw-card)",
              color: "var(--sw-foreground)",
              boxShadow: "0 8px 24px rgba(27, 24, 23, 0.12)",
              fontSize: 12.5,
              fontWeight: 500,
              cursor: "pointer",
            }}
          >
            <span
              aria-hidden
              style={{
                width: 7,
                height: 7,
                borderRadius: 999,
                background: buddyOnline ? "var(--sw-success, #15803d)" : "var(--sw-primary)",
              }}
            />
            Chat with Switch
          </button>
        )}
      </div>

      {saveTemplateOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Save workflow as template"
          style={{
            position: "fixed",
            inset: 0,
            zIndex: 80,
            background: "rgba(27, 24, 23, 0.42)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            padding: 20,
          }}
          onClick={() => !busy && setSaveTemplateOpen(false)}
        >
          <form
            onSubmit={handleSaveAsTemplateSubmit}
            onClick={(e) => e.stopPropagation()}
            style={{
              width: "100%",
              maxWidth: 440,
              borderRadius: 16,
              border: "1px solid var(--sw-border)",
              background: "var(--sw-card)",
              padding: 20,
              boxShadow: "0 24px 60px rgba(27, 24, 23, 0.24)",
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <div>
                <div style={{ fontSize: 15.5, fontWeight: 600 }}>Save as reusable template</div>
                <div style={{ fontSize: 12, opacity: 0.68, marginTop: 2 }}>
                  Appears in your Workflows starter grid and Templates library (secret-free).
                </div>
              </div>
              <button
                type="button"
                aria-label="Close save template dialog"
                onClick={() => setSaveTemplateOpen(false)}
                style={{ border: "none", background: "transparent", cursor: "pointer", padding: 4 }}
              >
                <X size={16} />
              </button>
            </div>
            <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5 }}>
              <span style={{ fontWeight: 500 }}>Template name</span>
              <input
                type="text"
                autoFocus
                value={saveTemplateName}
                onChange={(e) => setSaveTemplateName(e.target.value)}
                placeholder="e.g. Daily Triage Digest"
                style={{
                  height: 36,
                  borderRadius: 10,
                  border: "1px solid var(--sw-border)",
                  background: "var(--sw-muted)",
                  color: "var(--sw-foreground)",
                  padding: "0 11px",
                  fontSize: 13,
                }}
              />
            </label>
            {saveTemplateError && (
              <div
                role="alert"
                style={{
                  padding: "8px 10px",
                  borderRadius: 9,
                  background: "var(--sw-destructive-muted)",
                  color: "var(--sw-destructive)",
                  fontSize: 12,
                }}
              >
                {saveTemplateError}
              </div>
            )}
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
              <button
                type="button"
                disabled={busy}
                onClick={() => setSaveTemplateOpen(false)}
                style={quietBtnStyle}
              >
                Cancel
              </button>
              <button type="submit" disabled={busy || !saveTemplateName.trim()} style={solidBtnStyle}>
                {busy ? "Saving..." : "Save template"}
              </button>
            </div>
          </form>
        </div>
      )}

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

      {toast && (
        <div role="status" aria-live="polite" style={toastContainerStyle}>
          <span>{toast.message}</span>
          {toast.undoLabel && toast.onUndo && (
            <button
              type="button"
              onClick={() => void toast.onUndo?.()}
              style={toastUndoBtnStyle}
            >
              <Undo2 size={12} aria-hidden /> {toast.undoLabel}
            </button>
          )}
          <button
            type="button"
            aria-label="Dismiss notification"
            onClick={() => setToast(null)}
            style={{
              border: "none",
              background: "transparent",
              color: "inherit",
              opacity: 0.65,
              cursor: "pointer",
              padding: 2,
            }}
          >
            <X size={12} />
          </button>
        </div>
      )}
    </div>
  );
}

const backLinkStyle: React.CSSProperties = {
  border: "none",
  background: "transparent",
  color: "var(--sw-foreground)",
  opacity: 0.72,
  fontSize: 13,
  fontWeight: 500,
  cursor: "pointer",
  padding: "4px 6px",
  borderRadius: 8,
  display: "inline-flex",
  alignItems: "center",
  gap: 3,
  whiteSpace: "nowrap",
};

function segmentedTabStyle(active: boolean): React.CSSProperties {
  return {
    border: "none",
    background: active ? "var(--sw-card)" : "transparent",
    color: "var(--sw-foreground)",
    opacity: active ? 1 : 0.65,
    fontSize: 12,
    fontWeight: active ? 600 : 500,
    padding: "4px 11px",
    borderRadius: 999,
    cursor: "pointer",
    boxShadow: active ? "0 1px 2px rgba(27, 24, 23, 0.08)" : "none",
    whiteSpace: "nowrap",
  };
}

const quietBtnStyle: React.CSSProperties = {
  height: 30,
  padding: "0 11px",
  borderRadius: 999,
  border: "1px solid var(--sw-border)",
  background: "var(--sw-card)",
  fontSize: 12,
  fontWeight: 500,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 5,
  whiteSpace: "nowrap",
};

const solidBtnStyle: React.CSSProperties = {
  height: 30,
  padding: "0 13px",
  borderRadius: 999,
  border: "none",
  background: "var(--sw-primary)",
  color: "var(--sw-primary-foreground)",
  fontSize: 12,
  fontWeight: 600,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 5,
  whiteSpace: "nowrap",
};

const compactSolidBtnStyle: React.CSSProperties = {
  height: 26,
  padding: "0 10px",
  borderRadius: 999,
  border: "none",
  background: "var(--sw-primary)",
  color: "var(--sw-primary-foreground)",
  fontSize: 11.5,
  fontWeight: 600,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 5,
  whiteSpace: "nowrap",
};

const subtleInlineActionStyle: React.CSSProperties = {
  border: "none",
  background: "transparent",
  color: "var(--sw-foreground)",
  opacity: 0.68,
  fontSize: 11.5,
  fontWeight: 500,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 4,
  whiteSpace: "nowrap",
};

const matActionBtnStyle: React.CSSProperties = {
  border: "none",
  background: "transparent",
  color: "var(--sw-warning, #b45309)",
  fontSize: 11.5,
  fontWeight: 600,
  cursor: "pointer",
  padding: "2px 7px",
  borderRadius: 6,
  display: "inline-flex",
  alignItems: "center",
  gap: 4,
  whiteSpace: "nowrap",
};

const menuItemStyle: React.CSSProperties = {
  border: "none",
  borderRadius: 8,
  padding: "7px 10px",
  background: "transparent",
  color: "var(--sw-foreground)",
  fontSize: 12.5,
  fontWeight: 500,
  cursor: "pointer",
  display: "flex",
  alignItems: "center",
  gap: 8,
  textAlign: "left",
};

const toastContainerStyle: React.CSSProperties = {
  position: "fixed",
  left: "50%",
  bottom: 22,
  transform: "translateX(-50%)",
  zIndex: 90,
  display: "inline-flex",
  alignItems: "center",
  gap: 10,
  padding: "9px 14px",
  borderRadius: 999,
  background: "var(--sw-primary, #1b1817)",
  color: "var(--sw-primary-foreground, #fefdfc)",
  fontSize: 12.5,
  fontWeight: 500,
  boxShadow: "0 14px 36px rgba(27, 24, 23, 0.28)",
};

const toastUndoBtnStyle: React.CSSProperties = {
  border: "1px solid rgba(255, 255, 255, 0.25)",
  background: "rgba(255, 255, 255, 0.12)",
  color: "inherit",
  borderRadius: 999,
  padding: "3px 10px",
  fontSize: 12,
  fontWeight: 600,
  cursor: "pointer",
  display: "inline-flex",
  alignItems: "center",
  gap: 4,
};
