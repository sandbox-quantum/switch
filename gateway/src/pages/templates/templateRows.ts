import type { TemplateSummary, TemplateUseCase } from "@switch-console/switch-client/contracts/templates";

/** The longest name the server stores (`TEMPLATE_NAME_MAX`). */
export const TEMPLATE_NAME_MAX = 200;

/** What the catalogue calls an owner who has left the workspace. */
export const FORMER_MEMBER = "Former member";

/** An owner who has left the workspace, in a sentence: "Carol, a former
 * member", or "a former member" when the server has no name for them. */
export function formerMember(name: string | null): string {
  return name === null ? "a former member" : `${name}, a former member`;
}

/** Whether a template's owner has left the workspace, and with it the
 * standing to change it. */
export function ownerHasLeft(template: TemplateSummary): boolean {
  return template.owner_id !== null && (!template.owner_in_workspace || template.owner_name === null);
}

/** The server's list of use cases, in the order a picker offers them. */
export const USE_CASES: readonly { value: TemplateUseCase; label: string }[] = [
  { value: "engineering", label: "Engineering" },
  { value: "product", label: "Product" },
  { value: "support", label: "Support" },
  { value: "research", label: "Research" },
  { value: "ops", label: "Operations" },
  { value: "personal", label: "Personal" },
  { value: "sales", label: "Sales" },
  { value: "marketing", label: "Marketing" },
];

export function useCaseLabel(useCase: TemplateUseCase): string {
  return USE_CASES.find((u) => u.value === useCase)?.label ?? useCase;
}

export function ownerLabel(template: TemplateSummary): string {
  if (!ownerHasLeft(template)) return template.owner_name ?? FORMER_MEMBER;
  return template.owner_name === null ? FORMER_MEMBER : `${template.owner_name} (former member)`;
}

const plural = (n: number, noun: string) => `${n} ${n === 1 ? noun : `${noun}s`}`;

/** "3 agents · 1 room": what the template creates. A part that is zero is
 * left out, since a room template that only invites agents already there
 * creates none, and "0 agents" would read as a room nobody works in. Null
 * when the server could not read the document, or it creates neither. */
export function createsLine(template: TemplateSummary): string | null {
  if (template.agent_count === null || template.room_count === null) return null;
  const parts = [
    template.agent_count > 0 ? plural(template.agent_count, "agent") : null,
    template.room_count > 0 ? plural(template.room_count, "room") : null,
  ].filter((part): part is string => part !== null);
  return parts.length > 0 ? parts.join(" · ") : null;
}

/** Why the viewer may not change or delete someone else's template, beside
 * the greyed item. A former member can do neither, so only the platform
 * operator can. */
function ownedElsewhere(template: TemplateSummary, verb: "change" | "delete"): string {
  if (ownerHasLeft(template)) {
    return `“${template.name}” belongs to ${formerMember(template.owner_name)}. Only the platform operator can ${verb} it.`;
  }
  return `“${template.name}” belongs to ${template.owner_name}. Only they can ${verb} it.`;
}

export const OFFICIAL_EDIT_REASON = "Maintained by Switch. Duplicate it to make your own version.";

export type TemplateAction = "edit" | "duplicate" | "delete";

/** One item of a template's "…" menu, with why it is greyed when it is. */
export interface TemplateMenuItem {
  action: TemplateAction;
  disabledReason: string | null;
}

/** A template's "…" menu, from what the server says the viewer may do.
 * Duplicate is everyone's; Edit follows `can_edit` and Delete `can_manage`.
 * A template that comes with Switch is changed by nobody, and removing one
 * from the workspace is done from its page, so it has no Delete here. Using
 * a template leads the card's menu, ahead of these. */
export function templateMenu(template: TemplateSummary): TemplateMenuItem[] {
  const duplicate: TemplateMenuItem = { action: "duplicate", disabledReason: null };
  if (template.official) {
    return [{ action: "edit", disabledReason: OFFICIAL_EDIT_REASON }, duplicate];
  }
  return [
    { action: "edit", disabledReason: template.can_edit ? null : ownedElsewhere(template, "change") },
    duplicate,
    { action: "delete", disabledReason: template.can_manage ? null : ownedElsewhere(template, "delete") },
  ];
}

/** The name a copy is saved under: "X (copy)", or "X (copy 2)" and on, the
 * first the viewer does not already use (names are unique per owner), cut
 * so the suffix still fits the server's limit. */
export function copyName(name: string, taken: ReadonlySet<string>): string {
  for (let n = 1; ; n++) {
    const suffix = n === 1 ? " (copy)" : ` (copy ${n})`;
    const candidate = `${name.slice(0, TEMPLATE_NAME_MAX - suffix.length).trimEnd()}${suffix}`;
    if (!taken.has(candidate)) return candidate;
  }
}

/** A Switch Console link to `page`, in the workspace the dashboard is
 * showing, on the Switch the dashboard belongs to. An older Console ignores
 * `workspace` and opens the page in whichever workspace it is on. */
function consoleLink(page: string, workspaceId: string, origin: string, extra: Record<string, string>): string {
  const query = new URLSearchParams({ server: origin, workspace: workspaceId, ...extra });
  return `switchdash://open/${page}?${query.toString()}`;
}

/** The link that opens a template's Use form. An older Console ignores
 * `use` and opens the template's page. */
export function consoleRunLink(templateId: string, workspaceId: string, origin: string): string {
  return consoleLink(`template/${encodeURIComponent(templateId)}`, workspaceId, origin, { use: "1" });
}

/** The link that opens a chat with the person's own agent, switch-buddy. */
export function consoleBuddyLink(workspaceId: string, origin: string): string {
  return consoleLink("buddy", workspaceId, origin, {});
}
