import "@switch-console/chat-ui/theme.css";
import {
  type AgentBotsSaved,
  ZulipAgentBotsDialog as AgentBotsContent,
} from "@switch-console/chat-ui/components/zulip-agent-bots-dialog";
import type { ZulipAccount } from "@switch-console/chat-ui/contracts/switch-servers";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { useState } from "react";
import type { BridgeDetail } from "@switch-console/switch-client/contracts/messaging";
import { messagingClient } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import { describeError } from "./describeError";
import { openExternal, WebConfirmButton } from "../../components/chatUiHost";

interface Props {
  /** The Zulip connection whose agent bots are changed; null while the dialog is closed. */
  bridge: BridgeDetail | null;
  onClose: () => void;
  /** Once a change is saved, with what to tell the person. */
  onSaved: (said: string) => void;
}

/** Switch writes its refusals of the account for the person who gave it, so they are shown as they are. */
async function setOwner(bridgeId: string, owner: ZulipAccount | null): Promise<AgentBotsSaved> {
  try {
    await messagingClient.setZulipAgentBotsOwner(bridgeId, owner);
    return { kind: "saved" };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    if (error.status === 401) return { kind: "refused", message: "Your session expired. Sign in again, then retry." };
    if (error.status === 403)
      return { kind: "refused", message: "Changing agent bots requires an admin of this workspace." };
    if (error.status === 400 || error.status === 422) return { kind: "refused", message: error.message };
    throw error;
  }
}

/**
 * Console's agent bots dialog for a Zulip connection, on the web. A click
 * outside leaves it open, as in Console; Escape closes it unless a change is
 * being saved.
 */
export default function ZulipAgentBotsDialog({ bridge, onClose, onSaved }: Props) {
  const [guarded, setGuarded] = useState(false);
  return (
    <Dialog
      open={bridge !== null}
      onOpenChange={(next, details) => {
        if (next || details.reason === "outside-press" || (guarded && details.reason === "escape-key")) return;
        onClose();
      }}
    >
      <DialogContent>
        {bridge !== null && (
          <AgentBotsContent
            host={{
              setOwner: (owner) => setOwner(bridge.bridge_id, owner),
              openExternal,
              describeError,
              setCloseGuard: setGuarded,
              ConfirmButton: WebConfirmButton,
            }}
            displayName={bridge.display_name}
            orgUrl={bridge.home_url}
            owner={bridge.agent_bots_owner}
            onSaved={(said) => {
              onSaved(said);
              onClose();
            }}
            onClose={onClose}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}
