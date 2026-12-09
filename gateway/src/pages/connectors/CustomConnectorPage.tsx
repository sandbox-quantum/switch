import "@switch-console/chat-ui/theme.css";
import { ConnectorGeneral, ConnectorProfileHeader, Fact } from "@switch-console/chat-ui/components/connector-profile";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Button as MuiButton, Stack, Tooltip, Typography } from "@mui/material";
import { ArrowLeft, ExternalLink, Plus } from "lucide-react";
import { type ReactNode, useState } from "react";
import { useNavigate } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { fetchServiceConnections } from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { formatDate } from "../../theme/format";
import UserAvatar from "../workspace/UserAvatar";
import { useLoad } from "../workspace/useLoad";
import ConnectorIcon from "./ConnectorIcon";
import CustomConnectorEditDialog from "./CustomConnectorEditDialog";
import { LINK_LABEL, ToolChips, changesDataNote } from "./CustomConnectorFields";
import {
  type CustomConnector,
  type CustomLinks,
  customBadge,
  customConnector,
  removeCustomConnector,
  signInLine,
} from "./customConnectors";

/** A link out of Switch, opening in a new tab. */
function OutLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex items-center gap-1 text-foreground underline underline-offset-2"
    >
      {children}
      <ExternalLink className="size-3.5" />
    </a>
  );
}

/** How the person looking is connected to it, as a catalogue connector's page says it. */
function connectedLine(connector: CustomConnector, email: string): string {
  if (connector.signIn === "oauth") return `Connected as ${email}`;
  return connector.signIn === "api_key" ? "Connected with your key" : "Connected";
}

/**
 * A custom connector's page, laid out as a catalogue connector's is: the
 * header, General with who made and added it and its links, its address and
 * tools, then the agents given it. Whoever added it and workspace admins may
 * edit or remove it; everyone else reads it.
 */
export default function CustomConnectorPage({ slug }: { slug: string }) {
  const navigate = useNavigate();
  const { session, capabilities } = useAuth();
  const workspaceName = session?.tenant?.name ?? "this workspace";
  const admin = capabilities.administersWorkspace;
  const [removing, setRemoving] = useState(false);
  const [editing, setEditing] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [, setVersion] = useState(0);
  const catalogue = useLoad(fetchServiceConnections);
  const connector = customConnector(slug);
  const back = () => navigate("/connectors");

  if (!connector)
    return (
      <div className={SHARED_UI_CLASS}>
        <div className="mx-auto w-full max-w-[880px] space-y-4 py-2">
          <Button variant="ghost" size="sm" className="-ml-2 w-fit" onClick={back}>
            <ArrowLeft className="size-4" />
            Connectors
          </Button>
          <p className="text-sm text-foreground-muted">This custom connector was removed, or was added in another browser.</p>
        </div>
      </div>
    );

  const canEdit = admin || connector.addedBy.id === session?.user.id;
  const writes = changesDataNote(connector.tools);
  const links = (Object.keys(LINK_LABEL) as (keyof CustomLinks)[]).filter((field) => connector.links[field]);
  const categories = [...new Set((catalogue.data ?? []).map((connection) => connection.category))].sort();

  return (
    <div className={SHARED_UI_CLASS}>
      <div className="mx-auto w-full max-w-[880px] space-y-4 py-2">
        <div className="flex flex-col gap-8">
          <ConnectorProfileHeader
            Icon={ConnectorIcon}
            slug={connector.slug}
            name={connector.name}
            badge={customBadge(connector)}
            description={connector.description || `A remote MCP server at ${new URL(connector.url).hostname}.`}
            back={{ label: "Connectors", onBack: back }}
            actions={
              canEdit && (
                <>
                  <Button variant="outline" onClick={() => setEditing(true)}>
                    Edit
                  </Button>
                  <Button variant="outline" onClick={() => setRemoving(true)}>
                    Remove
                  </Button>
                </>
              )
            }
          >
            <p className="text-sm">{connectedLine(connector, session?.user.email ?? "")}</p>
          </ConnectorProfileHeader>

          <ConnectorGeneral
            category={connector.category}
            facts={[
              { label: "Sign-in", value: signInLine(connector) },
              {
                label: "Who can use it",
                value: connector.audience === "workspace" ? `Everyone in ${workspaceName}` : "Only me",
              },
            ]}
            note={null}
            more={
              <div className="grid grid-cols-3 gap-6 border-t border-border pt-4">
                <Fact label="Made by">{workspaceName}</Fact>
                <Fact label="Added by">
                  <span className="flex items-center gap-2">
                    <UserAvatar name={connector.addedBy.name} email={connector.addedBy.email} />
                    <span>
                      <span className="block">{connector.addedBy.name}</span>
                      <span className="block text-xs text-foreground-muted">Added {formatDate(connector.addedAt)}</span>
                    </span>
                  </span>
                </Fact>
                <Fact label="More info">
                  {links.length > 0 ? (
                    <span className="flex flex-wrap gap-x-4 gap-y-1">
                      {links.map((field) => (
                        <OutLink key={field} href={connector.links[field]}>
                          {LINK_LABEL[field]}
                        </OutLink>
                      ))}
                    </span>
                  ) : (
                    <span className="flex flex-wrap items-center gap-2 text-foreground-muted">
                      No links yet.
                      {canEdit && (
                        <Button
                          size="sm"
                          variant="link"
                          className="h-auto p-0 text-foreground underline underline-offset-2"
                          onClick={() => setEditing(true)}
                        >
                          Add links
                        </Button>
                      )}
                    </span>
                  )}
                </Fact>
                <div className="col-span-3">
                  <Fact label="Connector URL">
                    <p className="font-mono text-xs break-all text-foreground-muted">{connector.url}</p>
                  </Fact>
                </div>
              </div>
            }
          />

          <section aria-label="Tools" className="flex flex-col gap-3">
            <h2 className="flex items-baseline gap-2 text-sm font-semibold text-foreground">
              Tools
              <span className="font-normal text-foreground-muted">{connector.tools.length}</span>
            </h2>
            {writes && <p className="text-sm text-foreground-muted">{writes} They are marked.</p>}
            <ToolChips tools={connector.tools} />
          </section>

          {/* shortcut: placeholder for ConnectorAgents, which grants through core; wire it up with the API */}
          <Stack spacing={1.5} component="section" aria-label="Agents">
            <Stack direction="row" spacing={1} sx={{ alignItems: "baseline" }}>
              <Typography variant="h6">Agents</Typography>
              <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
                0 agents
              </Typography>
              <Tooltip title="Prototype: needs the backend">
                <span>
                  <MuiButton variant="outlined" size="small" startIcon={<Plus size="1em" />} disabled>
                    Add agent
                  </MuiButton>
                </span>
              </Tooltip>
            </Stack>
            <Typography variant="body2" color="text.secondary">
              None of your agents uses {connector.name} yet.
            </Typography>
          </Stack>
        </div>
      </div>
      {editing && (
        <CustomConnectorEditDialog
          connector={connector}
          admin={admin}
          workspaceName={workspaceName}
          categories={categories}
          onClose={() => setEditing(false)}
          onSaved={() => {
            setEditing(false);
            setVersion((version) => version + 1);
            setToast("Saved.");
          }}
        />
      )}
      <ConfirmDialog
        open={removing}
        title={`Remove ${connector.name}?`}
        description={`Your agents lose ${connector.name}. Switch forgets its address and credentials. You can add it again later.`}
        confirmLabel="Remove"
        tone="destructive"
        onConfirm={() => {
          removeCustomConnector(connector.slug);
          back();
        }}
        onClose={() => setRemoving(false)}
      />
      <SuccessSnackbar message={toast} onClose={() => setToast(null)} />
    </div>
  );
}
