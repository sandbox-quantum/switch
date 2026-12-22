import "@switch-console/chat-ui/theme.css";
import {
  ReplaceTokenDialog as ReplaceTokenContent,
  type TokensReplaced,
} from "@switch-console/chat-ui/components/replace-token-dialog";
import type { BridgeConfigField } from "@switch-console/chat-ui/contracts/switch-servers";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { useState } from "react";
import { WebConfirmButton } from "../../components/chatUiHost";
import type { BridgeDetail } from "@switch-console/switch-client/contracts/messaging";
import { messagingClient } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import { platformLabel } from "../../theme/format";
import { describeError } from "./describeError";

interface Props {
  /** The connection whose token is replaced, with its platform's token fields; null while the dialog is closed. */
  target: { bridge: BridgeDetail; fields: readonly BridgeConfigField[] } | null;
  onClose: () => void;
  /** Once the tokens are replaced, with what to tell the person. */
  onReplaced: (said: string) => void;
}

/** Switch writes its refusals of a token for the person who typed it, so they are shown as they are. */
async function replace(bridgeId: string, tokens: Record<string, string>): Promise<TokensReplaced> {
  try {
    await messagingClient.replaceBridgeTokens(bridgeId, tokens);
    return { kind: "replaced" };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    if (error.status === 401) return { kind: "refused", message: "Your session expired. Sign in again, then retry." };
    if (error.status === 403)
      return { kind: "refused", message: "Replacing a token requires an admin of this workspace." };
    if (error.status === 400 || error.status === 422) return { kind: "refused", message: error.message };
    throw error;
  }
}

/**
 * Console's Replace token dialog, on the web. A click outside leaves it open,
 * as in Console; Escape closes it unless the tokens are being saved.
 */
export default function ReplaceTokenDialog({ target, onClose, onReplaced }: Props) {
  const [guarded, setGuarded] = useState(false);
  return (
    <Dialog
      open={target !== null}
      onOpenChange={(next, details) => {
        if (next || details.reason === "outside-press" || (guarded && details.reason === "escape-key")) return;
        onClose();
      }}
    >
      <DialogContent>
        {target !== null && (
          <ReplaceTokenContent
            host={{
              replace: (tokens) => replace(target.bridge.bridge_id, tokens),
              checkSlackTokens: async (botToken, appToken) => {
                await messagingClient.checkSlackTokens(botToken, appToken);
              },
              describeError,
              setCloseGuard: setGuarded,
              ConfirmButton: WebConfirmButton,
            }}
            displayName={target.bridge.display_name}
            platform={target.bridge.bridge_type}
            platformLabel={platformLabel(target.bridge.bridge_type)}
            fields={target.fields}
            onReplaced={(said) => {
              onReplaced(said);
              onClose();
            }}
            onClose={onClose}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}
