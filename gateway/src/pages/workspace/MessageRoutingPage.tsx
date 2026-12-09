import "@switch-console/chat-ui/theme.css";
import { Box, Typography } from "@mui/material";
import {
  type MessageRoutingHost,
  MessageRoutingSettings,
} from "@switch-console/chat-ui/components/message-routing-settings";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { useAuth } from "../../data/AuthContext";
import {
  fetchDecisionSettings,
  fetchDefaultRouting,
  testDecisionSettings,
  updateDecisionSettings,
  updateDefaultRouting,
} from "../../data/api";

function describe(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message ? cause.message : fallback;
}

/** Message routing through the gateway's routes, for the workspace the session selects. */
const webMessageRoutingHost: MessageRoutingHost = {
  describe,
  loadDefaultRouting: fetchDefaultRouting,
  saveDefaultRouting: updateDefaultRouting,
  loadSettings: fetchDecisionSettings,
  saveSettings: updateDecisionSettings,
  testSettings: testDecisionSettings,
};

/**
 * A workspace's message routing, for its admins: the routing every room that
 * hasn't chosen its own follows, and where Auto-route's decisions come from.
 * The same page as Switch Console's Settings → Message routing.
 */
export default function MessageRoutingPage() {
  const { capabilities, session } = useAuth();
  if (!capabilities.administersWorkspace) {
    return (
      <Box>
        <Typography variant="h5" sx={{
          mb: 3
        }}>
          Message routing
        </Typography>
        <Alert variant="warning">
          <Typography>Only a workspace admin can view or change message routing.</Typography>
        </Alert>
      </Box>
    );
  }

  return (
    <Box>
      <Typography variant="h5" sx={{
        mb: 1
      }}>
        Message routing
      </Typography>
      <Typography variant="body2" sx={{ color: "text.secondary", mb: 3 }}>
        What happens to a message posted without tagging an agent.
      </Typography>
      <div className={SHARED_UI_CLASS}>
        {/* Keyed so a workspace switch reads that workspace's own settings. */}
        <MessageRoutingSettings key={session?.tenant?.id ?? ""} host={webMessageRoutingHost} />
      </div>
    </Box>
  );
}
