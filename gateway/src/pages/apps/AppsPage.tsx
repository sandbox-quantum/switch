import { Alert, Box, Button, ButtonBase, Chip, CircularProgress, Typography } from "@mui/material";
import { Plus } from "lucide-react";
import { Link as RouterLink } from "react-router";
import PageHeader from "../../components/PageHeader";
import AppArt from "./AppArt";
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
    <Box>
      <PageHeader
        title={
          <Typography variant="h5" sx={{ mb: 3 }}>
            Apps
          </Typography>
        }
        actions={
          <Button component={RouterLink} to="/apps/new" variant="contained" startIcon={<Plus size={18} />}>
            New app
          </Button>
        }
      />
      {loading && <CircularProgress size={24} />}
      {error && <Alert severity="error">Could not read the workspace's apps: {error}</Alert>}
      {apps && apps.length === 0 && (
        <Typography sx={{ color: "text.secondary" }}>
          There is no app in this workspace yet. Start one with New app.
        </Typography>
      )}
      {apps && apps.length > 0 && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fill, minmax(280px, 1fr))",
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

function AppCard({ app }: { app: AppEntry }) {
  return (
    <ButtonBase
      component={RouterLink}
      to={`/apps/${app.slug}`}
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "stretch",
        justifyContent: "flex-start",
        textAlign: "left",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 3,
        overflow: "hidden",
        bgcolor: "background.paper",
        transition: "box-shadow 0.15s ease",
        "&:hover, &:focus-visible": { boxShadow: 3 },
      }}
    >
      <Box sx={{ position: "relative" }}>
        <AppArt app={app} glyph={56} sx={{ aspectRatio: "16 / 10" }} />
        {app.draft && (
          <Chip
            size="small"
            label="Draft · not live yet"
            sx={{ position: "absolute", top: 12, left: 12, bgcolor: "rgba(255,255,255,0.85)" }}
          />
        )}
      </Box>
      <Box sx={{ p: 2 }}>
        <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
          {app.name}
        </Typography>
        {app.description && (
          <Typography
            variant="body2"
            sx={{
              color: "text.secondary",
              mt: 0.5,
              display: "-webkit-box",
              WebkitLineClamp: 2,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
            }}
          >
            {app.description}
          </Typography>
        )}
      </Box>
    </ButtonBase>
  );
}
