import { type ChatHost, useOptionalChatHost } from '../host';
import { Button } from '../primitives/button';
import { DropdownMenuItem } from '../primitives/dropdown-menu';
import { BuddyMark } from './buddy-mark';

type AskBuddyProps = {
  serverId: string;
  /** The first message of the new chat, read when it is clicked. */
  message: () => string;
};

type AskBuddyButtonProps = AskBuddyProps & {
  /** Called before the chat opens: the dialog closes here. */
  onAsk: () => void;
  disabled: boolean;
};

/**
 * "Ask switch-buddy", with its face, sized for a dialog's header: hands what
 * the dialog was for to the person's switch-buddy, in a new chat that opens
 * with `message` sent. Drawn only where the app has chats and the person has a
 * switch-buddy.
 */
export function AskBuddyButton(props: AskBuddyButtonProps) {
  const host = useOptionalChatHost();
  return host && <HostAskBuddyButton host={host} {...props} />;
}

function HostAskBuddyButton({
  host,
  serverId,
  message,
  onAsk,
  disabled,
}: AskBuddyButtonProps & { host: ChatHost }) {
  const ask = host.useAskBuddy(serverId);
  if (!ask) return null;
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className="text-xs"
      disabled={disabled}
      title="Opens a new chat with switch-buddy to do it with you"
      onClick={() => {
        const text = message();
        onAsk();
        ask(text);
      }}
    >
      <BuddyMark size={16} />
      Ask switch-buddy
    </Button>
  );
}

/** {@link AskBuddyButton} as an item of a menu, `detail` under its label. */
export function AskBuddyMenuItem(props: AskBuddyProps & { detail: string }) {
  const host = useOptionalChatHost();
  return host && <HostAskBuddyMenuItem host={host} {...props} />;
}

function HostAskBuddyMenuItem({
  host,
  serverId,
  message,
  detail,
}: AskBuddyProps & { host: ChatHost; detail: string }) {
  const ask = host.useAskBuddy(serverId);
  if (!ask) return null;
  return (
    <DropdownMenuItem onClick={() => ask(message())}>
      <BuddyMark size={16} />
      <span className="flex flex-col">
        Ask switch-buddy
        <span className="text-xs text-foreground-muted">{detail}</span>
      </span>
    </DropdownMenuItem>
  );
}
