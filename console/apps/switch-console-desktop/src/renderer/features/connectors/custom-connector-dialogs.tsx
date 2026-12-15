import {
  AddCustomConnectorForm,
  EditCustomConnectorForm,
} from '@switch-console/chat-ui/components/custom-connector-form';
import type { CatalogCategory } from '@switch-console/chat-ui/contracts/connectors';
import type { CustomConnectorChecks } from '@switch-console/chat-ui/model/custom-connectors';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useCallback, useMemo, useState } from 'react';
import { ConnectionIcon } from '@renderer/features/switch-servers/connection-icon';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { DescribedFailure, failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import type {
  ConnectionCatalogEntry,
  CustomConnectionCatalogEntry,
} from '@shared/core/switch-servers/connection-catalog';
import { useReloadConnectors } from './connectors-queries';
import { LinkedText } from './linked-text';

/** An RPC call whose failure the shared forms show by its message, worded as this app words it. */
function described<A extends unknown[], R>(
  call: (...args: A) => Promise<R>,
  fallback: string
): (...args: A) => Promise<R> {
  return async (...args) => {
    try {
      return await call(...args);
    } catch (cause) {
      throw new DescribedFailure(cause, fallback);
    }
  };
}

function workspaceName(workspaceId: string): string {
  return workspacesStore.byId(workspaceId)?.name ?? 'this workspace';
}

/** A busy flag the shared form reports, keeping the modal open meanwhile. */
function useBusyGuard(): (busy: boolean) => void {
  const [busy, setBusy] = useState(false);
  useCloseGuard(busy);
  return useCallback((next: boolean) => setBusy(next), []);
}

/**
 * Adding a custom connector in a workspace. Resolves to the new entry, as the
 * catalog lists it, once the catalog has been re-read; the caller starts a
 * sign-in for one that takes one.
 */
export function AddCustomConnectorDialog({
  workspaceId,
  admin,
  categories,
  onSuccess,
  onClose,
}: {
  workspaceId: string;
  /** Whether the person may share it with everyone in the workspace. */
  admin: boolean;
  categories?: readonly CatalogCategory[];
} & BaseModalProps<ConnectionCatalogEntry>) {
  const reload = useReloadConnectors(workspaceId);
  const onBusyChange = useBusyGuard();
  const checks = useMemo<CustomConnectorChecks>(
    () => ({
      inspect: described(
        (url: string) => rpc.workspaces.inspectCustomConnector({ workspaceId, url }),
        'Could not check that connector.'
      ),
      test: described(
        (auth) => rpc.workspaces.testCustomConnector({ workspaceId, auth }),
        'Could not test that connector.'
      ),
      icon: described(
        (url: string) => rpc.workspaces.fetchCustomConnectorIcon({ workspaceId, url }),
        "Could not fetch the connector's icon."
      ),
    }),
    [workspaceId]
  );
  return (
    <AddCustomConnectorForm
      Icon={ConnectionIcon}
      checks={checks}
      admin={admin}
      workspaceName={workspaceName(workspaceId)}
      categories={categories}
      onAdd={async (connector) => {
        const added = await described(
          rpc.workspaces.createCustomConnector,
          'Could not add the connector.'
        )({ workspaceId, connector });
        await reload();
        onSuccess(added);
      }}
      onClose={onClose}
      onBusyChange={onBusyChange}
    />
  );
}

/** Editing a custom connector, for whoever added it and workspace admins. */
export function EditCustomConnectorDialog({
  workspaceId,
  connection,
  categories,
  onSuccess,
  onClose,
}: {
  workspaceId: string;
  connection: CustomConnectionCatalogEntry;
  categories?: readonly CatalogCategory[];
} & BaseModalProps) {
  const reload = useReloadConnectors(workspaceId);
  const onBusyChange = useBusyGuard();
  return (
    <EditCustomConnectorForm
      Icon={ConnectionIcon}
      connector={connection}
      workspaceName={workspaceName(workspaceId)}
      categories={categories}
      siteIcon={described(
        (url: string) => rpc.workspaces.fetchCustomConnectorIcon({ workspaceId, url }),
        "Could not fetch the connector's icon."
      )}
      onSave={async (edit) => {
        await described(
          rpc.workspaces.updateCustomConnector,
          'Could not save the connector.'
        )({
          workspaceId,
          service: connection.slug,
          edit,
        });
        await reload();
        onSuccess(undefined);
      }}
      onClose={onClose}
      onBusyChange={onBusyChange}
    />
  );
}

/**
 * Removing a custom connector for everyone, once confirmed. What Switch could
 * not revoke at the server stays on screen until the person closes the
 * dialog; it resolves once the catalog has been re-read without it.
 */
export function RemoveCustomConnectorDialog({
  workspaceId,
  connection,
  onSuccess,
  onClose,
}: {
  workspaceId: string;
  connection: ConnectionCatalogEntry;
} & BaseModalProps) {
  const reload = useReloadConnectors(workspaceId);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[] | null>(null);
  useCloseGuard(busy);

  const remove = async () => {
    setBusy(true);
    setError(null);
    try {
      const left = await rpc.workspaces.removeCustomConnector({
        workspaceId,
        service: connection.slug,
      });
      await reload();
      if (left.length > 0) setWarnings(left);
      else onSuccess(undefined);
    } catch (cause) {
      setError(failureText(cause, `Could not remove ${connection.name}.`));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <DialogHeader showCloseButton={!busy}>
        <DialogTitle>
          {warnings ? `${connection.name} is removed` : `Remove ${connection.name}?`}
        </DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-3 pt-0">
        {warnings ? (
          warnings.map((warning) => (
            <p key={warning} role="status" className="text-sm text-foreground-muted">
              <LinkedText text={warning} />
            </p>
          ))
        ) : (
          <p className="text-sm">
            Everyone&apos;s connection to {connection.name} and every agent&apos;s access to it are
            removed. Switch forgets its address and credentials. You can add it again later.
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        {warnings ? (
          <Button onClick={() => onSuccess(undefined)}>Done</Button>
        ) : (
          <>
            <Button variant="outline" disabled={busy} onClick={onClose}>
              Cancel
            </Button>
            <Button variant="destructive" disabled={busy} onClick={() => void remove()}>
              {busy && <Spinner />}
              Remove
            </Button>
          </>
        )}
      </DialogFooter>
    </>
  );
}
