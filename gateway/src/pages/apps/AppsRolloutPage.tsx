import { Alert, Box, CircularProgress, Collapse } from "@mui/material";
import { ChevronDown, ChevronRight, RefreshCw, Shield } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import type {
  AppsRolloutOrg,
  AppsRolloutOverview,
  AppsRolloutWorkspace,
} from "@switch-console/switch-client/contracts/apps";
import { appsClient } from "../../data/clients";
import { describe } from "./appDialogs";
import {
  AppButton,
  FIELD_INPUT_SX,
  INK,
  INK_2,
  INK_3,
  LINE,
  PAGE_SX,
  PageTitle,
  SectionTitle,
  StateChip,
  WASH,
} from "./appLook";

type TriState = "on" | "off" | "inherit";

function toTriState(val: boolean | null): TriState {
  if (val === true) return "on";
  if (val === false) return "off";
  return "inherit";
}

function fromTriState(val: TriState): boolean | null {
  if (val === "on") return true;
  if (val === "off") return false;
  return null;
}

function TriStateControl({
  value,
  disabled,
  inheritLabel,
  onChange,
}: {
  value: TriState;
  disabled: boolean;
  inheritLabel: string;
  onChange: (next: TriState) => void;
}) {
  const options: { key: TriState; label: string }[] = [
    { key: "on", label: "Enabled" },
    { key: "inherit", label: inheritLabel },
    { key: "off", label: "Disabled" },
  ];
  return (
    <Box
      role="radiogroup"
      sx={{
        display: "inline-flex",
        bgcolor: WASH,
        borderRadius: "9px",
        p: "3px",
        gap: "2px",
      }}
    >
      {options.map((opt) => {
        const active = value === opt.key;
        return (
          <Box
            key={opt.key}
            component="button"
            type="button"
            role="radio"
            aria-checked={active}
            disabled={disabled}
            onClick={() => onChange(opt.key)}
            sx={{
              border: 0,
              padding: "4px 10px",
              borderRadius: "7px",
              font: "inherit",
              fontSize: 12.5,
              fontWeight: 500,
              cursor: disabled ? "default" : "pointer",
              color: active ? INK : INK_2,
              bgcolor: active ? "#fff" : "transparent",
              boxShadow: active ? "0 1px 2px rgba(16,18,20,.1)" : "none",
              opacity: disabled ? 0.5 : 1,
            }}
          >
            {opt.label}
          </Box>
        );
      })}
    </Box>
  );
}

/**
 * Operator-only per-organization and per-workspace Apps rollout controls.
 * Reads and mutates `/shared-cloud/apps-access`.
 */
export default function AppsRolloutPage() {
  const [data, setData] = useState<AppsRolloutOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [reason, setReason] = useState("");
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await appsClient.rolloutOverview());
    } catch (failure) {
      setError(describe(failure));
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const runMutation = async (key: string, work: () => Promise<void>) => {
    setBusyKey(key);
    setError(null);
    try {
      await work();
      setData(await appsClient.rolloutOverview());
    } catch (failure) {
      setError(describe(failure));
    }
    setBusyKey(null);
  };

  const filteredOrgs = useMemo(() => {
    if (!data) return [];
    const q = query.trim().toLowerCase();
    if (!q) return data.organizations;
    return data.organizations.filter(
      (org) =>
        org.name.toLowerCase().includes(q) ||
        org.slug.toLowerCase().includes(q) ||
        org.id.toLowerCase().includes(q) ||
        org.workspaces.some(
          (ws) =>
            ws.name.toLowerCase().includes(q) ||
            ws.slug.toLowerCase().includes(q) ||
            ws.id.toLowerCase().includes(q),
        ),
    );
  }, [data, query]);

  const totalEnabled = useMemo(() => {
    if (!data) return 0;
    const all = [
      ...data.organizations.flatMap((o) => o.workspaces),
      ...data.unassignedWorkspaces,
    ];
    return all.filter((w) => w.effectiveEnabled).length;
  }, [data]);

  const totalWorkspaces = useMemo(() => {
    if (!data) return 0;
    return (
      data.organizations.reduce((n, o) => n + o.workspaces.length, 0) +
      data.unassignedWorkspaces.length
    );
  }, [data]);

  return (
    <Box sx={PAGE_SX}>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 2, mb: "24px", flexWrap: "wrap" }}>
        <Box sx={{ flex: 1, minWidth: 260 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, flexWrap: "wrap" }}>
            <PageTitle size={36}>Apps rollout</PageTitle>
            <StateChip tone="beta">Beta</StateChip>
            <StateChip tone="plain">
              <Shield size={12} /> Operator only
            </StateChip>
          </Box>
          <Box component="p" sx={{ color: INK_2, m: "8px 0 0", maxWidth: "66ch" }}>
            Enable or disable Switch Apps per organization or per workspace. Changes take effect across all pods
            immediately and are recorded in the audit log.
          </Box>
        </Box>
        <AppButton small icon={<RefreshCw />} disabled={loading || busyKey !== null} onClick={() => void load()}>
          Refresh
        </AppButton>
      </Box>

      {error && (
        <Alert severity="error" sx={{ mb: 2, maxWidth: 960 }}>
          {error}
        </Alert>
      )}
      {loading && !data && <CircularProgress size={24} />}

      {data && (
        <Box sx={{ maxWidth: 980, display: "grid", gap: "24px" }}>
          <Box
            sx={{
              border: `1px solid ${LINE}`,
              borderRadius: "16px",
              bgcolor: "#fff",
              p: "18px 20px",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 2,
              flexWrap: "wrap",
            }}
          >
            <Box>
              <SectionTitle sx={{ fontSize: 17 }}>
                Default rollout mode
                <StateChip tone={data.rolloutMode === "allowlist" ? "beta" : "live"} small>
                  {data.rolloutMode === "allowlist" ? "Allowlist only" : "Enabled by default"}
                </StateChip>
              </SectionTitle>
              <Box sx={{ fontSize: 13.5, color: INK_2, mt: "4px" }}>
                {totalEnabled} of {totalWorkspaces} workspace{totalWorkspaces === 1 ? "" : "s"} currently have Apps
                enabled.
              </Box>
            </Box>
            <Box
              role="radiogroup"
              aria-label="Default rollout mode"
              sx={{ display: "inline-flex", bgcolor: WASH, borderRadius: "9px", p: "3px", gap: "2px" }}
            >
              {(
                [
                  { key: "allowlist", label: "Allowlist only" },
                  { key: "enabled_by_default", label: "Enabled by default" },
                ] as const
              ).map((opt) => {
                const active = data.rolloutMode === opt.key;
                return (
                  <Box
                    key={opt.key}
                    component="button"
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={busyKey !== null || active}
                    onClick={() =>
                      void runMutation("mode", () =>
                        appsClient.setRolloutMode(opt.key, reason.trim()),
                      )
                    }
                    sx={{
                      border: 0,
                      padding: "6px 12px",
                      borderRadius: "7px",
                      font: "inherit",
                      fontSize: 13,
                      fontWeight: 500,
                      cursor: active ? "default" : "pointer",
                      color: active ? INK : INK_2,
                      bgcolor: active ? "#fff" : "transparent",
                      boxShadow: active ? "0 1px 2px rgba(16,18,20,.1)" : "none",
                    }}
                  >
                    {opt.label}
                  </Box>
                );
              })}
            </Box>
          </Box>

          <Box sx={{ display: "grid", gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" }, gap: 2 }}>
            <Box
              component="input"
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter organizations or workspaces…"
              aria-label="Filter organizations or workspaces"
              sx={{ ...FIELD_INPUT_SX, fontSize: 14 }}
            />
            <Box
              component="input"
              type="text"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder="Optional audit reason (e.g. Beta cohort 1)"
              aria-label="Audit reason"
              sx={{ ...FIELD_INPUT_SX, fontSize: 14 }}
            />
          </Box>

          <Box sx={{ border: `1px solid ${LINE}`, borderRadius: "16px", bgcolor: "#fff", overflow: "hidden" }}>
            {filteredOrgs.length === 0 ? (
              <Box sx={{ p: "22px", color: INK_3 }}>No matching organizations.</Box>
            ) : (
              filteredOrgs.map((org: AppsRolloutOrg, index: number) => {
                const isOpen = expanded[org.id] ?? true;
                return (
                  <Box key={org.id} sx={{ borderTop: index === 0 ? 0 : `1px solid ${LINE}` }}>
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1.5,
                        p: "14px 18px",
                        flexWrap: "wrap",
                      }}
                    >
                      <Box
                        component="button"
                        type="button"
                        onClick={() => setExpanded((prev) => ({ ...prev, [org.id]: !isOpen }))}
                        aria-label={isOpen ? `Collapse ${org.name}` : `Expand ${org.name}`}
                        sx={{
                          border: 0,
                          bgcolor: "transparent",
                          cursor: "pointer",
                          color: INK_2,
                          display: "inline-flex",
                          p: 0.5,
                        }}
                      >
                        {isOpen ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                      </Box>
                      <Box sx={{ flex: 1, minWidth: 200 }}>
                        <Box sx={{ fontWeight: 600 }}>{org.name}</Box>
                        <Box sx={{ fontSize: 12.5, color: INK_3 }}>
                          {org.slug} · {org.workspaces.length} workspace
                          {org.workspaces.length === 1 ? "" : "s"}
                        </Box>
                      </Box>
                      <TriStateControl
                        value={toTriState(org.appsEnabled)}
                        disabled={busyKey !== null}
                        inheritLabel="Switch default"
                        onChange={(next) =>
                          void runMutation(`org:${org.id}`, () =>
                            appsClient.setOrganizationAccess(org.id, fromTriState(next), reason.trim()),
                          )
                        }
                      />
                    </Box>
                    <Collapse in={isOpen}>
                      <Box sx={{ bgcolor: "#faf9f6", borderTop: `1px solid ${LINE}` }}>
                        {org.workspaces.map((ws: AppsRolloutWorkspace) => (
                          <WorkspaceRow
                            key={ws.id}
                            ws={ws}
                            busy={busyKey !== null}
                            onToggle={(next) =>
                              void runMutation(`ws:${ws.id}`, () =>
                                appsClient.setWorkspaceAccess(ws.id, fromTriState(next), reason.trim()),
                              )
                            }
                          />
                        ))}
                      </Box>
                    </Collapse>
                  </Box>
                );
              })
            )}
          </Box>

          {data.unassignedWorkspaces.length > 0 && (
            <Box>
              <SectionTitle sx={{ fontSize: 16, mb: 1.5 }}>Unassigned workspaces</SectionTitle>
              <Box sx={{ border: `1px solid ${LINE}`, borderRadius: "16px", bgcolor: "#fff", overflow: "hidden" }}>
                {data.unassignedWorkspaces.map((ws) => (
                  <WorkspaceRow
                    key={ws.id}
                    ws={ws}
                    busy={busyKey !== null}
                    onToggle={(next) =>
                      void runMutation(`ws:${ws.id}`, () =>
                        appsClient.setWorkspaceAccess(ws.id, fromTriState(next), reason.trim()),
                      )
                    }
                  />
                ))}
              </Box>
            </Box>
          )}
        </Box>
      )}
    </Box>
  );
}

function WorkspaceRow({
  ws,
  busy,
  onToggle,
}: {
  ws: AppsRolloutWorkspace;
  busy: boolean;
  onToggle: (next: TriState) => void;
}) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 2,
        px: "24px",
        py: "11px",
        borderTop: `1px solid ${LINE}`,
        "&:first-of-type": { borderTop: 0 },
        flexWrap: "wrap",
      }}
    >
      <Box sx={{ flex: 1, minWidth: 180 }}>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          <Box sx={{ fontWeight: 500, fontSize: 14 }}>{ws.name}</Box>
          <StateChip tone={ws.effectiveEnabled ? "live" : "plain"} small>
            {ws.effectiveEnabled ? "ON" : "OFF"} · {ws.effectiveSource.replace("_", " ")}
          </StateChip>
        </Box>
        <Box sx={{ fontSize: 12, color: INK_3 }}>
          {ws.slug} · {ws.installedApps} app{ws.installedApps === 1 ? "" : "s"}
        </Box>
      </Box>
      <TriStateControl
        value={toTriState(ws.appsEnabled)}
        disabled={busy}
        inheritLabel="Inherit org"
        onChange={onToggle}
      />
    </Box>
  );
}
