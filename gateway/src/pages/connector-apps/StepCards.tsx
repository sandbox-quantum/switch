import { Check } from "lucide-react";
import { Box, Stack, Typography } from "@mui/material";
import type { ReactNode } from "react";

/**
 * Where a step stands: done, the one to do now, one still to do, or one that
 * waits on the steps before it (drawn faded).
 */
export type StepState = "done" | "current" | "todo" | "later";

/** One numbered step, in a card of its own, with what is done in it inside. */
export function StepCard({
  number,
  title,
  state,
  tag,
  children,
}: {
  number: number;
  /** A short name for the step; a step that is one sentence has none. */
  title: string | null;
  state: StepState;
  /** A word beside the title, such as where the step is done. */
  tag: string | null;
  children: ReactNode;
}) {
  const current = state === "current";
  const done = state === "done";
  return (
    <Box
      component="li"
      sx={{
        display: "flex",
        gap: 1.5,
        p: 1.75,
        border: "1px solid",
        borderColor: current ? "text.primary" : "var(--sw-border)",
        borderRadius: "12px",
        listStyle: "none",
        opacity: state === "later" ? 0.6 : 1,
      }}
    >
      <Box
        role="img"
        aria-label={done ? "Done" : "To do"}
        sx={{
          flex: "none",
          width: 24,
          height: 24,
          borderRadius: "50%",
          border: "1.5px solid",
          borderColor: current
            ? "text.primary"
            : done
              ? "success.light"
              : "divider",
          bgcolor: current ? "text.primary" : "transparent",
          color: current
            ? "background.paper"
            : done
              ? "success.main"
              : "text.secondary",
          fontSize: 12,
          fontWeight: 600,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        {done ? <Check size={14} aria-hidden="true" /> : number}
      </Box>
      <Stack spacing={0.75} sx={{ flex: 1, minWidth: 0 }}>
        {title !== null && (
          <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
            <Typography variant="body2" sx={{ fontWeight: 600 }}>
              {title}
            </Typography>
            {tag !== null && (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{
                  bgcolor: "action.hover",
                  borderRadius: 1,
                  px: 0.75,
                  lineHeight: 1.6,
                }}
              >
                {tag}
              </Typography>
            )}
          </Stack>
        )}
        {children}
      </Stack>
    </Box>
  );
}

/** The cards of a numbered list of steps. */
export function StepCards({ children }: { children: ReactNode }) {
  return (
    <Stack component="ol" spacing={1.25} sx={{ m: 0, p: 0 }}>
      {children}
    </Stack>
  );
}

/** A thin bar split into the flow's stages, the ones reached filled in, each named under it. */
export function StageBar({
  stages,
  current,
}: {
  stages: string[];
  current: number;
}) {
  return (
    <Box
      role="progressbar"
      aria-label="Setup progress"
      aria-valuemin={1}
      aria-valuemax={stages.length}
      aria-valuenow={current}
      aria-valuetext={`Step ${current} of ${stages.length}: ${stages[current - 1]}`}
      sx={{ display: "flex", gap: 0.75 }}
    >
      {stages.map((stage, index) => (
        <Box key={stage} sx={{ flex: 1, minWidth: 0 }}>
          <Box
            sx={{
              height: 4,
              borderRadius: 2,
              bgcolor: index < current ? "text.primary" : "action.hover",
            }}
          />
          <Typography
            variant="caption"
            noWrap
            sx={{
              display: "block",
              mt: 0.5,
              color: index === current - 1 ? "text.primary" : "text.secondary",
              fontWeight: index === current - 1 ? 500 : 400,
            }}
          >
            {index + 1} · {stage}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}
