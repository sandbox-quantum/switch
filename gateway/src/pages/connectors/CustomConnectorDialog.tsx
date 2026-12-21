import {
  AddCustomConnectorForm,
  type EditableCustomConnector,
  EditCustomConnectorForm,
} from "@switch-console/chat-ui/components/custom-connector-form";
import type { CustomConnectorChecks } from "@switch-console/chat-ui/model/custom-connectors";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { useState } from "react";
import { closeUnlessBusy } from "../../components/closeUnlessBusy";
import type { ServiceConnection } from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import ConnectorIcon from "./ConnectorIcon";

const inspectCustomConnector = (...args: Parameters<typeof connectorsClient.inspectCustomConnector>) => connectorsClient.inspectCustomConnector(...args);
const testCustomConnector = (...args: Parameters<typeof connectorsClient.testCustomConnector>) => connectorsClient.testCustomConnector(...args);

const siteIcon = async (url: string) => (await connectorsClient.customConnectorIcon(url)).icon_data_url;

const CHECKS: CustomConnectorChecks = { inspect: inspectCustomConnector, test: testCustomConnector, icon: siteIcon };

/**
 * Adding a custom connector, as the shared form does it. Switch connects the
 * person adding it with the key they typed, or with nothing for a server that
 * takes none; a sign-in is the caller's next step.
 */
export default function CustomConnectorDialog({
  admin,
  workspaceName,
  onClose,
  onAdded,
}: {
  /** Whether the person may share it with everyone in the workspace. */
  admin: boolean;
  workspaceName: string;
  onClose: () => void;
  onAdded: (connection: ServiceConnection) => void;
}) {
  const [busy, setBusy] = useState(false);
  return (
    <Dialog open onOpenChange={closeUnlessBusy(busy, onClose)}>
      <DialogContent className="sm:max-w-xl">
        <AddCustomConnectorForm
          Icon={ConnectorIcon}
          checks={CHECKS}
          admin={admin}
          workspaceName={workspaceName}
          onAdd={async (connector) => onAdded(await connectorsClient.createCustomConnector(connector))}
          onClose={onClose}
          onBusyChange={setBusy}
        />
      </DialogContent>
    </Dialog>
  );
}

/** Editing a custom connector, for whoever added it and workspace admins, as the shared form does it. */
export function CustomConnectorEditDialog({
  connector,
  workspaceName,
  onClose,
  onSaved,
}: {
  connector: EditableCustomConnector;
  workspaceName: string;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [busy, setBusy] = useState(false);
  return (
    <Dialog open onOpenChange={closeUnlessBusy(busy, onClose)}>
      <DialogContent className="sm:max-w-xl">
        <EditCustomConnectorForm
          Icon={ConnectorIcon}
          connector={connector}
          workspaceName={workspaceName}
          siteIcon={siteIcon}
          onSave={async (edit) => {
            await connectorsClient.updateCustomConnector(connector.slug, edit);
            onSaved();
          }}
          onClose={onClose}
          onBusyChange={setBusy}
        />
      </DialogContent>
    </Dialog>
  );
}
