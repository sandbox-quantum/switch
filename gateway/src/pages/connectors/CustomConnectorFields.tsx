import { PencilLine } from "lucide-react";
import { Box, Chip, Radio, RadioGroup, Stack, TextField, Typography } from "@mui/material";
import { type CustomAudience, type CustomLinks, type CustomTool, linkValid } from "./customConnectors";

/** A tool list as chips, the ones that change data marked. */
export function ToolChips({ tools }: { tools: CustomTool[] }) {
  return (
    <Stack direction="row" spacing={0.75} useFlexGap sx={{ flexWrap: "wrap" }} aria-label="Tools">
      {tools.map((tool) => (
        <Chip
          key={tool.name}
          size="small"
          variant="outlined"
          color={tool.changesData ? "warning" : "default"}
          icon={tool.changesData ? <PencilLine size={12} /> : undefined}
          title={tool.changesData ? "Changes data" : undefined}
          label={tool.name}
          sx={{ fontFamily: "monospace" }}
        />
      ))}
    </Stack>
  );
}

/** What a tool list says about the tools that change data. */
export function changesDataNote(tools: CustomTool[]): string | null {
  const writes = tools.filter((tool) => tool.changesData).length;
  if (writes === 0) return null;
  return writes === 1 ? "1 tool changes data." : `${writes} tools change data.`;
}

export const LINK_LABEL: Record<keyof CustomLinks, string> = {
  documentation: "Documentation",
  support: "Support",
  privacy: "Privacy policy",
};

export function linksValid(links: CustomLinks): boolean {
  return Object.values(links).every(linkValid);
}

/** The connector's own pages, each optional and https only. */
export function LinkFields({ links, onChange }: { links: CustomLinks; onChange: (links: CustomLinks) => void }) {
  return (
    <Stack spacing={1.5}>
      {(Object.keys(LINK_LABEL) as (keyof CustomLinks)[]).map((field) => {
        const bad = !linkValid(links[field]);
        return (
          <TextField
            key={field}
            label={LINK_LABEL[field]}
            fullWidth
            autoComplete="off"
            placeholder="https://"
            value={links[field]}
            error={bad}
            helperText={bad ? "Use an https:// address." : undefined}
            onChange={(event) => onChange({ ...links, [field]: event.target.value })}
          />
        );
      })}
    </Stack>
  );
}

/** Who can use the connector. Only a workspace admin may share it with everyone. */
export function AudienceChoice({
  admin,
  workspaceName,
  value,
  onChange,
}: {
  admin: boolean;
  workspaceName: string;
  value: CustomAudience;
  onChange: (audience: CustomAudience) => void;
}) {
  const options: { value: CustomAudience; label: string; description: string }[] = [
    { value: "me", label: "Only me", description: "For the agents you choose." },
    ...(admin
      ? [{ value: "workspace" as const, label: `Everyone in ${workspaceName}`, description: "Anyone here can connect it." }]
      : []),
  ];
  return (
    <Stack spacing={1} component="section" aria-label="Who can use it">
      <Typography variant="subtitle2" component="h3">
        Who can use it
      </Typography>
      <RadioGroup aria-label="Who can use it" value={value} onChange={(event) => onChange(event.target.value as CustomAudience)}>
        <Stack direction="row" spacing={1} sx={{ width: "100%" }}>
          {options.map((option) => {
            const selected = option.value === value;
            return (
              <Box
                key={option.value}
                component="label"
                sx={{
                  flex: 1,
                  display: "flex",
                  gap: 1,
                  alignItems: "flex-start",
                  p: 1.5,
                  borderRadius: "12px",
                  cursor: "pointer",
                  border: "1px solid",
                  borderColor: selected ? "var(--sw-foreground)" : "var(--sw-border)",
                  backgroundColor: selected ? "var(--sw-muted)" : "transparent",
                }}
              >
                <Radio value={option.value} size="small" sx={{ p: 0.25, mt: "1px" }} />
                <Box>
                  <Typography variant="body2" sx={{ fontWeight: 500 }}>
                    {option.label}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    {option.description}
                  </Typography>
                </Box>
              </Box>
            );
          })}
        </Stack>
      </RadioGroup>
      {!admin && (
        <Typography variant="caption" color="text.secondary">
          Only workspace admins can share a connector with everyone.
        </Typography>
      )}
    </Stack>
  );
}
