import {
  type ConnectLevel,
  ConnectLevelChoice,
  initialConnectLevel,
} from "@switch-console/chat-ui/components/connect-level-choice";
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
import type { ServiceConnection } from "../../data/api";

/**
 * What Connect asks first where a service can be connected at more than one
 * level: every level, starting at `startLevel` where given, else the one
 * connected at before, then on to the sign-in at the level picked. Nobody reaches the vendor without seeing
 * the choice.
 */
export default function ConnectLevelDialog({
  connection,
  levels,
  startLevel,
  onClose,
  onContinue,
}: {
  connection: Pick<
    ServiceConnection,
    "slug" | "name" | "publisher" | "consent"
  >;
  levels: ConnectLevel[];
  /** The level to start on, such as Read and write to raise a connection made at Read; null for the default. */
  startLevel: ConnectLevel | null;
  onClose: () => void;
  onContinue: (level: ConnectLevel) => void;
}) {
  const [level, setLevel] = useState(
    () => startLevel ?? initialConnectLevel(levels, connection.consent),
  );
  const vendor = connection.publisher ?? connection.name;
  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent>
        <DialogHeader className="gap-3">
          <BrandTile slug={connection.slug} name={connection.name} size={32} />
          <DialogTitle>Connect {connection.name}</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="gap-4">
          <DialogDescription>
            Sign in with {vendor} to connect your account. You choose which
            agents can use it.
          </DialogDescription>
          {level !== null && (
            <ConnectLevelChoice
              name={connection.name}
              levels={levels}
              value={level}
              onChange={setLevel}
            />
          )}
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button
            disabled={level === null}
            onClick={() => level !== null && onContinue(level)}
          >
            Continue to {vendor}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
