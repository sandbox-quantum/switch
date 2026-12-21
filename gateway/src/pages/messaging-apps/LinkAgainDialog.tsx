import "@switch-console/chat-ui/theme.css";
import { LinkAgainPanel } from "@switch-console/chat-ui/components/link-again-panel";
import { Button } from "@switch-console/chat-ui/primitives/button";
import {
  Dialog,
  DialogContent,
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@switch-console/chat-ui/primitives/dialog";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { BridgeDetail } from "@switch-console/switch-client/contracts/messaging";
import { useAuth } from "../../data/AuthContext";
import { platformLabel } from "../../theme/format";
import { describeError } from "../collaborations/describeError";
import { LINK_CALLS } from "../collaborations/deviceLinkCalls";

const linkQueryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

/**
 * Link a connection's account again on the workspace's own daemon, after the
 * daemon lost it, as Console does: the server reads the daemon from the
 * connection and puts the same connection back on the account, so its rooms
 * stay. Connecting afresh would make a second connection to the same daemon.
 */
export default function LinkAgainDialog({
  app,
  onClose,
  onLinked,
  onLeftStarting,
}: {
  /** The connection to link again; null while the dialog is closed. */
  app: BridgeDetail | null;
  onClose: () => void;
  onLinked: () => void;
  /** It closed while the connection was still restarting (`useRereadWhileStarting`). */
  onLeftStarting: () => void;
}) {
  const { session } = useAuth();
  return (
    <Dialog
      open={app !== null}
      onOpenChange={(next, details) => {
        if (next || details.reason === "outside-press") return;
        onClose();
      }}
    >
      <DialogContent>
        {app !== null && (
          <QueryClientProvider client={linkQueryClient}>
            <DialogHeader>
              <DialogTitle>Link {app.display_name} again</DialogTitle>
            </DialogHeader>
            <DialogContentArea className="pt-0">
              <LinkAgainPanel
                host={{
                  scope: session?.tenant?.id ?? "",
                  platformLabel,
                  describeError,
                  ...LINK_CALLS,
                }}
                platform={app.bridge_type}
                bridgeId={app.bridge_id}
                connectionName={app.display_name}
                onLeftStarting={onLeftStarting}
                onDone={() => {
                  onLinked();
                  onClose();
                }}
              />
            </DialogContentArea>
            <DialogFooter>
              <Button variant="outline" onClick={onClose}>
                Close
              </Button>
            </DialogFooter>
          </QueryClientProvider>
        )}
      </DialogContent>
    </Dialog>
  );
}
