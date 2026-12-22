import { Alert, Box, CircularProgress } from "@mui/material";
import { Plus } from "lucide-react";
import { Link as RouterLink } from "react-router";
import AppArt from "./AppArt";
import { AppButton, INK, INK_2, LINE, LINE_2, PAGE_SX, PageTitle, StateChip } from "./appLook";
import { type AppEntry, useApps } from "./appModel";

/**
 * The workspace's apps: what is installed on top of Switch, such as the
 * design playground. Everyone sees the ones that are live. Anyone may start
 * one; theirs stays a draft, shown to them and to the workspace's admins,
 * until an admin makes it live.
 */
export default function AppsPage() {
  const { data: apps, error, loading } = useApps();
  return (
    <Box sx={PAGE_SX}>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 2, mb: "30px" }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <PageTitle>Apps</PageTitle>
        </Box>
        <AppButton component={RouterLink} to="/apps/new" icon={<Plus />}>
          New app
        </AppButton>
      </Box>
      {loading && <CircularProgress size={24} />}
      {error && <Alert severity="error">Could not read the workspace's apps: {error}</Alert>}
      {apps && apps.length === 0 && (
        <Box sx={{ color: INK_2 }}>There is no app in this workspace yet. Start one with New app.</Box>
      )}
      {apps && apps.length > 0 && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))",
            gap: 3,
            maxWidth: 1240,
          }}
        >
          {apps.map((app) => (
            <AppCard key={app.slug} app={app} />
          ))}
        </Box>
      )}
    </Box>
  );
}

/** What an app's picture says about its state: a draft, or one that still needs setting up. */
export function CardState({ app }: { app: AppEntry }) {
  if (app.draft) return <StateChip tone="draft" onArt>Draft · not live yet</StateChip>;
  if (app.needsSetup > 0) return <StateChip tone="need" onArt>Needs setup</StateChip>;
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

function AppCard({ app }: { app: AppEntry }) {
  return (
    <Box
      component={RouterLink}
      to={`/apps/${app.slug}`}
      sx={{
        ...CARD_SX,
        textDecoration: "none",
        transition: "transform .15s ease, box-shadow .15s ease, border-color .15s ease",
        "&:hover": {
          transform: "translateY(-3px)",
          boxShadow: "0 14px 28px -18px rgba(16,18,20,.4)",
          borderColor: LINE_2,
        },
        "&:focus-visible": { outline: "2px solid #1596d6", outlineOffset: "2px" },
        "@media (prefers-reduced-motion: reduce)": { transition: "none" },
      }}
    >
      <AppArt app={app} glyph={64} picture sx={{ aspectRatio: "16 / 10", borderRadius: 0 }}>
        <CardState app={app} />
      </AppArt>
      <Box sx={{ padding: "16px 18px 18px", display: "flex", flexDirection: "column", gap: "4px", flex: 1 }}>
        <Box component="h3" sx={{ m: 0, fontSize: 16.5, fontWeight: 600 }}>
          {app.name}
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
  );
}
