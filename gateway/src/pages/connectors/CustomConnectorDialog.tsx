import {
  AddCustomConnectorForm,
  type EditableCustomConnector,
  EditCustomConnectorForm,
} from "@switch-console/chat-ui/components/custom-connector-form";
import type { CatalogCategory } from "@switch-console/chat-ui/contracts/connectors";
import type { CustomConnectorChecks } from "@switch-console/chat-ui/model/custom-connectors";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { useState } from "react";
import { closeUnlessBusy } from "../../components/closeUnlessBusy";
import {
  type ServiceConnection,
  createCustomConnector,
  fetchCustomConnectorIcon,
  inspectCustomConnector,
  testCustomConnector,
  updateCustomConnector,
} from "../../data/api";
import ConnectorIcon from "./ConnectorIcon";

const siteIcon = async (url: string) => (await fetchCustomConnectorIcon(url)).icon_data_url;

const CHECKS: CustomConnectorChecks = { inspect: inspectCustomConnector, test: testCustomConnector, icon: siteIcon };

/**
 * Adding a custom connector, as the shared form does it. Switch connects the
 * person adding it with the key they typed, or with nothing for a server that
 * takes none; a sign-in is the caller's next step.
 */
export default function CustomConnectorDialog({
  admin,
  workspaceName,
  categories,
  onClose,
  onAdded,
}: {
  /** Whether the person may share it with everyone in the workspace. */
  admin: boolean;
  workspaceName: string;
  categories?: readonly CatalogCategory[];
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
          categories={categories}
          onAdd={async (connector) => onAdded(await createCustomConnector(connector))}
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
  categories,
  onClose,
  onSaved,
}: {
  connector: EditableCustomConnector;
  workspaceName: string;
  categories?: readonly CatalogCategory[];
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
          categories={categories}
          siteIcon={siteIcon}
          onSave={async (edit) => {
            await updateCustomConnector(connector.slug, edit);
            onSaved();
          }}
          onClose={onClose}
          onBusyChange={setBusy}
        />
      </DialogContent>
    </Dialog>
  );
}
