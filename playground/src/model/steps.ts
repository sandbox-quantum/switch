import type { ChatActivityItem } from "@switch-console/switch-client/contracts/activity";
import type { RoomItem } from "@switch-console/switch-client/contracts/items";
import type { ToolPresentation } from "@switch-console/switch-client/model/tool-presentation";
import { shortPath } from "@switch-console/switch-client/model/tool-presentation";

/** A file path as the design's own: relative to its folder (`designs/<room>/`), else its last parts. */
export function designPath(path: string): string {
  const match = /(?:^|\/)designs\/[^/]+\/(.+)$/.exec(path);
  return match ? match[1] : shortPath(path);
}

const PASS = /v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}/g;
const PUBLISH = /\bpublish\.py\b/;

/**
 * A step as a person reads it in the design room: paths relative to the
 * design, the publish script as "Published version N", the pass-writing
 * step plainly named, and anything that looks like a pass masked, whatever
 * an agent put in its command.
 */
export function stepLabel(
  item: ChatActivityItem,
  presented: ToolPresentation,
  design: RoomItem | null | undefined,
  running: boolean,
): { verb: string; subject: string | null } {
  const subject = presented.subject?.replace(PASS, "•••") ?? null;
  if (presented.kind === "shell" && subject && PUBLISH.test(subject)) {
    if (running) return { verb: "Publishing a new version", subject: null };
    const published =
      design &&
      design.revision > 0 &&
      Math.abs(Date.parse(design.updatedAt) - Date.parse(item.updatedAt)) < 60_000;
    return { verb: published ? `Published version ${design.revision}` : "Published a new version", subject: null };
  }
  if (presented.kind === "switch" && /get_item_pass/.test(item.title))
    return { verb: running ? "Getting a pass for the design" : "Got a pass for the design", subject: null };
  if (subject && /(?:^|\/)\.publish-pass$/.test(subject)) return { verb: running ? "Preparing to publish" : "Prepared to publish", subject: null };
  if (presented.kind === "read" || presented.kind === "edit") return { verb: presented.verb, subject: subject ? designPath(subject) : null };
  if (presented.kind === "shell" && subject) return { verb: presented.verb, subject: subject.replace(/(?:\/[\w.-]+)+\/designs\/[^/\s]+\//g, "") };
  return { verb: presented.verb, subject };
}
