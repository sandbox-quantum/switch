import { accountLifecycle } from "./account-lifecycle.ts";
import { agentIdentity } from "./agent-identity.ts";
import { agentRooms } from "./agent-rooms.ts";
import { attachmentNames } from "./attachments.ts";
import { chatMembershipReadAuthority } from "./chat-membership.ts";
import { clientMistakes } from "./client-mistakes.ts";
import {
  endSessions,
  memberErasure,
  retentionWindow,
  streamsCloseOnSignOut,
} from "./data-protection.ts";
import { decisionSettings } from "./decision-settings.ts";
import { followUps } from "./follow-ups.ts";
import { addressedDelivery, unaddressedHistory } from "./agent-messaging.ts";
import { mattermostRoundtrip } from "./mattermost-roundtrip.ts";
import { operationsFrontDoor } from "./operations.ts";
import { organizationMembers } from "./organization-members.ts";
import { organizations } from "./organizations.ts";
import { REPLICA_BUS_FAULT_SCENARIOS } from "./replica-bus-faults.ts";
import { REPLICA_CONNECTION_SCENARIOS } from "./replica-connections.ts";
import { REPLICA_FAULT_SCENARIOS } from "./replica-faults.ts";
import { roomCapture } from "./room-capture.ts";
import { privateChannelRooms } from "./room-visibility.ts";
import { roomGroupPaths } from "./room-groups.ts";
import { roomRename } from "./room-rename.ts";
import { roomSchedules } from "./room-schedules.ts";
import { roomScheduleTools } from "./room-schedule-tools.ts";
import type { FastScenario } from "./scenario.ts";
import { serviceTokenAccess } from "./service-tokens.ts";
import { sessionSteeringAndApprovals } from "./session-steering.ts";
import { workspaceInvites } from "./workspace-invites.ts";
import { zulipSetupChecks } from "./zulip-setup.ts";

/** Every fast-lane scenario. A scenario not listed here does not run. */
export const FAST_SCENARIOS: readonly FastScenario[] = [
  addressedDelivery,
  unaddressedHistory,
  operationsFrontDoor,
  mattermostRoundtrip,
  agentIdentity,
  roomRename,
  roomGroupPaths,
  agentRooms,
  attachmentNames,
  clientMistakes,
  roomCapture,
  followUps,
  organizationMembers,
  organizations,
  accountLifecycle,
  retentionWindow,
  memberErasure,
  endSessions,
  streamsCloseOnSignOut,
  decisionSettings,
  roomSchedules,
  roomScheduleTools,
  privateChannelRooms,
  workspaceInvites,
  zulipSetupChecks,
  serviceTokenAccess,
  chatMembershipReadAuthority,
  sessionSteeringAndApprovals,
  // Last: each stops a replica and waits out a hand-over.
  ...REPLICA_FAULT_SCENARIOS,
  ...REPLICA_CONNECTION_SCENARIOS,
  ...REPLICA_BUS_FAULT_SCENARIOS,
];
