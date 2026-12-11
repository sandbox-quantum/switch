import { Alert, Box, Paper, Stack, Switch, Typography } from "@mui/material";
import { useEffect, useState } from "react";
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
  const [error, setError] = useState<string | null>(null);

  const flagOn = Boolean(capabilities?.features?.[SKILLS_GITHUB_IMPORT]);

  useEffect(() => {
    if (!flagOn) return;
    let active = true;
    loadWorkspaceSkillsSettings()
      .then((data) => {
        if (active) setSettings(data);
      })
      .catch((err: unknown) => {
        if (active) {
          setError(err instanceof Error ? err.message : "Could not load skill settings.");
        }
      });
    return () => {
      active = false;
    };
  }, [flagOn]);

  if (!flagOn) return null;
  if (!settings && !error) return null;
  if (settings && !settings.server_flag_enabled) return null;

  const orgOff = settings ? !settings.org_github_import_enabled : false;
  const checked = settings ? settings.github_import_enabled : false;
  const canEdit = capabilities.administersWorkspace && !orgOff && !saving;

  const handleToggle = async (next: boolean) => {
    if (!settings) return;
    setError(null);
    setSaving(true);
    const prev = settings;
    setSettings({ ...settings, github_import_enabled: next, workspace_github_import_enabled: next });
    try {
      const updated = await updateWorkspaceSkillsSettings(next);
      setSettings(updated);
    } catch (err) {
      setSettings(prev);
      setError(err instanceof Error ? err.message : "Could not update skill settings.");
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
        {error && (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {error}
          </Alert>
        )}
      </Paper>
    </Stack>
  );
}
