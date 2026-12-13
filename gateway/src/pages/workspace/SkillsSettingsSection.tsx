import { Alert, Box, Stack, Switch, Typography } from "@mui/material";
import { useEffect, useState } from "react";
import {
  type WorkspaceSkillsSettings,
  loadWorkspaceSkillsSettings,
  updateWorkspaceSkillsSettings,
} from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { SKILLS_GITHUB_IMPORT } from "../../data/featureFlags";

/** Workspace Settings › General › Skills (GitHub import switch).
 *  Hidden completely when the server's `skills_github_import` feature flag is off. */
export default function SkillsSettingsSection() {
  const { capabilities } = useAuth();
  const [settings, setSettings] = useState<WorkspaceSkillsSettings | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const flagOn = capabilities?.features?.[SKILLS_GITHUB_IMPORT] === true;

  useEffect(() => {
    if (!flagOn) return;
    let active = true;
    setLoadError(null);
    loadWorkspaceSkillsSettings()
      .then((data) => {
        if (active) setSettings(data);
      })
      .catch((err) => {
        if (active) {
          setLoadError(err instanceof Error ? err.message : "Could not load skill settings.");
        }
      });
    return () => {
      active = false;
    };
  }, [flagOn]);

  if (!flagOn) {
    return null;
  }
  if (loadError) {
    return (
      <Stack spacing={1.5} sx={{ maxWidth: 560 }}>
        <Typography variant="h6">Skills</Typography>
        <Alert severity="error">{loadError}</Alert>
      </Stack>
    );
  }
  if (!settings || !settings.server_flag_enabled) {
    return null;
  }

  const orgDisabled = !settings.org_github_import_enabled;
  const canChange = capabilities.administersWorkspace && !orgDisabled;
  const checked = orgDisabled ? false : settings.workspace_github_import_enabled;

  const handleToggle = async (next: boolean) => {
    if (!canChange || saving) return;
    const prev = settings;
    setError(null);
    setSaving(true);
    setSettings({
      ...settings,
      workspace_github_import_enabled: next,
      github_import_enabled: next && settings.org_github_import_enabled,
    });
    try {
      const updated = await updateWorkspaceSkillsSettings(next);
      setSettings(updated);
    } catch (err) {
      setSettings(prev);
      setError(err instanceof Error ? err.message : "Could not update setting.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Stack spacing={1.5} sx={{ maxWidth: 560 }}>
      <Typography variant="h6">Skills</Typography>
      <Box sx={{ border: 1, borderColor: "divider", borderRadius: 2, p: 2 }}>
        <Stack direction="row" spacing={2} sx={{ alignItems: "flex-start", justifyContent: "space-between" }}>
          <Box sx={{ minWidth: 0 }}>
            <Typography
              variant="subtitle2"
              sx={{ color: orgDisabled ? "text.disabled" : "text.primary" }}
            >
              Allow importing skills from GitHub
            </Typography>
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
              {orgDisabled
                ? `Turned off for every workspace in ${settings.organization_name || "your organization"} by an organization admin.`
                : "People in this workspace can copy skills from public GitHub repos. Uploading a folder or zip isn't affected. Skills already imported from GitHub stay."}
            </Typography>
          </Box>
          <Switch
            checked={checked}
            disabled={!canChange || saving}
            slotProps={{ input: { "aria-label": "Allow importing skills from GitHub" } }}
            onChange={(e) => void handleToggle(e.target.checked)}
          />
        </Stack>
        {error && (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {error}
          </Alert>
        )}
      </Box>
    </Stack>
  );
}
