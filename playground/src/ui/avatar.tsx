/** People are round, agents squared with a yellow spark, so the two are never confused. */

const PALETTE = ["#2447E6", "#0E7C66", "#8A3FD1", "#B4530F", "#C8352B", "#0F6A8F", "#5B6B00", "#9C2C6E"];

function hash(seed: string): number {
  let value = 0;
  for (const char of seed) value = (value * 31 + char.charCodeAt(0)) | 0;
  return Math.abs(value);
}

export function colourOf(seed: string): string {
  return PALETTE[hash(seed) % PALETTE.length];
}

export function initials(name: string): string {
  const words = name.replace(/[-_.@]+/g, " ").trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "?";
  if (words.length === 1) return words[0][0].toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}

export function Avatar({
  name,
  seed,
  agent,
  iconUrl,
  size,
  title,
}: {
  name: string;
  seed: string;
  agent: boolean;
  iconUrl?: string | null;
  size?: "sm" | "lg";
  title?: string;
}) {
  const className = ["av", agent ? "agent" : "", size ?? ""].filter(Boolean).join(" ");
  return (
    <span className={className} style={{ background: iconUrl ? "var(--panel-2)" : colourOf(seed) }} title={title ?? name} aria-hidden="true">
      {iconUrl ? <img src={iconUrl} alt="" referrerPolicy="no-referrer" /> : initials(name)}
    </span>
  );
}
