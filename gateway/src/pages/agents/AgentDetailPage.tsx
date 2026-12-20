import { ArrowLeft, Pencil } from "lucide-react";
import PageBanner from "../../components/PageBanner";
import TransferOwnershipSection from "../../components/TransferOwnershipSection";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useEffect, useMemo, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router";
import { agentPath } from "../../data/agentPaths";
import type {
  AgentDetail,
  AgentRoomMembership,
  AgentSession,
  AgentSummary,
} from "@switch-console/switch-client/contracts/agents";
import { agentDirectory } from "../../data/clients";
import { useAgent, useKnownAgentTypes } from "../../data/hooks";
import { useManagedAgent } from "../../data/useManagedAgent";
import { cantStartLine } from "@switch-console/chat-ui/model/agent-start-failure";
import {
  EM_DASH,
  MONO_SX,
  formatDateTime,
  sentenceCase,
} from "../../theme/format";
import ChatWithAgentButton from "../chats/ChatWithAgentButton";
import { useAuth } from "../../data/AuthContext";
import { mayBeInAnotherWorkspace } from "../../data/workspaceLink";
import RenameAgentDialog from "./RenameAgentDialog";
import { extractDefaults, renderOptionFields } from "./optionFields";
import { sessionPlace, sessionRunner } from "./sessionLabels";
import AgentAddressingSetting from "./AgentAddressingSetting";
import MidTurnDeliverySection from "./MidTurnDeliverySection";
import AgentManagementSection from "./AgentManagementSection";
import AgentSkillsSection from "./AgentSkillsSection";
import ServiceAccessSection from "./ServiceAccessSection";

// Presence of an agent within a room — mirrors the room detail page so the two
// views report status identically.
const ROOM_STATUS_META: Record<string, { label: string; color: string }> = {
  live: { label: "Live", color: "var(--sw-success)" },
  awaiting_manual_poll: { label: "Idle", color: "var(--sw-warning)" },
  no_session: { label: "No session", color: "var(--sw-muted-foreground)" },
  disconnected: { label: "Disconnected", color: "var(--sw-destructive)" },
};

// State of a single session row.
const SESSION_STATE_META: Record<string, { label: string; color: string }> = {
  live: { label: "Live", color: "var(--sw-success)" },
  open: { label: "Open", color: "var(--sw-warning)" },
  stale: { label: "Stale", color: "var(--sw-muted-foreground)" },
};

const NEUTRAL_STATUS_COLOR = "var(--sw-muted-foreground)";

function StatusDot({ color, title }: { color: string; title?: string }) {
  return (
    <Box
      title={title}
      sx={{
        width: 8,
        height: 8,
        borderRadius: "50%",
        bgcolor: color,
        flexShrink: 0,
      }}
    />
  );
}

export default function AgentDetailPage() {
  const { agentId } = useParams<{ agentId: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const { data: agent, loading, error, errorStatus, refetch } = useAgent(agentId);
  const { user, capabilities } = useAuth();
  const ownedByViewer = Boolean(agent && agent.owner_id !== null && agent.owner_id === user?.id);
  const { data: managedAgent } = useManagedAgent(
    capabilities.features.agent_management && ownedByViewer && agent ? agent.id : null,
  );
  const showSkills = Boolean(capabilities.features.skills && ownedByViewer && managedAgent);
  const [renameOpen, setRenameOpen] = useState(false);
  const [renameNotice, setRenameNotice] = useState<{
    severity: "success" | "warning";
    lines: string[];
  } | null>(null);

  useEffect(() => {
    if (showSkills && searchParams.get("section") === "skills") {
      document.getElementById("skills")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [showSkills, searchParams]);

  if (loading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 8 }}>
        <CircularProgress />
      </Box>
    );
  }

  if (error || !agent) {
    return (
      <Box>
        <Button startIcon={<ArrowLeft size="1em" />} onClick={() => navigate("/agents")}>
          Back to agents
        </Button>
        <Alert severity="error" sx={{ mt: 2 }}>
          {error ?? "Agent not found"}
          {mayBeInAnotherWorkspace(errorStatus) !== null && (
            <Box component="span" sx={{ display: "block", mt: 0.5 }}>
              {mayBeInAnotherWorkspace(errorStatus)}
            </Box>
          )}
        </Alert>
      </Box>
    );
  }

  // Every control follows the server's answer for this agent. Only its owner
  // (or the platform operator) may manage it, including narrowing or widening
  // who may address it; agent management and service access stay with the
  // owner alone, because the agent then acts on the owner's own machines and
  // credentials. Service access shows only to its owner: the server answers
  // anyone else's request for its grants as not found.
  const canManage = agent.can_manage;

  return (
    <Box>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", mb: 2 }}>
        <IconButton onClick={() => navigate("/agents")} size="small" aria-label="Back to agents">
          <ArrowLeft size="1em" />
        </IconButton>
        <Typography variant="h5" sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
          {agent.name}
        </Typography>
        {agent.can_rename && (
          <Tooltip title="Rename agent">
            <IconButton
              size="small"
              aria-label="Rename agent"
              onClick={() => setRenameOpen(true)}
            >
              <Pencil size={18} />
            </IconButton>
          </Tooltip>
        )}
        <Box sx={{ flexGrow: 1 }} />
        <ChatWithAgentButton agentId={agent.id} />
        <Chip label={agent.connector_type} size="small" variant="outlined" />
        {agent.connection_model && (
          <Chip
            label={sentenceCase(agent.connection_model)}
            size="small"
            variant="outlined"
          />
        )}
      </Stack>

      {!canManage && (
        <Box sx={{ mb: 2 }}>
          <PageBanner tone="neutral">
            You can see this agent, but only its owner can change it.
          </PageBanner>
        </Box>
      )}

      {managedAgent && cantStartLine(managedAgent.desired_state, managedAgent.status) && (
        <Alert severity="warning" sx={{ mb: 2, overflowWrap: "anywhere" }}>
          {cantStartLine(managedAgent.desired_state, managedAgent.status)}
        </Alert>
      )}

      {renameNotice && (
        <Alert
          severity={renameNotice.severity}
          onClose={() => setRenameNotice(null)}
          sx={{ mb: 2 }}
        >
          {renameNotice.lines.map((line) => (
            <div key={line}>{line}</div>
          ))}
        </Alert>
      )}

      <RenameAgentDialog
        open={renameOpen}
        agent={agent}
        onClose={() => setRenameOpen(false)}
        onRenamed={(lines, severity) => {
          setRenameOpen(false);
          setRenameNotice({ lines, severity });
          refetch();
        }}
      />

      <Stack spacing={4}>
        <InfoSection agent={agent} />
        <Divider />
        <CapabilitiesSection agent={agent} />
        <Divider />
        <Typography variant="h6">Permissions</Typography>
        <AgentAddressingSetting agent={agent} canEdit={agent.can_manage} onUpdated={refetch} />
        <MidTurnDeliverySection
          agent={agent}
          canEdit={agent.can_manage}
          onUpdated={refetch}
        />
        <AgentManagementSection
          agent={agent}
          ownedByViewer={agent.owner_id !== null && agent.owner_id === user?.id}
          canEdit={agent.can_change_manage_agents}
          onUpdated={refetch}
        />
        <Divider />
        <Typography variant="h6">Service Access</Typography>
        <ServiceAccessSection
          agent={agent}
          canGrant={agent.can_grant_services}
          onAgentUpdated={refetch}
        />
        {showSkills && (
          <>
            <Divider />
            <Typography variant="h6">Skills</Typography>
            <AgentSkillsSection
              agentId={agent.id}
              agentName={agent.display_name || agent.name}
              managedAgent={managedAgent}
            />
          </>
        )}
        {agent.known_agent_type && (
          <>
            <Divider />
            <OptionsSection
              agent={agent}
              canEdit={agent.can_edit_options}
              onUpdated={refetch}
            />
          </>
        )}
        {(agent.can_transfer || agent.transfer_blocked_reason !== null) && (
          <>
            <Divider />
            <TransferOwnershipSection
              kind="agent"
              resourceId={agent.id}
              resourceLabel={agent.name}
              ownerId={agent.owner_id}
              blockedReason={agent.can_transfer ? null : agent.transfer_blocked_reason}
              onTransferred={refetch}
            />
          </>
        )}
        <Divider />
        <SessionsSection sessions={agent.sessions} />
        <Divider />
        <RoomsSection rooms={agent.rooms} />
        <Divider />
        <ListSection
          title={`Tools (${agent.tools.length})`}
          empty="No tools."
          items={agent.tools}
        />
        <Divider />
        <ListSection
          title={`Models (${agent.models.length})`}
          empty="No models."
          items={agent.models}
        />
        {agent.children.length > 0 && (
          <>
            <Divider />
            <SubagentsSection children={agent.children} />
          </>
        )}
      </Stack>
    </Box>
  );
}

function InfoLine({
  label,
  value,
  mono,
}: {
  label: string;
  value: string | null | undefined;
  mono?: boolean;
}) {
  return (
    <Typography variant="body2" sx={{ color: "text.secondary" }}>
      <strong>{label}:</strong>{" "}
      {value ? (
        <Box component="span" sx={mono ? MONO_SX : undefined}>
          {value}
        </Box>
      ) : (
        <Box component="span" sx={{ color: "text.secondary" }}>
          {EM_DASH}
        </Box>
      )}
    </Typography>
  );
}

function InfoSection({ agent }: { agent: AgentDetail }) {
  return (
    <Stack spacing={1}>
      <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
        Info
      </Typography>
      {agent.description && (
        <Typography variant="body2">{agent.description}</Typography>
      )}
      <InfoLine label="Display name" value={agent.display_name} />
      {agent.owner_name ? (
        <InfoLine label="Owner" value={agent.owner_name} />
      ) : (
        <InfoLine label="Owner" value={agent.owner_id} mono />
      )}
      <InfoLine label="Agent type" value={agent.connector_type} />
      <InfoLine
        label="Availability"
        value={agent.connection_model ? sentenceCase(agent.connection_model) : null}
      />
      {/* How it is set up is its owner's (or the operator's) to see; anyone else is sent none. */}
      {agent.can_manage && <InfoLine label="OAuth client" value={agent.oauth_client_id} mono />}
      <InfoLine label="Created" value={formatDateTime(agent.created_at)} />
    </Stack>
  );
}

function boolLabel(value: unknown): string {
  return value ? "Yes" : "No";
}

function CapabilitiesSection({ agent }: { agent: AgentDetail }) {
  const profile = agent.integration_profile;
  return (
    <Stack spacing={1}>
      <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
        Capabilities
      </Typography>
      <InfoLine
        label="Message exchange"
        value={boolLabel(profile.message_exchange)}
      />
    </Stack>
  );
}

function OptionsSection({
  agent,
  canEdit,
  onUpdated,
}: {
  agent: AgentDetail;
  canEdit: boolean;
  onUpdated: () => void;
}) {
  const { data: knownTypes, loading: typesLoading, error: typesError } = useKnownAgentTypes();
  const spec = knownTypes?.find((t) => t.key === agent.known_agent_type);

  const initial = useMemo(() => {
    if (!spec) return {};
    // Seed with current options, filling any newly-added keys from schema
    // defaults so unset fields still round-trip correctly.
    return {
      ...extractDefaults(spec.options_schema),
      ...(agent.known_agent_options ?? {}),
    };
  }, [spec, agent.known_agent_options]);

  const [values, setValues] = useState<Record<string, unknown>>(initial);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setValues(initial);
    setError(null);
  }, [initial]);

  const dirty = useMemo(
    () => JSON.stringify(values) !== JSON.stringify(initial),
    [values, initial],
  );

  const handleSave = async () => {
    setSubmitting(true);
    setError(null);
    try {
      await agentDirectory.setOptions(agent.id, values);
      onUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Update failed.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Stack spacing={2}>
      <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
        Options
      </Typography>
      {!agent.can_manage ? (
        // The server sends its options, which hold where it runs on its
        // owner's machine, to its owner (or the operator) alone.
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          Only the agent's owner can see its options.
        </Typography>
      ) : typesLoading ? (
        <CircularProgress size={20} />
      ) : typesError !== null ? (
        <Alert severity="error">
          Couldn't load the agent types, so this agent's options can't be shown: {typesError}
        </Alert>
      ) : !spec ? (
        <Alert severity="warning">
          Unknown agent type "{agent.known_agent_type}" — Switch no longer
          describes its options.
        </Alert>
      ) : (
        <>
          {!canEdit && (
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              Only the agent's owner can edit these options.
            </Typography>
          )}
          <Box sx={{ pointerEvents: canEdit ? "auto" : "none", opacity: canEdit ? 1 : 0.6 }}>
            <Stack spacing={2}>
              {renderOptionFields(spec.options_schema, values, setValues)}
            </Stack>
          </Box>
          {error && <Alert severity="error">{error}</Alert>}
          {canEdit && (
            <Box>
              <Button
                variant="contained"
                onClick={handleSave}
                disabled={!dirty || submitting}
                startIcon={
                  submitting ? <CircularProgress size={16} /> : undefined
                }
              >
                Save
              </Button>
            </Box>
          )}
        </>
      )}
    </Stack>
  );
}

export function SessionsSection({ sessions }: { sessions: AgentSession[] }) {
  // Live sessions are the agent's real current presence — surface them first.
  const ordered = [...sessions].sort(
    (a, b) => Number(b.state === "live") - Number(a.state === "live"),
  );
  const liveCount = sessions.filter((s) => s.state === "live").length;
  return (
    <Stack spacing={1}>
      <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
        Sessions ({liveCount} live / {sessions.length})
      </Typography>
      {sessions.length === 0 ? (
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          No active sessions.
        </Typography>
      ) : (
        <Stack spacing={0.5}>
          {ordered.map((s, i) => (
            <SessionRow key={`${s.room_id ?? "global"}-${i}`} session={s} />
          ))}
        </Stack>
      )}
    </Stack>
  );
}

function SessionRow({ session }: { session: AgentSession }) {
  const navigate = useNavigate();
  const meta = SESSION_STATE_META[session.state] ?? {
    label: sentenceCase(session.state),
    color: NEUTRAL_STATUS_COLOR,
  };
  const isLive = session.state === "live";
  const clickable = session.room_id !== null;
  const runner = sessionRunner(session);
  return (
    <Stack
      direction="row"
      spacing={1.5}
      onClick={clickable ? () => navigate(`/rooms/${session.room_id}`) : undefined}
      sx={{
        alignItems: "center",
        px: 1.5,
        py: 0.75,
        borderRadius: 1,
        border: 1,
        borderColor: isLive ? meta.color : "divider",
        borderLeft: isLive ? `4px solid ${meta.color}` : undefined,
        bgcolor: isLive ? "action.hover" : undefined,
        opacity: isLive ? 1 : 0.55,

        ...(clickable && {
          cursor: "pointer",
          "&:hover": { bgcolor: "action.hover" },
        }),
      }}
    >
      <StatusDot color={meta.color} title={meta.label} />
      <Typography
        variant="body2"
        sx={{
          flexGrow: 1,
          fontWeight: isLive ? 600 : 400,
          ...(!session.room_name && session.room_id ? MONO_SX : {}),
        }}
      >
        {sessionPlace(session)}
      </Typography>
      {runner && (
        <Tooltip title={runner.detail}>
          <Chip
            label={runner.label}
            size="small"
            variant="outlined"
            onClick={(event) => {
              event.stopPropagation();
              navigate("/machines");
            }}
            sx={{ height: 20 }}
          />
        </Tooltip>
      )}
      {isLive ? (
        <Chip
          label={meta.label}
          size="small"
          sx={{
            bgcolor: meta.color,
            color: "common.white",
            fontWeight: 600,
            height: 20,
          }}
        />
      ) : (
        <Typography variant="caption" sx={{ color: "text.secondary" }}>
          {meta.label}
        </Typography>
      )}
      <Typography variant="caption" sx={{ color: "text.secondary" }}>
        last seen {formatDateTime(session.last_seen_at)}
      </Typography>
    </Stack>
  );
}

function RoomsSection({ rooms }: { rooms: AgentRoomMembership[] }) {
  return (
    <Stack spacing={1}>
      <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
        Rooms ({rooms.length})
      </Typography>
      {rooms.length === 0 ? (
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          Not in any room.
        </Typography>
      ) : (
        <Stack spacing={0.5}>
          {rooms.map((room) => (
            <RoomRow key={room.room_id} room={room} />
          ))}
        </Stack>
      )}
    </Stack>
  );
}

function RoomRow({ room }: { room: AgentRoomMembership }) {
  const navigate = useNavigate();
  const meta = ROOM_STATUS_META[room.status] ?? {
    label: sentenceCase(room.status),
    color: NEUTRAL_STATUS_COLOR,
  };
  return (
    <Stack
      direction="row"
      spacing={1.5}
      onClick={() => navigate(`/rooms/${room.room_id}`)}
      sx={{
        alignItems: "center",
        px: 1.5,
        py: 0.75,
        borderRadius: 1,
        border: 1,
        borderColor: "divider",
        cursor: "pointer",
        "&:hover": { bgcolor: "action.hover" },
      }}
    >
      <StatusDot color={meta.color} title={meta.label} />
      <Typography variant="body2" sx={{ flexGrow: 1 }}>
        {room.room_name}
      </Typography>
      {room.room_role && (
        <Chip
          label={`role: ${room.room_role}`}
          size="small"
          color="primary"
          variant="outlined"
        />
      )}
      {room.archived && (
        <Chip label="archived" size="small" variant="outlined" />
      )}
      <Typography variant="caption" sx={{ color: "text.secondary" }}>
        {meta.label}
      </Typography>
    </Stack>
  );
}

function ListSection({
  title,
  empty,
  items,
}: {
  title: string;
  empty: string;
  items: { name: string; description: string }[];
}) {
  return (
    <Stack spacing={1}>
      <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
        {title}
      </Typography>
      {items.length === 0 ? (
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          {empty}
        </Typography>
      ) : (
        <Stack direction="row" sx={{ flexWrap: "wrap", gap: 0.5 }}>
          {items.map((item) => (
            <Chip
              key={item.name}
              label={item.name}
              size="small"
              variant="outlined"
              title={item.description}
            />
          ))}
        </Stack>
      )}
    </Stack>
  );
}

function SubagentsSection({ children }: { children: AgentSummary[] }) {
  const navigate = useNavigate();
  return (
    <Stack spacing={1}>
      <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
        Subagents ({children.length})
      </Typography>
      <Stack direction="row" sx={{ flexWrap: "wrap", gap: 0.5 }}>
        {children.map((child) => (
          <Chip
            key={child.id}
            label={child.name}
            size="small"
            variant="outlined"
            onClick={() => navigate(agentPath(child.id))}
            sx={{ cursor: "pointer" }}
          />
        ))}
      </Stack>
    </Stack>
  );
}
