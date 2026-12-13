import { Alert, Box, Stack, Switch, Typography } from "@mui/material";
import { useEffect, useState } from "react";
import {
  type OrganizationSkillsSettings,
  loadOrganizationSkillsSettings,
  updateOrganizationSkillsSettings,
} from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { SKILLS_GITHUB_IMPORT } from "../../data/featureFlags";

/** Organization settings › General › Skills (org-wide GitHub import switch).
 *  Shown only to org admins when the server's `skills_github_import` flag is on. */
export default function OrganizationSkillsSettingsSection({
  administers,
  organizationName,
}: {
  administers: boolean;
  organizationName: string;
}) {
  const { capabilities } = useAuth();
  const [settings, setSettings] = useState<OrganizationSkillsSettings | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const flagOn = capabilities?.features?.[SKILLS_GITHUB_IMPORT] === true;

  useEffect(() => {
    if (!administers || !flagOn) return;
    let active = true;
    setLoadError(null);
    loadOrganizationSkillsSettings()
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
  }, [administers, flagOn]);

  if (!administers || !flagOn) {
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

  const enabled = settings.github_import_enabled;

  const handleToggle = async (next: boolean) => {
    if (saving) return;
    const prev = settings;
    setError(null);
    setSaving(true);
    setSettings({ ...settings, github_import_enabled: next });
    try {
      const updated = await updateOrganizationSkillsSettings(next);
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
            <Typography variant="subtitle2">Allow importing skills from GitHub</Typography>
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
              {enabled
                ? "On: each workspace decides for itself. Uploading a folder or zip isn't affected. Skills already imported from GitHub stay."
                : `Off: no workspace in ${organizationName} can import skills from GitHub, whatever its own setting. Uploading a folder or zip isn't affected. Skills already imported from GitHub stay.`}
            </Typography>
            {!enabled && (
              <Typography variant="body2" sx={{ color: "text.secondary", mt: 1 }}>
                Turning it on again lets each workspace decide for itself.
              </Typography>
            )}
          </Box>
          <Switch
            checked={enabled}
            disabled={saving}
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
