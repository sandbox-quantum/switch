import { ChevronRight, X } from "lucide-react";
import type { ReactNode } from "react";
import { Box, Button, Chip, Drawer, IconButton, Stack, Typography } from "@mui/material";
import BrandTile from "../../components/connectors/BrandTile";
import type { ConnectorApp, ConnectorAppCheck } from "@switch-console/switch-client/contracts/connectors";
import ConnectorAppCard from "./ConnectorAppCard";
import { SIDE_PANEL_PAPER } from "./SetupDialog";

/** A heading over some of the apps, and why they are together. */
export type AppGroup = { key: string; title: string; hint: string | null; apps: ConnectorApp[] };

/** The one button a row offers. Opening the app's panel is the row itself. */
export type RowAction = { label: string; ariaLabel: string; opens: "setup" | "panel" };

function AppRow({
  app,
  line,
  action,
  selected,
  onOpen,
  onSetUp,
}: {
  app: ConnectorApp;
  line: string | null;
  action: RowAction | null;
  selected: boolean;
  onOpen: () => void;
  onSetUp: () => void;
}) {
  return (
    <Stack
      direction="row"
      spacing={1.5}
      onClick={onOpen}
      sx={{
        alignItems: "center",
        px: 2,
        py: 1.25,
        cursor: "pointer",
        "&:not(:first-of-type)": { borderTop: "1px solid var(--sw-border)" },
        "&:hover": { backgroundColor: "action.hover" },
        ...(selected && { backgroundColor: "action.selected" }),
      }}
      data-testid={`app-row-${app.slug}`}
    >
      <BrandTile slug={app.slug} name={app.name} size={32} />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography variant="body2" sx={{ fontWeight: 600 }} noWrap>
          {app.name}
        </Typography>
        {line !== null && (
          <Typography variant="body2" noWrap sx={{ color: "text.secondary", mt: 0.25 }}>
            {line}
          </Typography>
        )}
      </Box>
      {action !== null && (
        <Button
          variant="outlined"
          size="small"
          sx={{ flexShrink: 0 }}
          aria-label={action.ariaLabel}
          onClick={(event) => {
            event.stopPropagation();
            if (action.opens === "setup") onSetUp();
            else onOpen();
          }}
        >
          {action.label}
        </Button>
      )}
      <IconButton
        size="small"
        aria-label={`Open ${app.name}`}
        onClick={(event) => {
          event.stopPropagation();
          onOpen();
        }}
      >
        <ChevronRight size={16} />
      </IconButton>
    </Stack>
  );
}

/**
 * Apps grouped under headings that say what state they are in, so a row
 * needs no status of its own: one quiet list each, one button a row.
 */
export function AppGroupList({
  groups,
  openApp,
  lineOf,
  actionOf,
  onOpen,
  onSetUp,
}: {
  groups: AppGroup[];
  openApp: string | null;
  lineOf: (app: ConnectorApp) => string | null;
  actionOf: (app: ConnectorApp) => RowAction | null;
  onOpen: (app: ConnectorApp) => void;
  onSetUp: (app: ConnectorApp) => void;
}) {
  return (
    <>
      {groups
        .filter((group) => group.apps.length > 0)
        .map(({ key, title, hint, apps }) => (
          <Box key={key} component="section" aria-label={title}>
            <Typography variant="overline" component="h3" sx={{ color: "text.secondary", lineHeight: 2 }}>
              {title}
              {hint !== null && (
                <Box component="span" sx={{ textTransform: "none", letterSpacing: 0 }}>
                  {` · ${hint}`}
                </Box>
              )}
            </Typography>
            <Box
              sx={{
                border: "1px solid var(--sw-border)",
                borderRadius: "10px",
                backgroundColor: "var(--sw-card)",
                overflow: "hidden",
              }}
            >
              {apps.map((app) => (
                <AppRow
                  key={app.slug}
                  app={app}
                  line={lineOf(app)}
                  action={actionOf(app)}
                  selected={app.slug === openApp}
                  onOpen={() => onOpen(app)}
                  onSetUp={() => onSetUp(app)}
                />
              ))}
            </Box>
          </Box>
        ))}
    </>
  );
}

/** One app's details, checks and changes, in the side panel beside the list. */
export function AppPanel({
  app,
  publicUrl,
  checkFailure,
  savedChecks,
  onCheckFailure,
  onChecked,
  onChanged,
  onClose,
  notice,
}: {
  app: ConnectorApp | null;
  publicUrl: string | null;
  checkFailure: string | null;
  savedChecks: ConnectorAppCheck[] | null;
  onCheckFailure: (message: string | null) => void;
  onChecked: () => void;
  onChanged: (message: string | null) => void;
  onClose: () => void;
  /** What just happened to the app, above its details. */
  notice: ReactNode;
}) {
  return (
    <Drawer
      anchor="right"
      open={app !== null}
      onClose={onClose}
      slotProps={{ paper: { sx: SIDE_PANEL_PAPER } }}
    >
      {app && (
        <Stack spacing={2} sx={{ p: 3 }} role="region" aria-label={`${app.name} app`}>
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "center" }}>
            <BrandTile slug={app.slug} name={app.name} size={40} />
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                Connector app
              </Typography>
              <Typography variant="h6" noWrap>
                {app.name}
              </Typography>
            </Box>
            <IconButton aria-label={`Close ${app.name}`} onClick={onClose}>
              <X size={18} />
            </IconButton>
          </Stack>
          {(app.serves ?? []).length > 0 && (
            <Box data-testid="app-serves">
              <Typography variant="overline" sx={{ color: "text.secondary" }}>
                Also used by
              </Typography>
              <Stack direction="row" useFlexGap spacing={0.75} sx={{ flexWrap: "wrap", mt: 0.5 }}>
                {(app.serves ?? []).map((name) => (
                  <Chip key={name} size="small" variant="outlined" label={name} />
                ))}
              </Stack>
              <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.75 }}>
                Saving, replacing or removing it changes all of them.
              </Typography>
            </Box>
          )}
          {notice}
          <ConnectorAppCard
            key={app.slug}
            app={app}
            savedChecks={savedChecks}
            publicUrl={publicUrl}
            checkFailure={checkFailure}
            onCheckFailure={onCheckFailure}
            onChecked={onChecked}
            onChanged={onChanged}
          />
          {app.scopes.length > 0 && (
            <Box>
              <Typography variant="overline" sx={{ color: "text.secondary" }}>
                Permissions it asks for
              </Typography>
              <Stack direction="row" useFlexGap spacing={0.75} sx={{ flexWrap: "wrap", mt: 0.5 }}>
                {app.scopes.map((scope) => (
                  <Chip key={scope} size="small" variant="outlined" label={scope} />
                ))}
              </Stack>
            </Box>
          )}
        </Stack>
      )}
    </Drawer>
  );
}
