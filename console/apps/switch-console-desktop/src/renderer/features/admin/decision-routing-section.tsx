import {
  type MessageRoutingHost,
  MessageRoutingSettings,
} from '@switch-console/chat-ui/components/message-routing-settings';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';

/** The recoverable failure kinds every message routing call can produce,
 * worded for someone on the page. */
function resultText(result: { kind: string; message?: string }): string {
  switch (result.kind) {
    case 'unauthenticated':
      return 'Your session has expired. Sign in again.';
    case 'forbidden':
      return 'Only an admin of this workspace can view or change its message routing.';
    default:
      return result.message ?? 'Could not reach the message routing settings.';
  }
}

/** A failure the page shows in words, already worded. */
class RoutingFailure extends Error {}

function describe(cause: unknown, fallback: string): string {
  return cause instanceof RoutingFailure ? cause.message : failureText(cause, fallback);
}

/**
 * Message routing for one workspace through the main process: the shared
 * page, with each answer the main process gives turned into a value or a
 * failure in words.
 */
export function messageRoutingHost(workspaceId: string): MessageRoutingHost {
  return {
    describe,
    loadDefaultRouting: async () => {
      const result = await rpc.switchServers.getDefaultRouting(workspaceId);
      if (result.kind === 'loaded') return result.routing;
      if (result.kind === 'unsupported') return null;
      throw new RoutingFailure(resultText(result));
    },
    saveDefaultRouting: async (mode) => {
      const result = await rpc.switchServers.setDefaultRouting({ workspaceId, mode });
      if (result.kind === 'saved') return result.routing;
      throw new RoutingFailure(resultText(result));
    },
    loadSettings: async () => {
      const result = await rpc.switchServers.getDecisionSettings(workspaceId);
      if (result.kind === 'loaded') return result.settings;
      if (result.kind === 'unsupported') return null;
      throw new RoutingFailure(resultText(result));
    },
    saveSettings: async (input) => {
      const result = await rpc.switchServers.updateDecisionSettings({ workspaceId, input });
      if (result.kind === 'saved' || result.kind === 'refused') return result;
      throw new RoutingFailure(resultText(result));
    },
    testSettings: async (input) => {
      const result = await rpc.switchServers.testDecisionSettings({ workspaceId, input });
      if (result.kind === 'tested') return result.outcome;
      throw new RoutingFailure(resultText(result));
    },
  };
}

/**
 * A workspace's message routing: the routing its rooms follow by default, and
 * where Auto-route's decisions come from. The model is the server's; a
 * self-hosted server may let the workspace use its own endpoint.
 */
export function DecisionRoutingSection({ workspaceId }: { workspaceId: string }) {
  return <MessageRoutingSettings host={messageRoutingHost(workspaceId)} />;
}
