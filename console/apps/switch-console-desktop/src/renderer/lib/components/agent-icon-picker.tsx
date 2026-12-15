import {
  type AgentIconAvatar,
  AgentIconPicker as SharedAgentIconPicker,
} from '@switch-console/chat-ui/components/agent-icon-picker';
import { useCallback } from 'react';
import { AgentAvatar } from '@renderer/lib/components/agent-avatar';
import { rpc } from '@renderer/lib/ipc';
import { useAvatarSettings } from '@renderer/lib/stores/use-avatar-settings';

/** The shared icon picker, with the icons and avatar setting of the agent's Switch server. */
export function AgentIconPicker({
  serverId,
  name,
  iconUrl,
  onChange,
  size = 84,
  disabled = false,
  forNewAgent = false,
}: {
  /** The Switch server whose generated icons are offered. */
  serverId: string | null;
  /** The agent's name, which seeds the generated avatars. */
  name: string;
  /** The current choice, or null for "whatever the name generates". */
  iconUrl: string | null;
  onChange: (iconUrl: string | null) => void;
  /** Diameter of the avatar that opens the picker. */
  size?: number;
  /** The agent does not exist yet: "nothing chosen" is the icon it will be created with. */
  forNewAgent?: boolean;
  disabled?: boolean;
}) {
  const { thirdPartyAvatarsEnabled, error, retry } = useAvatarSettings(serverId);
  const fetchChoices = useCallback(
    (seed: string, page: number) =>
      rpc.switchServers
        .agentIconChoices({ serverId: serverId!, name: seed, page })
        .then((result) => result.choices),
    [serverId]
  );
  const avatar: AgentIconAvatar = useCallback(
    (props) => <AgentAvatar agentId={null} serverId={serverId} {...props} />,
    [serverId]
  );
  return (
    <SharedAgentIconPicker
      serverId={serverId}
      name={name}
      iconUrl={iconUrl}
      onChange={onChange}
      size={size}
      disabled={disabled}
      forNewAgent={forNewAgent}
      thirdPartyAvatarsEnabled={thirdPartyAvatarsEnabled}
      settingsError={error}
      onRetrySettings={retry}
      fetchChoices={fetchChoices}
      avatar={avatar}
    />
  );
}
