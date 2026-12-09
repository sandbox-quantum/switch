import "@switch-console/chat-ui/theme.css";
import { ConnectorGeneral, ConnectorProfileHeader, Fact } from "@switch-console/chat-ui/components/connector-profile";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Button as MuiButton, Stack, Typography } from "@mui/material";
import { ArrowLeft, Plus } from "lucide-react";
import { useState } from "react";
import { useNavigate } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useAuth } from "../../data/AuthContext";
import ConnectorIcon from "./ConnectorIcon";
import { ToolChips, changesDataNote } from "./CustomConnectorDialog";
import { SIGN_IN_LABEL, customConnector, removeCustomConnector } from "./customConnectors";

/**
 * A custom connector's page, in the catalogue connectors' layout: what it
 * is and where, how it signs in, who may use it, its tools, and the agents
 * given it. Remove forgets it.
 */
export default function CustomConnectorPage({ slug }: { slug: string }) {
  const navigate = useNavigate();
  const { session } = useAuth();
  const workspaceName = session?.tenant?.name ?? "this workspace";
  const [removing, setRemoving] = useState(false);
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

  const writes = changesDataNote(connector.tools);
  return (
    <div className={SHARED_UI_CLASS}>
      <div className="mx-auto w-full max-w-[880px] space-y-4 py-2">
        <div className="flex flex-col gap-8">
          <ConnectorProfileHeader
            Icon={ConnectorIcon}
            slug={connector.slug}
            name={connector.name}
            badge={{ label: "Custom", tone: "muted" }}
            description={connector.description || `A remote MCP server at ${new URL(connector.url).hostname}.`}
            back={{ label: "Connectors", onBack: back }}
            actions={
              <Button variant="outline" onClick={() => setRemoving(true)}>
                Remove
              </Button>
            }
          >
            <p className="text-sm text-foreground-success">Connected</p>
          </ConnectorProfileHeader>

          <ConnectorGeneral
            category="Custom"
            facts={[
              { label: "Sign-in", value: SIGN_IN_LABEL[connector.signIn] },
              {
                label: "Who can use it",
                value: connector.audience === "workspace" ? `Everyone in ${workspaceName}` : "Only me",
              },
            ]}
            note={null}
            more={
              <div className="grid grid-cols-3 gap-6 border-t border-border pt-4">
                <div className="col-span-3">
                  <Fact label="Connector URL">
                    <p className="font-mono text-xs break-all text-foreground-muted">{connector.url}</p>
                  </Fact>
                </div>
                {connector.header && (
                  <div className="col-span-3">
                    <Fact label="Key sent as">
                      <p className="font-mono text-xs text-foreground-muted">
                        {connector.header.name}: {connector.header.prefix} ••••••••
                      </p>
                    </Fact>
                  </div>
                )}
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
              <span title="Not in this prototype">
                <MuiButton variant="outlined" size="small" startIcon={<Plus size="1em" />} disabled>
                  Give agents access
                </MuiButton>
              </span>
            </Stack>
            <Typography variant="body2" color="text.secondary">
              None of your agents uses {connector.name} yet.
            </Typography>
          </Stack>
        </div>
      </div>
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
    </div>
  );
}
