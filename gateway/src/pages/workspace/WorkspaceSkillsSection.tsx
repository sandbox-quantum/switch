import { Alert, Box, Button, Paper, Stack, Switch, Typography } from "@mui/material";
import { useCallback, useEffect, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import {
  type WorkspaceSkillsSettings,
  loadWorkspaceSkillsSettings,
  updateWorkspaceSkillsSettings,
} from "../../data/api";
import { SKILLS_GITHUB_IMPORT } from "../../data/featureFlags";

export default function WorkspaceSkillsSection() {
  const { capabilities } = useAuth();
  const [settings, setSettings] = useState<WorkspaceSkillsSettings | null>(null);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  const flagOn = Boolean(capabilities?.features?.[SKILLS_GITHUB_IMPORT]);

  const fetchSettings = useCallback(() => {
    setLoadError(null);
    return loadWorkspaceSkillsSettings()
      .then((data) => {
        setSettings(data);
        setLoadError(null);
      })
      .catch((err: unknown) => {
        setSettings(null);
        setLoadError(err instanceof Error ? err.message : "Could not load skill settings.");
      });
  }, []);

  useEffect(() => {
    if (!flagOn) return;
    let active = true;
    setLoadError(null);
    loadWorkspaceSkillsSettings()
      .then((data) => {
        if (active) {
          setSettings(data);
          setLoadError(null);
        }
      })
      .catch((err: unknown) => {
        if (active) {
          setSettings(null);
          setLoadError(err instanceof Error ? err.message : "Could not load skill settings.");
        }
      });
    return () => {
      active = false;
    };
  }, [flagOn]);

  if (!flagOn) return null;
  if (!settings && !loadError) return null;
  if (settings && !settings.server_flag_enabled) return null;

  if (!settings && loadError) {
    return (
      <Stack spacing={1.5} sx={{ maxWidth: 560 }}>
        <Typography variant="h6">Skills</Typography>
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => void fetchSettings()}>
              Retry
            </Button>
          }
        >
          {loadError}
        </Alert>
      </Stack>
    );
  }

  const orgOff = settings ? !settings.org_github_import_enabled : false;
  const checked = settings ? settings.github_import_enabled : false;
  const canEdit = capabilities.administersWorkspace && !orgOff && !saving;

  const handleToggle = async (next: boolean) => {
    if (!settings) return;
    setSaveError(null);
    setSaving(true);
    const prev = settings;
    setSettings({ ...settings, github_import_enabled: next, workspace_github_import_enabled: next });
    try {
      const updated = await updateWorkspaceSkillsSettings(next);
      setSettings(updated);
    } catch (err) {
      setSettings(prev);
      setSaveError(err instanceof Error ? err.message : "Could not update skill settings.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Stack spacing={1.5} sx={{ maxWidth: 560 }}>
      <Typography variant="h6">Skills</Typography>
      <Paper variant="outlined" sx={{ p: 2 }}>
        <Stack
          direction="row"
          spacing={2}
          sx={{ alignItems: "flex-start", justifyContent: "space-between" }}
        >
          <Box>
            <Typography variant="subtitle2">Allow importing skills from GitHub</Typography>
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
              {orgOff
                ? `Turned off for every workspace in ${settings?.organization_name || "this organization"} by an organization admin. Uploading a folder or zip isn't affected. Skills already imported stay.`
                : "People in this workspace can copy skills from public GitHub repos. Uploading a folder or zip isn't affected. Skills already imported stay."}
            </Typography>
          </Box>
          <Switch
            checked={checked}
            disabled={!canEdit}
            slotProps={{ input: { "aria-label": "Allow importing skills from GitHub" } }}
            onChange={(_, next) => void handleToggle(next)}
          />
        </Stack>
        {saveError && (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {saveError}
          </Alert>
        )}
      </Paper>
    </Stack>
  );
}
