import { Alert, Box, Button, Card, Chip, CircularProgress, Link, Stack, Typography } from "@mui/material";
import { CircleAlert, CircleCheck, CircleDashed, TriangleAlert } from "lucide-react";
import { useCallback, useEffect } from "react";
import { Link as RouterLink } from "react-router";
import PageHeader from "../../../components/PageHeader";
import { useAuth } from "../../../data/AuthContext";
import { gatewayCall } from "../../../data/gatewayCall";
import { useLoad } from "../../workspace/useLoad";
import { type ClusterReport, readClusterReport } from "./clusterReport";
import {
  type CardView,
  EMPTY_STATE,
  HOW_TO_UPDATE_PATH,
  type Tone,
  accountLine,
  cards,
  noReportYet,
  pill,
} from "./clusterView";

/** Core keeps the answer for 60 seconds, so the page asks again as often. */
export const REFRESH_MS = 60_000;

export const READ_ONLY_BANNER =
  "This page shows your cluster. To install, update, resize or remove it, use the package from a terminal. Nothing here changes your AWS.";

/** The organization's cluster, read only: Core answers for its admins and the
 * operator, and only on a server installed with the self-deploy package. */
export async function fetchCluster(organizationId: string): Promise<ClusterReport> {
  const res = await gatewayCall(`/org/${encodeURIComponent(organizationId)}/cluster`, {});
  return readClusterReport(await res.json());
}

const TONE_COLOR: Record<Tone, string> = {
  ok: "success.main",
  warning: "warning.main",
  critical: "error.main",
  unknown: "text.secondary",
};

function ToneIcon({ tone }: { tone: Tone }) {
  const props = { size: 16, "aria-hidden": true } as const;
  const icon =
    tone === "ok" ? (
      <CircleCheck {...props} />
    ) : tone === "warning" ? (
      <TriangleAlert {...props} />
    ) : tone === "critical" ? (
      <CircleAlert {...props} />
    ) : (
      <CircleDashed {...props} />
    );
  return (
    <Box component="span" sx={{ color: TONE_COLOR[tone], display: "inline-flex", mt: "3px", flexShrink: 0 }}>
      {icon}
    </Box>
  );
}

const TONE_WORD: Record<Tone, string> = { ok: "OK", warning: "Warning", critical: "Problem", unknown: "Unknown" };

function ClusterCard({ card }: { card: CardView }) {
  const footerIsLink = card.title === "Version" && !card.unreadable;
  return (
    <Card
      variant="outlined"
      component="section"
      aria-label={card.title}
      sx={{ p: 2.5, display: "flex", flexDirection: "column", gap: 1.5, minHeight: 200 }}
    >
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", flexWrap: "wrap" }}>
        <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600 }}>
          {card.title}
        </Typography>
        {card.tag !== undefined && <Chip size="small" variant="outlined" label={card.tag} sx={{ color: "text.secondary" }} />}
      </Stack>
      <Stack component="ul" spacing={0.75} sx={{ listStyle: "none", m: 0, p: 0, flex: 1 }}>
        {card.lines.map((line, i) => (
          <Stack component="li" key={i} direction="row" spacing={1} sx={{ alignItems: "flex-start" }}>
            {card.icons !== false && <ToneIcon tone={line.tone} />}
            <Typography
              variant={line.style === "headline" ? "subtitle1" : "body2"}
              sx={{
                ...(line.style === "headline" ? { fontWeight: 600, lineHeight: 1.4 } : {}),
                ...(line.style === "secondary" ? { color: "text.secondary" } : {}),
              }}
            >
              {card.icons !== false && (
                <Box component="span" sx={visuallyHidden}>
                  {TONE_WORD[line.tone]}:{" "}
                </Box>
              )}
              {line.text}
              {line.code !== undefined && (
                <Box component="span" sx={{ color: "text.secondary" }}>
                  {" "}
                  ({line.code})
                </Box>
              )}
            </Typography>
          </Stack>
        ))}
      </Stack>
      {card.details !== undefined && (
        <Box component="details" sx={{ "& summary": { cursor: "pointer", fontSize: 13 } }}>
          <summary>Show every check</summary>
          <Stack component="ul" spacing={0.5} sx={{ listStyle: "none", m: 0, mt: 1, p: 0 }}>
            {card.details.map((line, i) => (
              <Stack component="li" key={i} direction="row" spacing={1} sx={{ alignItems: "flex-start" }}>
                <ToneIcon tone={line.tone} />
                <Typography variant="body2">{line.text}</Typography>
              </Stack>
            ))}
          </Stack>
        </Box>
      )}
      {(card.footer !== "" || footerIsLink) && (
        <Typography variant="caption" sx={{ color: "text.secondary", borderTop: 1, borderColor: "divider", pt: 1.5 }}>
          {footerIsLink ? (
            <Link component={RouterLink} to={`${HOW_TO_UPDATE_PATH}#update`}>
              How to update or roll back →
            </Link>
          ) : (
            card.footer
          )}
        </Typography>
      )}
    </Card>
  );
}

const visuallyHidden = {
  position: "absolute",
  width: 1,
  height: 1,
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
} as const;

const PILL_COLOR: Record<Tone, "success" | "warning" | "error" | "default"> = {
  ok: "success",
  warning: "warning",
  critical: "error",
  unknown: "default",
};

/** Organization settings › Cluster: the private cluster's health, version,
 * devices, cost and last self-check, and anything that needs attention. It
 * changes nothing: every request it sends is a GET. */
export default function ClusterPage() {
  const { session } = useAuth();
  const organizationId = session?.tenant?.organization_id ?? null;
  const load = useCallback(
    () => (organizationId === null ? Promise.reject(new Error("This workspace belongs to no organization.")) : fetchCluster(organizationId)),
    [organizationId],
  );
  const { data: report, error, refetch } = useLoad(load);

  useEffect(() => {
    const timer = window.setInterval(() => void refetch(), REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [refetch]);

  const now = new Date();
  const status = report === null ? null : pill(report, now);
  const account = report === null ? null : accountLine(report.deployment);

  return (
    <Stack spacing={3} sx={{ maxWidth: 1200 }}>
      <PageHeader
        title={
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "center", flexWrap: "wrap" }}>
            <Typography variant="h5" component="h1">
              Your cluster
            </Typography>
            {status !== null && <Chip size="small" color={PILL_COLOR[status.tone]} label={status.label} />}
          </Stack>
        }
        description={
          account !== null && (
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
              {account}
            </Typography>
          )
        }
        actions={
          <Button component={RouterLink} to={HOW_TO_UPDATE_PATH} variant="outlined">
            How to update or change it →
          </Button>
        }
      />
      <Box role="note" sx={{ bgcolor: "action.hover", color: "text.primary", borderRadius: 1, px: 2, py: 1.25 }}>
        <Typography variant="body2">{READ_ONLY_BANNER}</Typography>
      </Box>
      {error !== null && (
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => void refetch()}>
              Try again
            </Button>
          }
        >
          Couldn't read your cluster's status: {error}
        </Alert>
      )}
      {report === null && error === null && <CircularProgress aria-label="Loading your cluster" />}
      {report !== null && (
        <>
          {noReportYet(report) && <Alert severity="info">{EMPTY_STATE}</Alert>}
          <Box
            sx={{
              display: "grid",
              gap: 2,
              gridTemplateColumns: { xs: "1fr", sm: "repeat(2, 1fr)", lg: "repeat(3, 1fr)" },
            }}
          >
            {cards(report, now).map((card) => (
              <ClusterCard key={card.title} card={card} />
            ))}
          </Box>
        </>
      )}
    </Stack>
  );
}
