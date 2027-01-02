import { Box, ButtonBase, type ButtonBaseProps, type SxProps, type Theme } from "@mui/material";
import type { ElementType, ReactNode } from "react";

/** The colours the Apps pages share, beyond the theme's. */
export const INK = "#101214";
export const INK_2 = "#4a5257";
export const INK_3 = "#7b858a";
export const LINE = "#e6e3dd";
export const LINE_2 = "#d5d1c9";
export const WASH = "#f5f3ee";
const LIVE = "#1f8a4c";
const LIVE_BG = "#dff3e3";
const DRAFT = "#8a6412";
const DRAFT_BG = "#f8ecc6";
const NEED = "#a2431a";
const NEED_BG = "#fde3d6";
const DANGER = "#b3261e";
const BETA = "#7a5209";
const BETA_BG = "#fef3c7";
const OFFICIAL = "#1d4ed8";
const OFFICIAL_BG = "#dbeafe";

export type ChipTone = "live" | "draft" | "need" | "plain" | "beta" | "official";

const CHIP_TONES: Record<ChipTone, { color: string; background: string }> = {
  live: { color: LIVE, background: LIVE_BG },
  draft: { color: DRAFT, background: DRAFT_BG },
  need: { color: NEED, background: NEED_BG },
  plain: { color: INK_2, background: WASH },
  beta: { color: BETA, background: BETA_BG },
  official: { color: OFFICIAL, background: OFFICIAL_BG },
};

/** A small pill saying a state, with a dot in its own colour. */
export function StateChip({
  tone,
  children,
  onArt,
  small,
}: {
  tone: ChipTone;
  children: ReactNode;
  /** It sits on an app's picture, so its background is a translucent white. */
  onArt?: boolean;
  /** The smaller pill a tab carries. */
  small?: boolean;
}) {
  const { color, background } = CHIP_TONES[tone];
  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: "6px",
        fontSize: small ? 12 : 12.5,
        fontWeight: 500,
        lineHeight: 1.45,
        padding: small ? "1px 7px" : "2px 9px",
        borderRadius: 999,
        whiteSpace: "nowrap",
        color,
        bgcolor: onArt ? "rgba(255,255,255,.8)" : background,
      }}
    >
      {!small && <Box component="i" sx={{ width: 6, height: 6, borderRadius: "50%", bgcolor: "currentColor" }} />}
      {children}
    </Box>
  );
}

export type ButtonTone = "plain" | "primary" | "ghost" | "danger";

const BUTTON_TONES: Record<ButtonTone, SxProps<Theme>> = {
  plain: { bgcolor: "#fff", borderColor: LINE_2, color: INK, "&:hover": { borderColor: "#b9b4aa" } },
  primary: { bgcolor: INK, borderColor: INK, color: "#fff", "&:hover": { bgcolor: "#2a2e31" } },
  ghost: { bgcolor: "transparent", borderColor: "transparent", color: INK, "&:hover": { bgcolor: WASH } },
  danger: { bgcolor: "#fff", borderColor: "#e7b9b5", color: DANGER, "&:hover": { borderColor: DANGER } },
};

/** The Apps pages' button: a bordered pill of text, with an icon before it where one is given. */
export function AppButton<C extends ElementType = "button">({
  tone = "plain",
  small,
  icon,
  children,
  sx,
  ...rest
}: {
  tone?: ButtonTone;
  small?: boolean;
  icon?: ReactNode;
  children: ReactNode;
} & ButtonBaseProps<C, { component?: C }>) {
  return (
    <ButtonBase
      {...rest}
      sx={[
        {
          display: "inline-flex",
          alignItems: "center",
          gap: "7px",
          padding: small ? "6px 11px" : "9px 16px",
          borderRadius: small ? "9px" : "11px",
          border: "1px solid",
          fontFamily: "inherit",
          fontWeight: 500,
          fontSize: small ? 13.5 : 14.5,
          lineHeight: 1.45,
          whiteSpace: "nowrap",
          flexShrink: 0,
          "& svg": { width: 16, height: 16 },
          "&.Mui-disabled": { opacity: 0.45 },
        },
        BUTTON_TONES[tone],
        ...(Array.isArray(sx) ? sx : [sx]),
      ]}
    >
      {icon}
      {children}
    </ButtonBase>
  );
}

/** A notice across the top of a tab: something to do (draft) or something done (ok). */
export function Banner({
  tone,
  title,
  children,
  actions,
  maxWidth = 980,
}: {
  tone: "draft" | "ok";
  title: ReactNode;
  children: ReactNode;
  actions?: ReactNode;
  maxWidth?: number;
}) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 2,
        flexWrap: "wrap",
        padding: "16px 18px",
        borderRadius: "16px",
        mb: "22px",
        maxWidth,
        bgcolor: tone === "ok" ? LIVE_BG : DRAFT_BG,
        color: tone === "ok" ? "#17603a" : "#5c4208",
      }}
    >
      <Box sx={{ flex: 1, minWidth: 240 }}>
        <Box component="b" sx={{ display: "block", fontWeight: 600 }}>
          {title}
        </Box>
        <Box component="span" sx={{ fontSize: 14 }}>
          {children}
        </Box>
      </Box>
      {actions}
    </Box>
  );
}

/** A section's heading inside a tab, with a chip after it where one is given. */
export function SectionTitle({ children, sx }: { children: ReactNode; sx?: SxProps<Theme> }) {
  return (
    <Box
      component="h2"
      sx={[
        {
          display: "flex",
          alignItems: "center",
          gap: "10px",
          m: 0,
          fontSize: 20,
          fontWeight: 600,
          letterSpacing: "-.01em",
          color: INK,
        },
        ...(Array.isArray(sx) ? sx : [sx]),
      ]}
    >
      {children}
    </Box>
  );
}

/** The page's own title: the large, light heading the Apps pages open with. */
export function PageTitle({ children, size = 44 }: { children: ReactNode; size?: number }) {
  return (
    <Box
      component="h1"
      sx={{
        m: 0,
        fontSize: size,
        lineHeight: 1.05,
        fontWeight: 500,
        letterSpacing: "-.02em",
        color: INK,
        overflowWrap: "anywhere",
      }}
    >
      {children}
    </Box>
  );
}

/** A label over a form field, as the Apps forms write them. */
export const FIELD_LABEL_SX = { display: "block", fontSize: 13.5, fontWeight: 500, mb: "6px", color: INK } as const;
export const FIELD_HINT_SX = { fontSize: 13, color: INK_3, mt: "5px" } as const;
/** A text input, a textarea or a select of an Apps form. */
export const FIELD_INPUT_SX = {
  width: "100%",
  padding: "10px 12px",
  border: `1px solid ${LINE_2}`,
  borderRadius: "11px",
  font: "inherit",
  fontSize: 15,
  bgcolor: "#fff",
  color: INK,
  "&:focus": { outline: "2px solid #1596d6", outlineOffset: "1px", borderColor: "transparent" },
  "&:disabled": { opacity: 0.6 },
} as const;

export const PAGE_SX = { fontSize: 15, lineHeight: 1.45, color: INK } as const;
