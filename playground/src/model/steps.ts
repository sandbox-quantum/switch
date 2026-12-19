import type { ChatActivityItem } from "@switch-console/switch-client/contracts/activity";
import type { RoomItem } from "@switch-console/switch-client/contracts/items";
import type { ToolPresentation } from "@switch-console/switch-client/model/tool-presentation";
import { shortPath } from "@switch-console/switch-client/model/tool-presentation";

/** A file path as the design's own: relative to its page's folder (`designs/<room>/<item>/`, or `designs/<room>/`), else its last parts. */
export function designPath(path: string): string {
  const match = /(?:^|\/)designs\/[^/]+\/(?:[0-9a-f]{32}\/)?(.+)$/.exec(path);
  return match ? match[1] : shortPath(path);
}

/**
 * Anything that looks like a pass, whole or cut short: `v1.` then the
 * encoded payload (`eyJ…`, the start of every pass's JSON), whatever follows.
 */
const PASS = /v1\.eyJ[^\s"']*/g;
const PUBLISH = /\bpublish\.py\b/;
/** A shell command as some agents title the step: the command line itself. */
const COMMAND = /^(?:python3?|node|npm|npx|pnpm|yarn|ls|cat|head|tail|mkdir|cp|mv|rm|cd|echo|bash|sh|git|curl|find|grep|sed|open)\b/;

/** `text` with every pass in it masked. */
export function maskPasses(text: string): string {
  return text.replace(PASS, "•••");
}

/** A command without the absolute paths up to the design's folder, so it reads as the design's. */
function shortCommand(command: string): string {
  return command.replace(/(?:\/[\w.-]+)+\/designs\/[^/\s]+\/?/g, "").replace(/\s+/g, " ").trim();
}

/**
 * A step as a person reads it in the design room: paths relative to the
 * design, the publish script as "Published version N" (or "Publishing
 * failed"), the pass steps plainly named, and every pass masked, whatever an
 * agent put in its command and however its host titles the step.
 */
export function stepLabel(
  item: ChatActivityItem,
  presented: ToolPresentation,
  design: RoomItem | null | undefined,
  state: "running" | "done" | "failed" | "declined",
): { verb: string; subject: string | null } {
  const title = maskPasses(item.title);
  const verb = maskPasses(presented.verb);
  const subject = presented.subject === null ? null : maskPasses(presented.subject);
  const command = presented.kind === "shell" ? (subject ?? title) : COMMAND.test(title.trim()) ? title.trim() : null;
  if (command !== null && PUBLISH.test(command)) {
    if (state === "running") return { verb: "Publishing a new version", subject: null };
    if (state !== "done") return { verb: "Publishing failed", subject: null };
    const published =
      design && design.revision > 0 && Math.abs(Date.parse(design.updatedAt) - Date.parse(item.updatedAt)) < 60_000;
    return { verb: published ? `Published version ${design.revision}` : "Published a new version", subject: null };
  }
  if (presented.kind === "switch" && /get_item_pass/.test(item.title))
    return { verb: state === "running" ? "Getting a pass for the design" : "Got a pass for the design", subject: null };
  if (subject && /(?:^|\/)\.publish-pass$/.test(subject))
    return { verb: state === "running" ? "Preparing to publish" : "Prepared to publish", subject: null };
  if (presented.kind === "read" || presented.kind === "edit") return { verb, subject: subject ? designPath(subject) : null };
  if (command !== null) return { verb: state === "running" ? "Running" : "Ran", subject: shortCommand(command) };
  return { verb, subject };
}
