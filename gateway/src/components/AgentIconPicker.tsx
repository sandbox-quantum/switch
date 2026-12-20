import {
  type AgentIconAvatar,
  AgentIconPicker as SharedAgentIconPicker,
} from "@switch-console/chat-ui/components/agent-icon-picker";
import { useQuery } from "@tanstack/react-query";
import { useCallback } from "react";
import { agentDirectory } from "../data/clients";
import AgentPicture from "./AgentPicture";

const loadIconChoices = (name: string, page: number) => agentDirectory.iconChoices(name, page);
const loadAvatarSettings = () => agentDirectory.avatarSettings();

/** The icon picker Switch Console has, with this server's generated icons and avatar setting. */
export default function AgentIconPicker({
  name,
  iconUrl,
  onChange,
  size,
  disabled,
  forNewAgent,
}: {
  name: string;
  iconUrl: string | null;
  onChange: (iconUrl: string | null) => void;
  size: number;
  disabled: boolean;
  forNewAgent: boolean;
}) {
  const settings = useQuery({ queryKey: ["avatar-settings"], queryFn: loadAvatarSettings, staleTime: Infinity });
  const thirdParty = settings.data?.third_party_avatars_enabled ?? null;
  const avatar: AgentIconAvatar = useCallback(
    (props) => <AgentPicture {...props} thirdParty={thirdParty} />,
    [thirdParty],
  );
  return (
    <SharedAgentIconPicker
      serverId="web"
      name={name}
      iconUrl={iconUrl}
      onChange={onChange}
      size={size}
      disabled={disabled}
      forNewAgent={forNewAgent}
      thirdPartyAvatarsEnabled={thirdParty}
      settingsError={settings.data === undefined ? settings.error : null}
      onRetrySettings={() => void settings.refetch()}
      fetchChoices={loadIconChoices}
      avatar={avatar}
    />
  );
}
