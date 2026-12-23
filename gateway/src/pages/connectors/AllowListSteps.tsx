import {
  Alert,
  Button,
  DialogContentText,
  Link,
  Stack,
  TextField,
} from "@mui/material";
import { useState } from "react";
import type { WebAllowList } from "@switch-console/switch-client/contracts/connectors";
import { consoleConnectorsLink } from "./connectorProfile";

/**
 * What the vendor's admin does before a sign-in started here can come back,
 * with this server's address to copy, and the way that needs no admin:
 * connecting from Switch Console.
 */
export function AllowListSteps({
  name,
  allowList,
  workspaceId,
}: {
  name: string;
  allowList: WebAllowList;
  workspaceId: string | null;
}) {
  const [copied, setCopied] = useState(false);
  const copy = () =>
    navigator.clipboard.writeText(allowList.callback_url).then(
      () => setCopied(true),
      // The address stays selectable in the field.
      () => setCopied(false),
    );
  return (
    <Stack spacing={1.5}>
      <DialogContentText component="div">
        {allowList.admin} must allow Switch's address before {name} sends a sign-in back here. {allowList.steps}{" "}
        <Link href={allowList.docs} target="_blank" rel="noreferrer">
          {name}'s instructions
        </Link>
      </DialogContentText>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
        <TextField
          size="small"
          fullWidth
          label="Switch's address"
          value={allowList.callback_url}
          slotProps={{ htmlInput: { readOnly: true } }}
          onFocus={(event) => event.target.select()}
        />
        <Button onClick={() => void copy()}>{copied ? "Copied" : "Copy"}</Button>
      </Stack>
      {workspaceId && (
        <DialogContentText>
          Not your admin? Send them the address and these steps. Until it is allowed, connect {name} from Switch
          Console on your computer: its sign-in comes back to Console, which needs no admin step.{" "}
          <Link href={consoleConnectorsLink(workspaceId, window.location.origin)}>Open Switch Console</Link>
        </DialogContentText>
      )}
    </Stack>
  );
}

/** Under a failed sign-in, for a vendor whose admin must allow Switch's address. */
export function AllowListAfterFailure(props: { name: string; allowList: WebAllowList; workspaceId: string | null }) {
  return (
    <Alert severity="info">
      <AllowListSteps {...props} />
    </Alert>
  );
}
