import { Box, Button, Chip, IconButton, Paper, Stack, TextField, Typography } from "@mui/material";
import { BuddyMark } from "@switch-console/chat-ui/components/buddy-mark";
import { useOptionalChatHost } from "@switch-console/chat-ui/host";
import { Send, X } from "lucide-react";
import { useEffect, useState } from "react";
import { useLocation } from "react-router";
import { WEB_SERVER_ID } from "../pages/chats/webServer";

/** Route-aware starter prompts so users can customize workflows in plain English
 *  without hunting through settings or YAML. */
export function suggestionsForRoute(pathname: string): string[] {
  if (pathname.startsWith("/templates")) {
    return [
      "Set up PR Review Express for my GitHub repo",
      "Add billing/ to protected paths for PR triage",
      "Make my PR review agent strictly Read-only",
    ];
  }
  if (pathname.startsWith("/connectors")) {
    return [
      "Which connectors do I need for PR reviews?",
      "Explain Read vs Write vs Destructive permissions",
      "Check which agents can currently access GitHub",
    ];
  }
  if (pathname.startsWith("/rooms")) {
    return [
      "Add a GitHub PR auto-trigger to this room",
      "Set up a daily PR Queue summary in this room",
      "Tighten review rules to max 5 findings with no nitpicks",
    ];
  }
  return [
    "Set up PR Review Express for my team",
    "Create a specialist agent for my workflow",
    "Help me connect GitHub safely",
  ];
}

/** Routes where Switch Buddy is already full-screen or onboarding is in flight. */
export function shouldHideFloatingBuddy(pathname: string): boolean {
  return pathname.startsWith("/chats") || pathname.startsWith("/get-started");
}

/** Persistent bottom-right Switch Buddy launcher + docked quick-prompt drawer.
 *  Renders only when the signed-in person has a live switch-buddy in this
 *  workspace (`host.useAskBuddy()`). */
export default function FloatingSwitchBuddy() {
  const { pathname } = useLocation();
  const chatHost = useOptionalChatHost();
  const askBuddy = chatHost?.useAskBuddy(WEB_SERVER_ID) ?? null;
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState("");

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  if (askBuddy === null || shouldHideFloatingBuddy(pathname)) {
    return null;
  }

  const suggestions = suggestionsForRoute(pathname);

  const send = (text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return;
    const contextual = pathname === "/" ? trimmed : `${trimmed}\n\n(Asked from ${pathname})`;
    setDraft("");
    setOpen(false);
    askBuddy(contextual);
  };

  return (
    <>
      {open && (
        <Paper
          role="dialog"
          aria-label="Ask Switch Buddy"
          elevation={8}
          sx={{
            position: "fixed",
            right: 24,
            bottom: 84,
            width: 360,
            maxWidth: "calc(100vw - 32px)",
            borderRadius: "14px",
            border: 1,
            borderColor: "divider",
            overflow: "hidden",
            zIndex: 1200,
          }}
        >
          <Stack
            direction="row"
            sx={{
              alignItems: "center",
              justifyContent: "space-between",
              px: 2,
              py: 1.5,
              borderBottom: 1,
              borderColor: "divider",
              backgroundColor: "action.hover",
            }}
          >
            <Stack direction="row" spacing={1.25} sx={{ alignItems: "center" }}>
              <BuddyMark size={24} />
              <Box>
                <Typography variant="subtitle2" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
                  Switch Buddy
                </Typography>
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  Modify workflows or rules in plain English
                </Typography>
              </Box>
            </Stack>
            <IconButton size="small" aria-label="Close Switch Buddy" onClick={() => setOpen(false)}>
              <X size={16} />
            </IconButton>
          </Stack>

          <Stack spacing={1.5} sx={{ p: 2 }}>
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              Tell me what you want to set up or change—no need to edit YAML or hunt through settings.
            </Typography>
            <Stack direction="row" spacing={0.75} sx={{ flexWrap: "wrap", gap: 0.75 }}>
              {suggestions.map((prompt) => (
                <Chip
                  key={prompt}
                  label={prompt}
                  size="small"
                  variant="outlined"
                  onClick={() => send(prompt)}
                  sx={{ cursor: "pointer", height: "auto", "& .MuiChip-label": { whiteSpace: "normal", py: 0.5 } }}
                />
              ))}
            </Stack>
            <Stack
              component="form"
              direction="row"
              spacing={1}
              onSubmit={(e) => {
                e.preventDefault();
                send(draft);
              }}
            >
              <TextField
                size="small"
                fullWidth
                placeholder="Ask Buddy to adjust rules or connectors…"
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                slotProps={{ htmlInput: { "aria-label": "Message Switch Buddy" } }}
              />
              <Button
                type="submit"
                variant="contained"
                size="small"
                disabled={!draft.trim()}
                aria-label="Send to Switch Buddy"
                sx={{ minWidth: 40, px: 1.5 }}
              >
                <Send size={15} />
              </Button>
            </Stack>
          </Stack>
        </Paper>
      )}

      <Button
        variant="contained"
        aria-label="Ask Switch Buddy"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
        startIcon={<BuddyMark size={20} />}
        sx={{
          position: "fixed",
          right: 24,
          bottom: 24,
          zIndex: 1200,
          borderRadius: "9999px",
          px: 2.25,
          py: 1.1,
          textTransform: "none",
          fontWeight: 600,
          boxShadow: 6,
        }}
      >
        Ask Switch Buddy
      </Button>
    </>
  );
}
