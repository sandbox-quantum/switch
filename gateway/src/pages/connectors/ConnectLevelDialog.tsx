import {
  type ConnectLevel,
  ConnectLevelChoice,
  connectIntro,
  initialConnectLevel,
  sameAccountNote,
} from "@switch-console/chat-ui/components/connect-level-choice";
import { Badge } from "@switch-console/chat-ui/primitives/badge";
import { Button } from "@switch-console/chat-ui/primitives/button";
import {
  Dialog,
  DialogContent,
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@switch-console/chat-ui/primitives/dialog";
import { useState } from "react";
import BrandTile from "../../components/connectors/BrandTile";
import type { ServiceConnection } from "@switch-console/switch-client/contracts/connectors";

/**
 * What Connect asks first where a service can be connected at more than one
 * level: every level, starting at the one connected at before, then on to
 * the sign-in at the level picked. Nobody reaches the vendor without seeing
 * the choice.
 */
export default function ConnectLevelDialog({
  connection,
  levels,
  agentsOn,
  reconnecting,
  onClose,
  onContinue,
}: {
  connection: Pick<ServiceConnection, "slug" | "name" | "publisher" | "consent"> & { beta?: boolean };
  levels: ConnectLevel[];
  /** The names of the person's agents that have it on, for what a higher level reaches. */
  agentsOn: readonly string[];
  /** Signing in again over a connection, which keeps agents' access only as the same account. */
  reconnecting: boolean;
  onClose: () => void;
  onContinue: (level: ConnectLevel) => void;
}) {
  const [level, setLevel] = useState(() => initialConnectLevel(levels, connection.consent));
  const vendor = connection.publisher ?? connection.name;
  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent>
        <DialogHeader className="gap-3">
          <BrandTile slug={connection.slug} name={connection.name} size={32} />
          <div className="flex min-w-0 items-center gap-2">
            <DialogTitle>Connect {connection.name}</DialogTitle>
            {connection.beta && (
              <Badge
                variant="outline"
                className="shrink-0 border-border-warning bg-background-warning/60 px-1.5 py-0 text-[11px] text-foreground-warning"
              >
                Beta
              </Badge>
            )}
          </div>
        </DialogHeader>
        <DialogContentArea className="gap-4">
          <DialogDescription>{connectIntro(connection)}</DialogDescription>
          {reconnecting && <p className="text-sm text-foreground-muted">{sameAccountNote(connection)}</p>}
          {level !== null && (
            <ConnectLevelChoice
              slug={connection.slug}
              name={connection.name}
              levels={levels}
              value={level}
              connectedAt={connection.consent}
              agentsOn={agentsOn}
              onChange={setLevel}
            />
          )}
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button disabled={level === null} onClick={() => level !== null && onContinue(level)}>
            Continue to {vendor}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
