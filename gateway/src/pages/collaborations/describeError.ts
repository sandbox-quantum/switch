import { ApiError } from "../../data/gatewayCall";

/** The server's sentence where it wrote one for a person, else the fallback with what went wrong. */
export function describeError(error: unknown, fallback: string): string {
  const raw = (error instanceof Error ? error.message : String(error)).trim();
  if (error instanceof ApiError && /^[A-Z].{10,}[.!?]$/.test(raw)) return raw;
  return raw ? `${fallback} (${raw})` : fallback;
}
