import { PencilLine } from "lucide-react";
import { Box, Button, Chip, MenuItem, Radio, RadioGroup, Stack, TextField, Typography } from "@mui/material";
import type { CustomConnectorFacts } from "@switch-console/chat-ui/contracts/connectors";
import { useRef, useState } from "react";
import type { CustomTool } from "../../data/api";
import { CATEGORIES, ICON_TYPES, type LinkFields as Links, linkValid, readIconFile } from "./customConnectors";

type CustomAudience = CustomConnectorFacts["audience"];

/** A tool list as chips, the ones that change data marked. */
export function ToolChips({ tools }: { tools: CustomTool[] }) {
  return (
    <Stack direction="row" spacing={0.75} useFlexGap sx={{ flexWrap: "wrap" }} aria-label="Tools">
      {tools.map((tool) => (
        <Chip
          key={tool.name}
          size="small"
          variant="outlined"
          color={tool.changes_data ? "warning" : "default"}
          icon={tool.changes_data ? <PencilLine size={12} /> : undefined}
          title={tool.changes_data ? "Changes data" : tool.description || undefined}
          label={tool.name}
          sx={{ fontFamily: "monospace" }}
        />
      ))}
    </Stack>
  );
}

/** What a tool list says about the tools that change data. */
export function changesDataNote(tools: CustomTool[]): string | null {
  const writes = tools.filter((tool) => tool.changes_data).length;
  if (writes === 0) return null;
  return writes === 1 ? "1 tool changes data." : `${writes} tools change data.`;
}

export const LINK_LABEL: Record<keyof Links, string> = {
  documentation: "Documentation",
  support: "Support",
  privacy: "Privacy policy",
};

export function linksValid(links: Links): boolean {
  return Object.values(links).every(linkValid);
}

/** The connector's own pages, each optional and https only. */
export function LinkFields({ links, onChange }: { links: Links; onChange: (links: Links) => void }) {
  return (
    <Stack spacing={1.5}>
      {(Object.keys(LINK_LABEL) as (keyof Links)[]).map((field) => {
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
    { value: "personal", label: "Only me", description: "For the agents you choose." },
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

/** The category, one of those Switch takes. */
export function CategoryField({ value, onChange }: { value: string; onChange: (category: string) => void }) {
  return (
    <TextField select label="Category" required fullWidth value={value} onChange={(event) => onChange(event.target.value)}>
      {CATEGORIES.map((category) => (
        <MenuItem key={category} value={category}>
          {category}
        </MenuItem>
      ))}
    </TextField>
  );
}

/**
 * Changing the icon: an image the person uploads (read here, never sent
 * anywhere but Switch), the server's own as Switch fetches it, or none, which
 * draws a plug. `siteIcon` resolves null where the server has none.
 */
export function IconControls({
  hasIcon,
  siteIcon,
  onIcon,
}: {
  hasIcon: boolean;
  /** Null while there is no address to fetch it from. */
  siteIcon: (() => Promise<string | null>) | null;
  onIcon: (iconDataUrl: string | null) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [fetching, setFetching] = useState(false);

  const upload = async (file: File | undefined) => {
    if (!file) return;
    setError(null);
    try {
      onIcon(await readIconFile(file));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const fetchSiteIcon = async () => {
    if (!siteIcon) return;
    setError(null);
    setFetching(true);
    try {
      const found = await siteIcon();
      if (found) onIcon(found);
      else setError("Switch found no icon on that server. Upload one instead.");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setFetching(false);
    }
  };

  return (
    <Stack spacing={0.5}>
      <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap" }}>
        <Button size="small" variant="outlined" onClick={() => input.current?.click()}>
          Upload icon
        </Button>
        <Button size="small" disabled={!siteIcon || fetching} onClick={() => void fetchSiteIcon()}>
          Use site icon
        </Button>
        {hasIcon && (
          <Button
            size="small"
            onClick={() => {
              setError(null);
              onIcon(null);
            }}
          >
            No icon
          </Button>
        )}
      </Stack>
      <input
        ref={input}
        type="file"
        hidden
        accept={ICON_TYPES.join(",")}
        onChange={(event) => {
          void upload(event.target.files?.[0]);
          event.target.value = "";
        }}
      />
      {error ? (
        <Typography variant="caption" color="error" role="alert">
          {error}
        </Typography>
      ) : (
        <Typography variant="caption" color="text.secondary">
          PNG, JPEG, WebP, ICO or GIF, up to 64 KB.
        </Typography>
      )}
    </Stack>
  );
}
