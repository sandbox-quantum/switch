import { Alert, Box, CircularProgress, Drawer, IconButton, Popover } from "@mui/material";
import { Plus, RotateCcw, Shield, SlidersHorizontal, Sparkles, X } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Link as RouterLink } from "react-router";
import type { HiddenOfficialApp } from "@switch-console/switch-client/contracts/apps";
import { useAuth } from "../../data/AuthContext";
import { appsClient } from "../../data/clients";
import AppArt from "./AppArt";
import { describe } from "./appDialogs";
import {
  AppButton,
  INK,
  INK_2,
  INK_3,
  LINE,
  LINE_2,
  PAGE_SX,
  PageTitle,
  SectionTitle,
  StateChip,
} from "./appLook";
import { type AppEntry, useApps } from "./appModel";
import { SetupSection } from "./AppPage";

const BETA_BANNER_STORAGE_KEY = "switch.apps.betaBannerDismissed";

function readDismissed(): boolean {
  try {
    return window.localStorage.getItem(BETA_BANNER_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

/**
 * The workspace's apps: official Switch apps shipped by default, plus custom
 * workspace apps and drafts.
 */
export default function AppsPage() {
  const { capabilities, isOperator } = useAuth();
  const isAdmin = capabilities.administersWorkspace;
  const { data: apps, error, loading, refetch } = useApps();
  const [betaAnchor, setBetaAnchor] = useState<HTMLElement | null>(null);
  const [bannerDismissed, setBannerDismissed] = useState<boolean>(readDismissed);
  const [hiddenOfficial, setHiddenOfficial] = useState<HiddenOfficialApp[]>([]);
  const [restoringSlug, setRestoringSlug] = useState<string | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const [setupSlug, setSetupSlug] = useState<string | null>(null);

  const loadHidden = useCallback(async () => {
    if (!isAdmin) return;
    try {
      setHiddenOfficial(await appsClient.hiddenOfficialApps());
    } catch {
      // Optional endpoint; ignore on older servers or non-admins.
    }
  }, [isAdmin]);

  useEffect(() => {
    void loadHidden();
  }, [loadHidden]);

  const dismissBanner = () => {
    setBannerDismissed(true);
    try {
      window.localStorage.setItem(BETA_BANNER_STORAGE_KEY, "1");
    } catch {
      // Ignore storage failures.
    }
  };

  const restore = async (slug: string) => {
    setRestoringSlug(slug);
    setRestoreError(null);
    try {
      await appsClient.restoreOfficial(slug);
      await Promise.all([refetch(), loadHidden()]);
    } catch (failure) {
      setRestoreError(describe(failure));
    }
    setRestoringSlug(null);
  };

  const officialApps = (apps ?? []).filter((entry) => entry.official);
  const workspaceApps = (apps ?? []).filter((entry) => !entry.official);
  const setupApp = setupSlug ? (apps ?? []).find((entry) => entry.slug === setupSlug) ?? null : null;

  return (
    <Box sx={PAGE_SX}>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 2, mb: "22px", flexWrap: "wrap" }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, flexWrap: "wrap" }}>
            <PageTitle>Apps</PageTitle>
            {capabilities.appsBeta && (
              <Box
                component="button"
                type="button"
                onClick={(event) => setBetaAnchor(event.currentTarget)}
                aria-label="About Apps Beta"
                sx={{
                  border: 0,
                  bgcolor: "transparent",
                  p: 0,
                  cursor: "pointer",
                  display: "inline-flex",
                }}
              >
                <StateChip tone="beta">Beta</StateChip>
              </Box>
            )}
          </Box>
          <Popover
            open={Boolean(betaAnchor)}
            anchorEl={betaAnchor}
            onClose={() => setBetaAnchor(null)}
            anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
            slotProps={{ paper: { sx: { p: 2, maxWidth: 320, borderRadius: "14px" } } }}
          >
            <Box sx={{ fontWeight: 600, fontSize: 14, mb: 0.5 }}>Switch Apps (Beta)</Box>
            <Box sx={{ fontSize: 13.5, color: INK_2, lineHeight: 1.5 }}>
              Apps are in Beta while we expand the catalog and polish setup. Every app runs privately inside your
              workspace—public anonymous sharing is disabled during Beta.
            </Box>
          </Popover>
        </Box>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          {isOperator && (
            <AppButton component={RouterLink} to="/settings/org/apps-rollout" small icon={<Shield />}>
              Rollout controls
            </AppButton>
          )}
          <AppButton component={RouterLink} to="/apps/new" icon={<Plus />}>
            New app
          </AppButton>
        </Box>
      </Box>

      {capabilities.appsBeta && !bannerDismissed && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.5,
            p: "12px 16px",
            mb: "26px",
            maxWidth: 1240,
            borderRadius: "14px",
            bgcolor: "#fef8e7",
            border: "1px solid #f2dca2",
            color: "#6a4908",
            fontSize: 14,
          }}
        >
          <Sparkles size={16} style={{ flexShrink: 0 }} />
          <Box sx={{ flex: 1 }}>
            <strong>Apps is in Beta.</strong> Official Switch apps come ready to configure with your workspace
            agents, and you can build private workspace apps too.
          </Box>
          <IconButton size="small" aria-label="Dismiss Beta notice" onClick={dismissBanner}>
            <X size={16} />
          </IconButton>
        </Box>
      )}

      {loading && <CircularProgress size={24} />}
      {error && <Alert severity="error">Could not read the workspace's apps: {error}</Alert>}
      {restoreError && (
        <Alert severity="error" sx={{ mb: 2, maxWidth: 1240 }}>
          {restoreError}
        </Alert>
      )}

      {apps && apps.length === 0 && (
        <Box sx={{ color: INK_2 }}>There is no app in this workspace yet. Start one with New app.</Box>
      )}

      {officialApps.length > 0 && (
        <Box sx={{ mb: workspaceApps.length > 0 ? "38px" : 0 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: "14px" }}>
            <SectionTitle sx={{ fontSize: 18 }}>Official apps</SectionTitle>
            <StateChip tone="official" small>
              By Switch
            </StateChip>
          </Box>
          <AppGrid apps={officialApps} onOpenSetup={setSetupSlug} />
        </Box>
      )}

      {workspaceApps.length > 0 && (
        <Box>
          {officialApps.length > 0 && (
            <SectionTitle sx={{ fontSize: 18, mb: "14px" }}>Workspace apps</SectionTitle>
          )}
          <AppGrid apps={workspaceApps} onOpenSetup={setSetupSlug} />
        </Box>
      )}

      {isAdmin && hiddenOfficial.length > 0 && (
        <Box
          sx={{
            mt: "38px",
            pt: "22px",
            borderTop: `1px solid ${LINE}`,
            maxWidth: 1240,
          }}
        >
          <Box sx={{ fontSize: 13.5, fontWeight: 600, color: INK_2, mb: "10px" }}>
            Hidden official apps
          </Box>
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1.5 }}>
            {hiddenOfficial.map((item) => (
              <Box
                key={item.slug}
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 1.5,
                  px: "14px",
                  py: "8px",
                  borderRadius: "12px",
                  border: `1px solid ${LINE}`,
                  bgcolor: "#fff",
                  fontSize: 13.5,
                }}
              >
                <Box sx={{ fontWeight: 500 }}>{item.name}</Box>
                <AppButton
                  small
                  tone="ghost"
                  icon={<RotateCcw />}
                  disabled={restoringSlug !== null}
                  onClick={() => void restore(item.slug)}
                >
                  {restoringSlug === item.slug ? "Restoring…" : "Restore"}
                </AppButton>
              </Box>
            ))}
          </Box>
        </Box>
      )}

      <Drawer
        anchor="right"
        open={setupApp !== null}
        onClose={() => setSetupSlug(null)}
        slotProps={{ paper: { sx: { width: { xs: "100%", sm: 520 }, p: 3 } } }}
      >
        {setupApp && (
          <Box>
            <Box sx={{ display: "flex", alignItems: "center", justifyContent: "space-between", mb: 2 }}>
              <Box sx={{ fontWeight: 600, fontSize: 18 }}>Set up {setupApp.name}</Box>
              <IconButton size="small" aria-label="Close setup drawer" onClick={() => setSetupSlug(null)}>
                <X size={18} />
              </IconButton>
            </Box>
            <SetupSection
              app={setupApp}
              compact
              onChanged={() => {
                void refetch();
              }}
            />
          </Box>
        )}
      </Drawer>
    </Box>
  );
}

function AppGrid({
  apps,
  onOpenSetup,
}: {
  apps: AppEntry[];
  onOpenSetup: (slug: string) => void;
}) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))",
        gap: 3,
        maxWidth: 1240,
      }}
    >
      {apps.map((app) => (
        <AppCard key={app.slug} app={app} onOpenSetup={onOpenSetup} />
      ))}
    </Box>
  );
}

/** What an app's picture says about its state. */
export function CardState({ app }: { app: AppEntry }) {
  if (app.disabledByOperator) return <StateChip tone="need" onArt>Disabled</StateChip>;
  if (app.draft) return <StateChip tone="draft" onArt>Draft · not live yet</StateChip>;
  if (app.needsSetup > 0) return <StateChip tone="need" onArt>Needs setup</StateChip>;
  const hasOfflineAgent = app.setup.some(
    (slot) => slot.type === "agent" && slot.value && (slot.agentStatus === "offline" || slot.agentStatus === "missing"),
  );
  if (hasOfflineAgent) return <StateChip tone="draft" onArt>Agent offline</StateChip>;
  return null;
}

/** The card an app is shown as: its picture, its name and a line about it. */
export const CARD_SX = {
  border: `1px solid ${LINE}`,
  borderRadius: "18px",
  bgcolor: "#fff",
  overflow: "hidden",
  display: "flex",
  flexDirection: "column",
  textAlign: "left",
  color: INK,
} as const;

function AppCard({
  app,
  onOpenSetup,
}: {
  app: AppEntry;
  onOpenSetup: (slug: string) => void;
}) {
  return (
    <Box
      sx={{
        ...CARD_SX,
        transition: "transform .15s ease, box-shadow .15s ease, border-color .15s ease",
        "&:hover": {
          transform: "translateY(-3px)",
          boxShadow: "0 14px 28px -18px rgba(16,18,20,.4)",
          borderColor: LINE_2,
        },
        "@media (prefers-reduced-motion: reduce)": { transition: "none" },
      }}
    >
      <Box
        component={RouterLink}
        to={`/apps/${app.slug}`}
        sx={{
          textDecoration: "none",
          color: "inherit",
          display: "flex",
          flexDirection: "column",
          flex: 1,
          "&:focus-visible": { outline: "2px solid #1596d6", outlineOffset: "2px" },
        }}
      >
        <AppArt app={app} glyph={64} picture sx={{ aspectRatio: "16 / 10", borderRadius: 0 }}>
          <CardState app={app} />
        </AppArt>
        <Box sx={{ padding: "16px 18px 14px", display: "flex", flexDirection: "column", gap: "4px", flex: 1 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
            <Box component="h3" sx={{ m: 0, fontSize: 16.5, fontWeight: 600 }}>
              {app.name}
            </Box>
            {app.official && (
              <StateChip tone="official" small>
                Official
              </StateChip>
            )}
            {app.visibility === "admins" && (
              <StateChip tone="plain" small>
                Admins only
              </StateChip>
            )}
          </Box>
          {app.description && (
            <Box
              component="p"
              sx={{
                m: 0,
                fontSize: 13.5,
                color: INK_2,
                display: "-webkit-box",
                WebkitLineClamp: 2,
                WebkitBoxOrient: "vertical",
                overflow: "hidden",
              }}
            >
              {app.description}
            </Box>
          )}
        </Box>
      </Box>
      {app.canManage && app.needsSetup > 0 && (
        <Box
          sx={{
            px: "18px",
            pb: "14px",
            pt: "4px",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <Box sx={{ fontSize: 12.5, color: INK_3 }}>
            {app.needsSetup} setup {app.needsSetup === 1 ? "item" : "items"} left
          </Box>
          <AppButton small icon={<SlidersHorizontal />} onClick={() => onOpenSetup(app.slug)}>
            Set up
          </AppButton>
        </Box>
      )}
    </Box>
  );
}
