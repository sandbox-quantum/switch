import { ArrowLeft, Copy, Plus, Snowflake } from "lucide-react";
import { Alert, Box, Button, Chip, Divider, Stack, TextField, Typography } from "@mui/material";
import { useMemo, useState } from "react";
import { useNavigate } from "react-router";
import PageHeader from "../../components/PageHeader";
import { type SkillDetail, duplicateSkill } from "../../data/api";
import { MONO_SX } from "../../theme/format";
import AttachSkillDialog from "./AttachSkillDialog";
import { ReadOnlyBanner } from "./detailParts";
import SkillFilesEditor, { webRowsFromFilesMap } from "./SkillFilesEditor";
import { formatSkillApiError } from "./skillFiles";
import {
  SKILLS_PATH,
  type SkillPageState,
  duplicatedText,
  isShared,
  isSkillGone,
  keptPageText,
  keptVersionText,
  readerDeliveryWarning,
  skillOwnerName,
  skillPath,
} from "./skillSharing";
import { SkillAccessChip, SkillAgentChips, SkillCallout, SkillWhen, useNarrow } from "./skillSharingParts";
import { useSkillLimits } from "./useSkillLimits";

interface Props {
  skill: SkillDetail;
  /** The agent a kept copy was opened from, to lead back to. */
  fromAgent?: SkillPageState["fromAgent"];
  /** The skill turned out to be deleted or no longer shared. */
  onGone: () => void;
  /** The viewer's agents that have it changed. */
  onChanged: () => void;
}

const READ_ONLY = { htmlInput: { readOnly: true } };
const noChange = () => {};

/**
 * A skill the viewer can read but not change: one somebody shares with the
 * workspace, or the copy their agents kept when it stopped being shared. They
 * can attach the first to their agents, and duplicate either into their own
 * Library.
 */
export default function SkillReadOnlyView({ skill, fromAgent, onGone, onChanged }: Props) {
  const navigate = useNavigate();
  const limits = useSkillLimits();
  const narrow = useNarrow();
  const [attachOpen, setAttachOpen] = useState(false);
  const [duplicating, setDuplicating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const kept = skill.kept ?? null;
  const owner = skillOwnerName(kept ?? skill);
  const files = useMemo(() => webRowsFromFilesMap(skill.files ?? {}), [skill.files]);
  const back = kept && fromAgent ? fromAgent : null;

  const duplicate = async () => {
    setDuplicating(true);
    setError(null);
    try {
      const copy = await duplicateSkill(skill.id);
      const state: SkillPageState = { notice: duplicatedText(copy, skill) };
      navigate(skillPath(copy.id), { state });
    } catch (err) {
      if (isSkillGone(err)) onGone();
      else setError(formatSkillApiError(err, "Could not duplicate the skill."));
      setDuplicating(false);
    }
  };

  const duplicateButton = (
    <Button
      key="duplicate"
      variant={kept ? "contained" : "outlined"}
      startIcon={<Copy size="1em" />}
      loading={duplicating}
      loadingPosition="start"
      fullWidth={narrow}
      onClick={() => void duplicate()}
    >
      {duplicating ? "Duplicating…" : "Duplicate to my Library"}
    </Button>
  );
  const attachButton = !kept && (
    <Button
      key="attach"
      variant="contained"
      startIcon={<Plus size="1em" />}
      fullWidth={narrow}
      onClick={() => setAttachOpen(true)}
    >
      Attach to agent…
    </Button>
  );

  return (
    <Stack spacing={3} sx={{ maxWidth: 920 }}>
      <Box>
        <Button
          startIcon={<ArrowLeft size="1em" />}
          onClick={() => navigate(back ? back.path : SKILLS_PATH)}
          sx={{ mb: 1 }}
        >
          {back ? `Back to ${back.name}` : "Back to skills"}
        </Button>
        <PageHeader
          title={
            <Stack direction="row" spacing={1.5} useFlexGap sx={{ alignItems: "center", flexWrap: "wrap" }}>
              <Typography variant="h5">{skill.title}</Typography>
              <Chip label={skill.slug} size="small" sx={MONO_SX} />
              {!kept && <SkillAccessChip shared={isShared(skill)} />}
            </Stack>
          }
          description={
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
              {kept ? (
                keptVersionText(kept, skill.updated_at)
              ) : (
                <>
                  Owned by {owner} · updated <SkillWhen iso={skill.updated_at} />
                </>
              )}
            </Typography>
          }
          // Beside the heading the main action comes last; stacked under it, first.
          actions={narrow ? undefined : [duplicateButton, attachButton]}
        />
        {narrow && (
          <Stack spacing={1} sx={{ mt: 2 }}>
            {attachButton}
            {duplicateButton}
          </Stack>
        )}
      </Box>

      {kept ? (
        <SkillCallout icon={Snowflake} tone="warning">
          <strong>No longer updated.</strong> {keptPageText(kept)}
        </SkillCallout>
      ) : (
        <ReadOnlyBanner
          whose={`Only ${owner} can change this skill. Your agents get the updates automatically. To make your own version, duplicate it.`}
        />
      )}
      {error && <Alert severity="error">{error}</Alert>}

      <Stack spacing={2.5}>
        {/* The viewer can't fix it, but it is why their agent may not load the skill. */}
        {skill.delivery_warning && <Alert severity="warning">{readerDeliveryWarning(skill)}</Alert>}
        <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
          <TextField label="Title" value={skill.title} fullWidth slotProps={READ_ONLY} />
          <TextField
            label="Short name"
            value={skill.slug}
            fullWidth
            slotProps={{ htmlInput: { readOnly: true, style: { fontFamily: "monospace" } } }}
          />
        </Stack>
        <TextField
          label="When should an agent use this skill?"
          value={skill.description}
          fullWidth
          slotProps={READ_ONLY}
        />
        <TextField
          label="SKILL.md"
          value={skill.content}
          multiline
          minRows={14}
          fullWidth
          slotProps={READ_ONLY}
          sx={{ "& textarea": MONO_SX }}
        />
        {files.length > 0 && (
          <SkillFilesEditor
            rows={files}
            mainContent={skill.content}
            limits={limits}
            unchangedFiles={skill.files}
            readOnly
            note={
              skill.has_scripts && (
                <Typography variant="body2" sx={{ color: "text.secondary" }}>
                  Includes scripts that run on agents it&apos;s attached to.
                </Typography>
              )
            }
            onChange={noChange}
          />
        )}
      </Stack>

      <Divider />

      <Stack spacing={1.5}>
        <Typography variant="h6">{kept ? "Your agents with this version" : "Your agents with this skill"}</Typography>
        {skill.attached_agents.length === 0 ? (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            None of your agents yet.
          </Typography>
        ) : (
          <SkillAgentChips agents={skill.attached_agents} />
        )}
      </Stack>

      {attachOpen && (
        <AttachSkillDialog
          skill={skill}
          onClose={() => setAttachOpen(false)}
          onDone={(result) => {
            setAttachOpen(false);
            if (result === "gone") onGone();
            else onChanged();
          }}
        />
      )}
    </Stack>
  );
}
