import { ConnectorTile as SharedConnectorTile } from '@switch-console/chat-ui/components/connector-tile';
import type { ComponentProps } from 'react';
import { ConnectionIcon } from '@renderer/features/switch-servers/connection-icon';

/** The shared connector tile, drawn with Console's connection logos. */
export function ConnectorTile(props: Omit<ComponentProps<typeof SharedConnectorTile>, 'Icon'>) {
  return <SharedConnectorTile Icon={ConnectionIcon} {...props} />;
}
