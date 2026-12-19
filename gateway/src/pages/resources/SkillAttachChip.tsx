import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Divider,
  Popover,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { Plus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link as RouterLink } from "react-router";
import type { SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import { formatSkillApiError } from "./skillFiles";
import { attachSuccessNotice, canEdit, isSkillGone, ownerAndUpdated } from "./skillSharing";
import { type AttachTargetRow, useAttachTargets } from "./useAttachTargets";

interface Props {
  skill: Pick<
    SkillSummary,
    "id" | "slug" | "title" | "can_edit" | "owner_name" | "owner_in_workspace" | "updated_at" | "has_scripts"
  >;
  onAttached: (notice: string) => void;
  onGone: () => void;
  onOpenPicker: () => void;
}

/**
 * "+ Attach" shortcut chip in a skill's Attached agents card on the web
 * dashboard. Attaches one agent per tap using the same call, row states, and
 * old-controller warning as `AttachSkillDialog`.
 */
export default function SkillAttachChip({ skill, onAttached, onGone, onOpenPicker }: Props) {
  const [anchorEl, setAnchorEl] = useState<HTMLButtonElement | null>(null);
  const open = anchorEl !== null;
  const [search, setSearch] = useState("");
  const [attachingId, setAttachingId] = useState<string | null>(null);
  const [rowError, setRowError] = useState<Readonly<Record<string, string>>>({});
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const own = canEdit(skill);
  const targets = useAttachTargets(skill, { enabled: open });
  const unattached = targets.rows.filter((row) => row.block?.kind !== "attached");
  const allAlreadyAttached =
    targets.rows.length > 0 && unattached.length === 0 && targets.rows.every((row) => !row.isPending);
  const showSearch = (targets.agents?.length ?? 0) > 8;
  const term = search.trim().toLowerCase();
  const visibleRows = term ? unattached.filter((row) => row.label.toLowerCase().includes(term)) : unattached;

  const close = () => {
    if (attachingId !== null) return;
    setAnchorEl(null);
    setSearch("");
    setRowError({});
  };

  const attachOne = async (row: AttachTargetRow) => {
    if (attachingId !== null || row.block !== null || row.isPending) return;
    const agentId = row.agent.agent_id;
    setAttachingId(agentId);
    setRowError((prev) => {
      if (!(agentId in prev)) return prev;
      const copy = { ...prev };
      delete copy[agentId];
      return copy;
    });
    try {
      await skillsClient.attachToAgent(agentId, skill.id);
      if (!mountedRef.current) return;
      const notice = attachSuccessNotice([
        {
          label: row.label,
          controller_supports_skills: row.agent.controller_supports_skills,
          controller_kind: row.agent.controller_kind,
          controller_name: row.agent.controller_name,
        },
      ]);
      setAttachingId(null);
      setAnchorEl(null);
      setSearch("");
      setRowError({});
      onAttached(notice);
    } catch (err) {
      if (!mountedRef.current) return;
      if (isSkillGone(err)) {
        setAttachingId(null);
        setAnchorEl(null);
        onGone();
        return;
      }
      setRowError((prev) => ({
        ...prev,
        [agentId]: formatSkillApiError(err, "Could not attach the skill."),
      }));
      setAttachingId(null);
    }
  };

  return (
    <>
      <Button
        type="button"
        size="small"
        variant="outlined"
        aria-label="Attach to an agent"
        startIcon={<Plus size="0.9em" />}
        onClick={(event) => setAnchorEl(event.currentTarget)}
        sx={{
          borderStyle: "dashed",
          borderRadius: "16px",
          px: 1.5,
          py: 0.25,
          minHeight: 32,
          color: "text.secondary",
          borderColor: "divider",
          textTransform: "none",
          "&:hover": { borderStyle: "dashed", borderColor: "text.secondary", color: "text.primary" },
        }}
      >
        Attach
      </Button>
      <Popover
        open={open}
        anchorEl={anchorEl}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{ paper: { sx: { width: 320, p: 1.5, borderRadius: "12px" } } }}
      >
        <Stack spacing={1.25}>
          {(!own || skill.has_scripts) && (
            <>
              <Typography variant="caption" sx={{ color: "text.secondary" }}>
                {own ? (
                  <>
                    Yours · <strong>includes scripts</strong>. Changes you save reach these agents automatically.
                  </>
                ) : (
                  <>
                    By {ownerAndUpdated(skill)}
                    {skill.has_scripts && (
                      <>
                        {" · "}
                        <strong>includes scripts</strong>
                      </>
                    )}
                    . Updates reach these agents automatically.
                  </>
                )}
              </Typography>
              <Divider />
            </>
          )}

          {targets.loadError ? (
            <Alert severity="error">{targets.loadError}</Alert>
          ) : targets.isPending ? (
            <Box sx={{ display: "flex", alignItems: "center", gap: 1, py: 0.5 }}>
              <CircularProgress size={14} aria-label="Loading your agents" />
              <Typography variant="caption" sx={{ color: "text.secondary" }}>
                Loading your agents…
              </Typography>
            </Box>
          ) : (targets.agents?.length ?? 0) === 0 ? (
            <Stack spacing={1} sx={{ alignItems: "flex-start" }}>
              <Typography variant="caption" sx={{ color: "text.secondary" }}>
                You don&apos;t have any agents in this workspace yet.
              </Typography>
              <Button
                component={RouterLink}
                to="/agents"
                size="small"
                variant="contained"
                startIcon={<Plus size="0.9em" />}
                onClick={close}
              >
                New agent
              </Button>
            </Stack>
          ) : allAlreadyAttached ? (
            <Typography variant="caption" sx={{ color: "text.secondary" }}>
              All your agents already have this skill.
            </Typography>
          ) : (
            <>
              {showSearch && (
                <TextField
                  size="small"
                  placeholder="Filter agents…"
                  value={search}
                  disabled={attachingId !== null}
                  onChange={(event) => setSearch(event.target.value)}
                  slotProps={{ htmlInput: { "aria-label": "Filter agents" } }}
                />
              )}
              {visibleRows.length === 0 ? (
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  No matching agents.
                </Typography>
              ) : (
                <Stack
                  component="ul"
                  aria-label="Your agents"
                  spacing={0.25}
                  sx={{ m: 0, p: 0, maxHeight: 240, overflowY: "auto" }}
                >
                  {visibleRows.map((row) => {
                    const saving = attachingId === row.agent.agent_id;
                    const disabled = attachingId !== null || row.block !== null || row.isPending;
                    const error = rowError[row.agent.agent_id];
                    return (
                      <Box component="li" key={row.agent.agent_id} sx={{ listStyle: "none" }}>
                        <Button
                          type="button"
                          fullWidth
                          disabled={disabled}
                          onClick={() => void attachOne(row)}
                          sx={{
                            justifyContent: "space-between",
                            textTransform: "none",
                            px: 1,
                            py: 0.75,
                            color: "text.primary",
                            gap: 1,
                          }}
                        >
                          <Typography variant="body2" noWrap sx={{ textAlign: "left" }}>
                            {row.label}
                          </Typography>
                          {saving || row.isPending ? (
                            <CircularProgress size={14} />
                          ) : row.block ? (
                            <Typography variant="caption" sx={{ color: "text.secondary", flexShrink: 0 }}>
                              {row.block.text}
                            </Typography>
                          ) : row.warning ? (
                            <Typography variant="caption" sx={{ color: "warning.dark", flexShrink: 0 }}>
                              needs an update
                            </Typography>
                          ) : null}
                        </Button>
                        {error && (
                          <Typography variant="caption" role="alert" sx={{ display: "block", color: "error.main", px: 1 }}>
                            {error}
                          </Typography>
                        )}
                      </Box>
                    );
                  })}
                </Stack>
              )}
            </>
          )}

          {(targets.agents?.length ?? 0) > 0 && !allAlreadyAttached && (
            <>
              <Divider />
              <Button
                type="button"
                size="small"
                disabled={attachingId !== null}
                onClick={() => {
                  close();
                  onOpenPicker();
                }}
                sx={{ alignSelf: "flex-start", textTransform: "none", px: 0.5 }}
              >
                Attach to several…
              </Button>
            </>
          )}
        </Stack>
      </Popover>
    </>
  );
}
