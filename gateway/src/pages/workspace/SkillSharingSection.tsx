import { Alert, FormControlLabel, Stack, Switch, Typography } from "@mui/material";
import { useCallback, useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { loadSkillSharingSetting, setSkillSharingSetting } from "../../data/api";
import { SHARING_SETTING_HELP, turnOffQuestionText } from "../resources/skillSharing";
import { useLoad } from "./useLoad";

const load = () => loadSkillSharingSetting(true);

/**
 * Workspace settings › General › Skills: "Members can share skills", for a
 * workspace admin. Turning it off asks first when it takes skills off any
 * agent; nothing is deleted either way.
 */
export default function SkillSharingSection() {
  const { data, error, refetch } = useLoad(load);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const apply = useCallback(
    async (on: boolean) => {
      setSaving(true);
      setSaveError(null);
      try {
        await setSkillSharingSetting(on);
        setNotice(on ? "Skill sharing is on." : "Skill sharing is off.");
        await refetch();
      } finally {
        setSaving(false);
      }
    },
    [refetch],
  );

  const change = (on: boolean) => {
    if (!on && (data?.agents_affected ?? 0) > 0) {
      setAsking(true);
      return;
    }
    void apply(on).catch((err: unknown) =>
      setSaveError(err instanceof Error ? err.message : "Could not change skill sharing."),
    );
  };

  const question = turnOffQuestionText(data?.agents_affected ?? 0);
  return (
    <Stack spacing={1.5}>
      <Typography variant="h6">Skills</Typography>
      {error !== null ? (
        <Alert severity="error">Couldn't read the skill sharing setting: {error}</Alert>
      ) : (
        <>
          <FormControlLabel
            control={
              <Switch
                checked={data?.members_can_share_skills ?? true}
                disabled={data === null || saving}
                onChange={(event) => change(event.target.checked)}
              />
            }
            label="Members can share skills"
          />
          <Typography variant="body2" sx={{ color: "text.secondary", maxWidth: 640 }}>
            {SHARING_SETTING_HELP}
          </Typography>
        </>
      )}
      {saveError && <Alert severity="error">{saveError}</Alert>}
      {asking && (
        <ConfirmDialog
          open
          title={question.title}
          description={question.body}
          confirmLabel="Turn off"
          tone="destructive"
          onConfirm={() => apply(false)}
          onClose={() => setAsking(false)}
        />
      )}
      <SuccessSnackbar message={notice} onClose={() => setNotice(null)} />
    </Stack>
  );
}
