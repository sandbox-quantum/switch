import type { TemplateSummary } from "@switch-console/switch-client/contracts/templates";
import { templateLibrary } from "../../data/clients";
import type { TemplateDraft } from "../resources/CreateTemplateDialog";
import { copyName } from "./templateRows";

/** The form "Duplicate as my own" opens on: the template's document as
 * stored, under a copy name `viewerId` does not already use. */
export async function duplicateDraft(template: TemplateSummary, viewerId: string): Promise<TemplateDraft> {
  const [content, mine] = await Promise.all([
    templateLibrary.content(template.id),
    templateLibrary.list({ owner_id: viewerId }),
  ]);
  return {
    name: copyName(template.name, new Set(mine.map((t) => t.name))),
    description: template.description,
    kind: template.kind,
    use_case: template.use_case,
    // Private until its new owner says otherwise: the platform operator may
    // be copying a template only its owner could see.
    access: "private",
    content,
  };
}
