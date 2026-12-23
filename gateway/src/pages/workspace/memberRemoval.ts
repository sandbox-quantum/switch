import type {
  Member,
  MemberRemovalResult,
  RemovalHeir,
} from "@switch-console/switch-client/contracts/workspace";

/** What removing someone from a workspace, or leaving it, does to what they
 * own there, worded once for every page that removes members. */

type HandedOver = MemberRemovalResult["handed_over"];

const HANDED_OVER_LABELS: Record<keyof HandedOver, [string, string]> = {
  room: ["room", "rooms"],
  package: ["package", "packages"],
  reference: ["reference", "references"],
  reference_type: ["reference type", "reference types"],
  document: ["library document", "library documents"],
  template: ["template", "templates"],
};

function heirLabel(heir: RemovalHeir, selfId: string): string {
  return heir.user_id === selfId ? "you" : `${heir.name} (${heir.email})`;
}

export function handedOverSummary(handed: HandedOver): string {
  return (Object.keys(HANDED_OVER_LABELS) as (keyof HandedOver)[])
    .filter((kind) => (handed[kind] ?? 0) > 0)
    .map((kind) => {
      const count = handed[kind] ?? 0;
      const [one, many] = HANDED_OVER_LABELS[kind];
      return `${count} ${count === 1 ? one : many}`;
    })
    .join(", ");
}

/** What the removal moved, and to whom, as the server reports it. */
export function removalNotice(
  member: Pick<Member, "user_id" | "name">,
  result: MemberRemovalResult,
  selfId: string,
  /** The workspace by name, where the page is not that workspace's own. */
  workspaceName: string | null,
): string {
  const leaving = member.user_id === selfId;
  const done =
    workspaceName === null
      ? leaving
        ? "You left the workspace."
        : `Removed ${member.name}.`
      : leaving
        ? `You left ${workspaceName}.`
        : `Removed ${member.name} from ${workspaceName}.`;
  const owner = leaving ? "you" : "they";
  const summary = handedOverSummary(result.handed_over);
  if (result.handed_over_to && summary) {
    return `${done} What the workspace could see of ${leaving ? "yours" : "theirs"} passed to ${heirLabel(result.handed_over_to, selfId)}: ${summary}.`;
  }
  return `${done} Nothing ${owner} owned there changed hands.`;
}

/** What the removal will do, before it is confirmed: `heir` is who the server
 * would hand what the workspace can see to now, or null when the workspace
 * has no other admin. What was kept private does not go to `heir`: a private
 * room passes to someone already in it (a room admin first) regardless of
 * whether the workspace has a heir, and stays as it is otherwise; a private
 * library item always stays as it is. */
export function removalDescription(
  member: Pick<Member, "user_id" | "name">,
  heir: RemovalHeir | null,
  selfId: string,
  /** The workspace by name, where the page is not that workspace's own. */
  workspaceName: string | null,
): string {
  const leaving = member.user_id === selfId;
  const where = workspaceName ?? "this workspace";
  const place = workspaceName === null ? "here" : "there";
  const lose = leaving
    ? `You will lose access to ${where}, along with your API keys and connector sign-ins ${place}.`
    : `${member.name} will lose access to ${where}, along with their API keys and connector sign-ins ${place}.`;
  const owned = leaving ? "you own" : "they own";
  const stays = leaving ? "yours" : "theirs";
  const privateRoom = "a private room someone else is in passes to one of them, a room admin first";
  if (heir === null) {
    return `${lose} The workspace has no other admin, so what ${owned} here stays ${stays}, except that ${privateRoom}.`;
  }
  return (
    `${lose} What ${owned} here that the workspace can see (open rooms, and references, documents, ` +
    `packages, reference types and templates anyone can read) passes to ${heirLabel(heir, selfId)}; ` +
    `${privateRoom}. Anything else private stays ${stays}, and chats stay as they are.`
  );
}
