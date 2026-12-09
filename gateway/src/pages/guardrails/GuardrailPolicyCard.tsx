import { Copy, ExternalLink } from "lucide-react";
import { Card, CardActions, CardContent, IconButton, Link, Stack, Tooltip, Typography } from "@mui/material";
import { type ReactNode, useState } from "react";
import PageHeader from "../../components/PageHeader";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { MONO_SX } from "../../theme/format";

/** What Switch Trust does not check, said wherever a policy is shown, so no
 *  one takes it to cover every file. Mirrors `file_text.py`'s kinds. */
export const TRUST_COVERAGE =
  "Switch Trust reads text: each message and the text in attached files, up to the first 20,000 characters, " +
  "with a note on anything past that. Images, audio, video, archives, and Office files other than Word " +
  "documents can't be read, so they are delivered unchecked.";

/**
 * The Switch Trust policy that checks messages, as a card: headed by its
 * name, when Switch Trust gave one as the policy was connected, its ID, to
 * copy, and where to see it on Switch Trust, which lists its detectors.
 *
 * `actions` go in the card's corner: the organization's page puts
 * Disconnect there; the workspace's, which only reads the policy, nothing.
 */
export default function GuardrailPolicyCard({
  policyId,
  policyName,
  policyUrl,
  actions,
}: {
  policyId: string;
  policyName: string | null;
  /** Null when the policy is on a Switch Trust Switch can't link into. */
  policyUrl: string | null;
  actions?: ReactNode;
}) {
  const [copied, setCopied] = useState<"yes" | "refused" | null>(null);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(policyId);
      setCopied("yes");
    } catch {
      setCopied("refused");
    }
  };

  return (
    <Card variant="outlined" sx={{ borderRadius: "16px", maxWidth: 640 }}>
      <CardContent>
        <PageHeader
          title={
            <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600 }}>
              {policyName ?? "Switch Trust policy"}
            </Typography>
          }
          description={
            <>
              <Stack direction="row" spacing={0.5} sx={{ alignItems: "center", mt: 0.5 }}>
                <Typography component="span" sx={{ ...MONO_SX, wordBreak: "break-all" }}>
                  {policyId}
                </Typography>
                <Tooltip title="Copy the policy ID">
                  <IconButton size="small" aria-label="Copy the policy ID" onClick={() => void copy()}>
                    <Copy size={18} />
                  </IconButton>
                </Tooltip>
              </Stack>
              <Typography
                variant="caption"
                role="status"
                sx={{
                  color: "text.secondary",
                  display: "block"
                }}>
                {copied === "refused" ? "Your browser blocked the clipboard. Select the ID and copy it." : ""}
              </Typography>
            </>
          }
          actions={actions}
        />
        {policyUrl && (
          <Typography
            variant="body2"
            sx={{
              color: "text.secondary",
              mt: 1
            }}>
            Its detectors for user and assistant messages are listed on Switch Trust.
          </Typography>
        )}
        <Typography
          variant="body2"
          sx={{
            color: "text.secondary",
            mt: 1
          }}>
          {TRUST_COVERAGE}
        </Typography>
      </CardContent>
      {policyUrl && (
        <CardActions sx={{ borderTop: "1px solid var(--sw-border)", px: 2 }}>
          <Link href={policyUrl} target="_blank" rel="noopener noreferrer" underline="hover">
            <Stack direction="row" spacing={0.5} sx={{ alignItems: "center" }}>
              <span>View on Switch Trust</span>
              <ExternalLink aria-hidden size={16} />
            </Stack>
          </Link>
        </CardActions>
      )}
      <SuccessSnackbar message={copied === "yes" ? "Copied the policy ID." : null} onClose={() => setCopied(null)} />
    </Card>
  );
}
