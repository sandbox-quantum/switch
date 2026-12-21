import "@switch-console/chat-ui/theme.css";
import { AskBuddyMenuItem } from "@switch-console/chat-ui/components/ask-buddy-button";
import { BuddyMark } from "@switch-console/chat-ui/components/buddy-mark";
import { ServerPage } from "@switch-console/chat-ui/components/server-page";
import { useOptionalChatHost } from "@switch-console/chat-ui/host";
import { NEW_TEMPLATE_MESSAGE } from "@switch-console/chat-ui/model/ask-buddy-messages";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { TemplateCard } from "@switch-console/chat-ui/components/template-card";
import {
  CreateTemplateMenu,
  TemplateFilters,
  TemplateResults,
  TemplateScopeTabs,
} from "@switch-console/chat-ui/components/template-catalogue";
import {
  type TemplateKind,
  type TemplateScope,
  matchesFilter,
  scopeCounts,
  toggleKind,
} from "@switch-console/chat-ui/model/template-filters";
import { Alert, AlertAction, AlertDescription } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { DropdownMenuItem, DropdownMenuSeparator } from "@switch-console/chat-ui/primitives/dropdown-menu";
import { SearchInput } from "@switch-console/chat-ui/primitives/search-input";
import { Code, Copy, Pencil, Play, Trash2, X } from "lucide-react";
import { type ReactNode, useState } from "react";
import { useNavigate } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useAuth } from "../../data/AuthContext";
import type { TemplateSummary } from "@switch-console/switch-client/contracts/templates";
import { templateLibrary } from "../../data/clients";
import { AGENT_MANAGEMENT } from "../../data/featureFlags";
import { useTemplates } from "../../data/hooks";
import { WEB_SERVER_ID } from "../chats/webServer";
import CreateTemplateDialog, { type TemplateDraft } from "../resources/CreateTemplateDialog";
import { duplicateDraft } from "./duplicate";
import OpenInConsoleDialog from "./OpenInConsoleDialog";
import TemplateRunDialog from "./TemplateRunDialog";
import {
  type TemplateAction,
  consoleBuddyLink,
  ownerLabel,
  templateMenu,
} from "./templateRows";

/** A way to create a template, as the Create template menu offers it. */
function CreateWayItem({
  icon,
  label,
  detail,
  onClick,
}: {
  icon: ReactNode;
  label: string;
  detail: string;
  onClick: () => void;
}) {
  return (
    <DropdownMenuItem onClick={onClick}>
      {icon}
      <span className="flex flex-col">
        {label}
        <span className="text-xs text-foreground-muted">{detail}</span>
      </span>
    </DropdownMenuItem>
  );
}

const ACTION_LABELS: Record<TemplateAction, { label: string; icon: ReactNode }> = {
  edit: { label: "Edit template", icon: <Pencil className="size-4" /> },
  duplicate: { label: "Duplicate as my own", icon: <Copy className="size-4" /> },
  delete: { label: "Delete template…", icon: <Trash2 className="size-4" /> },
};

/** The page's open dialog, one at a time. */
type Dialog =
  | { kind: "create"; draft: TemplateDraft | null }
  | { kind: "buddyInConsole" }
  | { kind: "use"; template: TemplateSummary }
  | { kind: "delete"; template: TemplateSummary };

/** A template as the shared catalogue reads it. */
function catalogued(template: TemplateSummary) {
  return {
    name: template.name,
    kind: template.kind,
    official: template.official,
    ownerId: template.owner_id,
    creator: ownerLabel(template),
    description: template.description,
  };
}

/** A menu item, greyed with why when `disabledReason` says so. */
function MenuAction({
  icon,
  label,
  disabledReason,
  destructive,
  onClick,
}: {
  icon: ReactNode;
  label: string;
  disabledReason: string | null;
  destructive: boolean;
  onClick: () => void;
}) {
  return (
    <DropdownMenuItem
      variant={destructive ? "destructive" : "default"}
      disabled={disabledReason !== null}
      onClick={onClick}
    >
      {icon}
      <span className="flex flex-col">
        {label}
        {disabledReason && <span className="text-xs text-foreground-muted">{disabledReason}</span>}
      </span>
    </DropdownMenuItem>
  );
}

/**
 * Templates, as Switch Console shows them: tabs pick whose, a search and the
 * kind chips narrow the cards, and every tab says how many it holds. A card
 * opens its template; its menu uses, edits, duplicates or deletes it, as the
 * server says the viewer may.
 */
export default function TemplatesPage() {
  const navigate = useNavigate();
  const { user, session, capabilities } = useAuth();
  const workspace = session?.tenant ?? null;
  const { data, loading, error, refetch } = useTemplates();
  const [scope, setScope] = useState<TemplateScope>("all");
  const [kinds, setKinds] = useState<readonly TemplateKind[]>([]);
  const [query, setQuery] = useState("");
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [copyError, setCopyError] = useState<string | null>(null);

  const meId = user?.id ?? null;
  // A template nobody may run here (switch-buddy, which Console sets up) is not listed.
  const templates = (data ?? []).filter((t) => t.run_blocked_reason === null);
  const counts = scopeCounts(templates.map(catalogued), meId);
  const shown = templates.filter((t) => matchesFilter(catalogued(t), { scope, kinds, query, meId }));
  const filtering = query.trim().length > 0 || kinds.length > 0;

  // Where the dashboard has chats, switch-buddy is asked here; without them,
  // its chat is in Switch Console. It is served only with agent management.
  const chatHost = useOptionalChatHost();
  const buddyServed = capabilities.features[AGENT_MANAGEMENT];

  const open = (template: TemplateSummary) => navigate(`/templates/${encodeURIComponent(template.id)}`);

  const duplicate = async (template: TemplateSummary) => {
    setCopyError(null);
    try {
      if (user === null) throw new Error("you are not signed in");
      setDialog({ kind: "create", draft: await duplicateDraft(template, user.id) });
    } catch (e) {
      setCopyError(`Could not copy “${template.name}”: ${e instanceof Error ? e.message : String(e)}`);
    }
  };

  const actionsFor = (template: TemplateSummary) => (
    <>
      <MenuAction
        icon={<Play className="size-4" />}
        label="Use template"
        disabledReason={null}
        destructive={false}
        onClick={() => setDialog({ kind: "use", template })}
      />
      <DropdownMenuSeparator />
      {templateMenu(template).map(({ action, disabledReason }) => (
        <MenuAction
          key={action}
          {...ACTION_LABELS[action]}
          disabledReason={disabledReason}
          destructive={action === "delete"}
          onClick={() => {
            if (action === "edit") open(template);
            else if (action === "duplicate") void duplicate(template);
            else setDialog({ kind: "delete", template });
          }}
        />
      ))}
    </>
  );

  return (
    <div className={`${SHARED_UI_CLASS} flex min-h-0 flex-1 flex-col`}>
    <ServerPage
      width={1000}
      title="Templates"
      term="template"
      description="Templates create agents and rooms on this workspace. Pick one, fill in what it asks, and everything it describes is created in one go, or nothing is."
      action={
        <CreateTemplateMenu>
          {chatHost ? (
            <AskBuddyMenuItem
              serverId={WEB_SERVER_ID}
              message={() => NEW_TEMPLATE_MESSAGE}
              detail="Opens a chat to write it"
            />
          ) : (
            buddyServed && (
              <CreateWayItem
                icon={<BuddyMark size={18} />}
                label="Ask switch-buddy"
                detail="Opens your chat with it in Switch Console"
                onClick={() => setDialog({ kind: "buddyInConsole" })}
              />
            )
          )}
          <CreateWayItem
            icon={<Code className="size-4" />}
            label="Write the YAML here"
            detail="Paste it in or load a file"
            onClick={() => setDialog({ kind: "create", draft: null })}
          />
        </CreateTemplateMenu>
      }
    >
      <div className="space-y-6">
        {copyError && (
          <Alert variant="destructive">
            <AlertDescription>{copyError}</AlertDescription>
            <AlertAction>
              <Button variant="ghost" size="icon-xs" aria-label="Dismiss" onClick={() => setCopyError(null)}>
                <X className="size-3.5" />
              </Button>
            </AlertAction>
          </Alert>
        )}
        {error && data !== null && (
          // A refresh that failed after an action: what is on screen stays,
          // since it was right a moment ago, with why it could not be updated.
          <Alert variant="destructive">
            <AlertDescription>Could not refresh templates: {error}</AlertDescription>
          </Alert>
        )}

        <TemplateScopeTabs value={scope} onChange={setScope} counts={counts} showYours={meId !== null} />

        <TemplateFilters
          search={
            <SearchInput
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search templates"
              aria-label="Search templates by name, description and author"
              containerClassName="w-full"
              className="h-9"
            />
          }
          kinds={kinds}
          onToggleKind={(kind) => setKinds((current) => toggleKind(current, kind))}
        />

        {/* Announced as the filters change the list, since the change
            happens away from the control being used. */}
        <div role="status" aria-live="polite" className="sr-only">
          {data !== null && `${shown.length} ${shown.length === 1 ? "template" : "templates"} shown`}
        </div>

        <TemplateResults
          loading={loading && data === null}
          // In place of the library: an empty one would read as a workspace
          // with no templates.
          error={error && data === null ? `Could not load templates: ${error}` : null}
          onRetry={() => void refetch()}
          recent={[]}
          shown={shown}
          filtering={filtering}
          scope={scope}
          card={(template) => (
            <TemplateCard
              key={template.id}
              template={catalogued(template)}
              onOpen={() => open(template)}
              actions={actionsFor(template)}
            />
          )}
        />
      </div>

      {dialog?.kind === "create" && (
        <CreateTemplateDialog
          open
          title={dialog.draft ? "Duplicate template" : "New template"}
          submitLabel={dialog.draft ? "Save copy" : "Create"}
          initial={dialog.draft}
          onClose={() => setDialog(null)}
          onCreated={(id) => {
            setDialog(null);
            refetch();
            navigate(`/templates/${encodeURIComponent(id)}`);
          }}
        />
      )}
      {dialog?.kind === "buddyInConsole" && workspace && (
        <OpenInConsoleDialog
          title="Ask switch-buddy"
          description="Your personal agent, switch-buddy, is in Switch Console. Tell it what the template should create, and it writes the template and saves it to this workspace."
          link={consoleBuddyLink(workspace.id, window.location.origin)}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog?.kind === "use" && (
        <TemplateRunDialog
          templateId={dialog.template.id}
          templateName={dialog.template.name}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog?.kind === "delete" && (
        <ConfirmDialog
          open
          title="Delete template"
          description={`Delete “${dialog.template.name}”? Agents and rooms already made from it keep working. This can’t be undone.`}
          confirmLabel="Delete"
          tone="destructive"
          onConfirm={async () => {
            await templateLibrary.delete(dialog.template.id);
            refetch();
          }}
          onClose={() => setDialog(null)}
        />
      )}
    </ServerPage>
    </div>
  );
}
