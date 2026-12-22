import { Box, Button, Card, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import { Check, Copy } from "lucide-react";
import { type ReactNode, useState } from "react";

/** Where the package, the walkthrough, the release notes and AGENT.md are.
 * Null until a release publishes them: the page then leaves that button out
 * rather than linking somewhere that doesn't exist. */
export const SELF_DEPLOY_LINKS: Readonly<Record<"package" | "walkthrough" | "releaseNotes" | "agentMd", string | null>> = {
  package: null,
  walkthrough: null,
  releaseNotes: null,
  agentMd: null,
};

/** What a cluster costs a month in AWS, by size, as estimates at list prices:
 * the low end a quarter of people using their agents at once, the high end
 * half. An empty list shows that estimates are coming instead. */
export const COST_BY_SIZE: readonly { size: string; people: string; perMonth: string }[] = [
  { size: "Small", people: "up to 10 people", perMonth: "about $1,050–1,450 a month" },
  { size: "Medium", people: "up to 50 people", perMonth: "about $1,950–3,150 a month" },
  { size: "Large", people: "up to 100 people", perMonth: "about $3,400–5,400 a month" },
];

export const COST_NOTE =
  "Estimates at AWS list prices (US East), before any savings plan, which can cut 30–40%. The lower figure assumes a quarter of people use their agents at the same time, the higher one half. AI usage is billed by your AI provider. Data transfer is extra and grows with use.";

export const COST_COMING = "Cost estimates coming soon.";

/** What someone types or says, word for word as the walkthrough has it, each
 * with a copy button that copies exactly it. */
export const COMMANDS = {
  logIn: "aws sso login --profile <their profile>",
  install: "Read AGENT.md and deploy Switch into this AWS account.",
  update: "Update Switch to the latest release, following AGENT.md.",
  rollBack: "Roll back Switch to the version before, following AGENT.md.",
  selfcheck: "./selfcheck.sh all",
} as const;

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Tooltip title={copied ? "Copied" : "Copy"}>
      <IconButton
        size="small"
        aria-label={`Copy “${text}”`}
        onClick={() => {
          void navigator.clipboard?.writeText(text).then(() => {
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1500);
          });
        }}
      >
        {copied ? <Check size={14} aria-hidden /> : <Copy size={14} aria-hidden />}
      </IconButton>
    </Tooltip>
  );
}

function Command({ text }: { text: string }) {
  return (
    <Stack direction="row" spacing={0.5} sx={{ alignItems: "center" }} component="span">
      <Box component="code" sx={{ fontFamily: "monospace", bgcolor: "action.hover", px: 0.75, py: 0.25, borderRadius: 1 }}>
        {text}
      </Box>
      <CopyButton text={text} />
    </Stack>
  );
}

function Column({
  id,
  title,
  children,
  links,
}: {
  id: string;
  title: string;
  children: ReactNode;
  links: { label: string; href: string | null; primary?: boolean }[];
}) {
  const shown = links.filter((l): l is { label: string; href: string; primary?: boolean } => l.href !== null);
  return (
    <Card variant="outlined" component="section" id={id} aria-label={title} sx={{ p: 2.5, display: "flex", flexDirection: "column", gap: 1.5 }}>
      <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600 }}>
        {title}
      </Typography>
      <Stack spacing={1} sx={{ flex: 1, "& .MuiTypography-root": { fontSize: 14 } }}>
        {children}
      </Stack>
      {shown.length > 0 && (
        <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", gap: 1 }}>
          {shown.map((l) => (
            <Button key={l.label} href={l.href} target="_blank" rel="noreferrer" variant={l.primary ? "contained" : "outlined"} size="small">
              {l.label}
            </Button>
          ))}
        </Stack>
      )}
    </Card>
  );
}

/** Organization settings › Your own AWS: how to install, update, change or
 * remove Switch in your own AWS account, from a terminal with an AI agent
 * following our guide. Static: no data behind it, no field that asks for a
 * key, and nothing here changes anything. */
export default function SelfDeployPage() {
  return (
    <Stack spacing={3} sx={{ maxWidth: 1200 }}>
      <Box>
        <Typography variant="h5" component="h1">
          Install and update your cluster
        </Typography>
        <Typography sx={{ mt: 1, maxWidth: 760 }}>
          Your cluster runs in your own AWS account. You install and change it from a terminal, with an AI agent (such
          as Claude Code) following our guide. We have no access to it.
        </Typography>
      </Box>
      <Box sx={{ display: "grid", gap: 2, gridTemplateColumns: { xs: "1fr", md: "repeat(3, 1fr)" } }}>
        <Column
          id="install"
          title="Install (first time)"
          links={[
            { label: "Download package", href: SELF_DEPLOY_LINKS.package, primary: true },
            { label: "Read the walkthrough (PDF)", href: SELF_DEPLOY_LINKS.walkthrough },
          ]}
        >
          <Typography sx={{ color: "text.secondary" }}>
            About 1 hour 30 to 1 hour 50, about 20 minutes of your time.
          </Typography>
          <Typography>
            You need: an AWS account you can sign in to, a web address, your company sign-in, the AI models you'll use,
            and a terminal with an AI agent.
          </Typography>
          <Typography component="div">
            <ol style={{ margin: 0, paddingLeft: 20, display: "grid", gap: 8 }}>
              <li>Download the package.</li>
              <li>
                Log in: <Command text={COMMANDS.logIn} />
              </li>
              <li>
                Tell your agent: <Command text={COMMANDS.install} />
              </li>
              <li>Approve the plan and the cost when it asks.</li>
            </ol>
          </Typography>
        </Column>
        <Column id="update" title="Update" links={[{ label: "Release notes", href: SELF_DEPLOY_LINKS.releaseNotes }]}>
          <Typography sx={{ color: "text.secondary" }}>Takes about 15 minutes.</Typography>
          <Typography component="div">
            <ol style={{ margin: 0, paddingLeft: 20, display: "grid", gap: 8 }}>
              <li>Check the release notes for the new version.</li>
              <li>
                Tell your agent: <Command text={COMMANDS.update} />
              </li>
              <li>Approve the change it shows you.</li>
            </ol>
          </Typography>
          <Typography>Cloud devices update as they go quiet.</Typography>
          <Typography component="div">
            Roll back: <Command text={COMMANDS.rollBack} />
          </Typography>
          <Typography component="div">
            Check it afterwards: <Command text={COMMANDS.selfcheck} />
          </Typography>
        </Column>
        <Column id="change" title="Change or remove" links={[{ label: "Open AGENT.md", href: SELF_DEPLOY_LINKS.agentMd }]}>
          <Typography sx={{ color: "text.secondary" }}>Resize, change limits, or remove.</Typography>
          <Typography>Tell your agent what you want. It shows a saved plan first.</Typography>
          <Typography>Removing deletes only what this install made. Your own network and domain stay.</Typography>
        </Column>
      </Box>
      <Card variant="outlined" component="section" id="cost" aria-label="What it costs" sx={{ p: 2.5 }}>
        <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600, mb: 1 }}>
          What it costs
        </Typography>
        {COST_BY_SIZE.length === 0 ? (
          <Typography variant="body2">{COST_COMING}</Typography>
        ) : (
          <>
            <Box
              component="table"
              sx={{ borderCollapse: "collapse", "& th, & td": { textAlign: "left", py: 0.5, pr: 4, fontSize: 14 } }}
            >
              <thead>
                <tr>
                  <th scope="col">Size</th>
                  <th scope="col">For</th>
                  <th scope="col">In your AWS</th>
                </tr>
              </thead>
              <tbody>
                {COST_BY_SIZE.map((row) => (
                  <tr key={row.size}>
                    <th scope="row">{row.size}</th>
                    <td>{row.people}</td>
                    <td>{row.perMonth}</td>
                  </tr>
                ))}
              </tbody>
            </Box>
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 1.5 }}>
              {COST_NOTE}
            </Typography>
          </>
        )}
      </Card>
      <Typography variant="caption" sx={{ color: "text.secondary" }}>
        Commands are shown exactly as in the walkthrough, with a copy button each. Nothing on this page asks for a key
        or a password.
      </Typography>
    </Stack>
  );
}
