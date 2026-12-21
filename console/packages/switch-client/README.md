# @switch-console/switch-client

A client for Switch's gateway with no UI: what a web or desktop app needs to
show Switch rooms and take part in them. Switch Console, the web dashboard and
plug-ins' web apps (the design playground) all use it; there is no other
implementation of these calls.

The chats, rooms, agents and plug-ins the server answers are parsed against the
zod contracts in `src/contracts/` before the app sees them; a reply that
does not match is an error, not a quiet gap. The rest (agent management,
cloud machines, templates, skills, library resources, messaging apps, connectors, workspace and account, room
settings) is
typed in `src/contracts/` but not yet checked.

## Installing

Outside this repo, install `@sandboxaq/switch-client` from the file attached
to its GitHub release, by the file's address:

```sh
npm install https://github.com/sandbox-quantum/switch/releases/download/switch-client-v0.2.0/sandboxaq-switch-client-0.2.0.tgz
```

(with pnpm or yarn, `pnpm add` / `yarn add` the same address). Then import by
the same paths the repo uses, under the package's name
(`@sandboxaq/switch-client/client/rooms-client`). It ships ES modules with
their types; `zod` and `mobx` come as its dependencies. The repository is
public, so installing needs no login.

Inside the repo, the dashboard and Switch Console use the sources directly, as `@switch-console/switch-client/...`, and nothing needs
building.

Releasing it: `pnpm build` writes the package to `dist/package` with its
public name and the version in `package.json`, and a tag
`switch-client-v<version>` attaches it, packed, to a GitHub release for that
tag (`.github/workflows/switch-client-release.yml`).

## Calling the gateway

Every client takes a `call(path, request)` that reaches a gateway route as the
signed-in person and throws for a refusal. Paths are relative to the gateway
(`/chats`, `/auth/session`).

- In a page served on Switch's own address (the dashboard, a plug-in's web
  app behind a proxy forwarding `/gateway`), use `browserGateway({ base: '/gateway', headers })`
  from `client/browser-gateway`. It signs in with the browser's cookie and
  throws a `GatewayRequestError` (`kind`: `network`, `unauthorized`, `http`;
  `status`; `apiCode` for a coded refusal such as `NOT_A_MEMBER`).
- Switch Console's main process brings its own `call`, through its stored
  sign-in.

Apps served from another address cannot sign in yet: the gateway only accepts
its own cookie, from its own origins.

## What you can do

`SessionClient` (`client/session-client`)

- `authConfig()`: which ways of signing in the server offers.
- `session()`: who is signed in, their workspaces and which one this session
  is in; null when nobody is.
- `signIn(email, password)`, `signOut()`, `selectWorkspace(id)`.
- `oidcLoginPath(provider, next)`: where to send the browser for single
  sign-on.

`ChatsClient` (`client/chats-client`), for one kind of room

- Constructed with `roomKind`: the client app's own kind of room (a lowercase
  slug, such as `design`), or null for ordinary chats. It lists, streams and
  creates only rooms of that kind. Asked for a kind, a server that predates
  room kinds is refused with an error rather than shown as having none.
- Rooms: `listChats()`, `listArchivedChats()`, `createChat({...})`
  (`followUps: false` starts it with only messages that name an agent reaching
  one), `renameChat`, `archiveChat`, `unarchiveChat`.
- Messages: `fetchChatMessages(roomId, { beforeSeq, limit })` pages back from
  the newest; `fetchThreadMessages`; `sendChatMessage`; `uploadChatAttachment`;
  `fetchChatMedia`; `pressChatCard`.
- People and agents: `listChatMembers`, `addChatMember`, `removeChatMember`,
  `listWorkspaceMembers(workspaceId)`; `addChatAgent`, `removeChatAgent`,
  `listAgentCandidates` (the agents the person may add).
- Read position: `markChatRead(roomId, seq)`; each `ChatSummary` carries
  `unreadCount` and `lastMessage`.
- Agent activity: `fetchRoomActivity`, `sendChatControl`,
  `answerChatApproval`.
- `chatEventsPath(after, roomKind)` and `activityEventsPath(roomKind)`: the
  routes the two live streams open.

`AgentDirectory` (`client/agent-directory`)

- `listAgents()`: the workspace's agents the person can see, every page.
- `agentNamed(name)`: one of them by its unique name, or an error.
- `listEntries()`: the same agents in full, as an agent list shows them,
  with what the person may do and where each runs; `get(agentId)`: one in
  full.
- `registerKnown`, `registerOther`, `rename`, `delete`; `setDisplayName`,
  `setDescription`, `setIcon`, `setOptions`, `setAddressingPolicy`
  (`OWNER_ONLY_POLICY` in `contracts/addressing`), `setMidTurnDelivery`,
  `setCanManageAgents`; `knownTypes`, `avatarSettings`, `iconChoices`.

`RoomsClient` (`client/rooms-client`), the workspace's rooms

- `list({ includeArchived, search })`: every room the person may read, with
  what they may do in each; `get(roomId)`: one in full.
- `create({...})`, `addAgents`, `removeAgent`, and `agentCandidates(roomId)`:
  the agents the person may bring in (null from a server that cannot say).
- Types in `contracts/rooms`.

`RoomGroupsClient` (`client/room-groups-client`): `list`, `create`, `update`,
`delete`, and `assignRooms` to file many rooms at once.

`ManagementClient` (`client/management-client`), agent management

- `providers()`: the providers Switch runs; `controllers()`: the person's
  machines, with what each last reported; `createEnrollmentCode`,
  `updateController`, `revokeController`.
- `managedAgents()`, `managedAgent(id)`, `createManagedAgent`,
  `updateManagedAgent`; `createOperation` and `operations(controllerId)` for
  what is sent to a machine.
- A machine's logins: `providerLogins`, `removeProviderLogin`,
  `startBrowserSignIn`, `sendSignInCode`.
- What an admin sees: `workspaceDevices()`, and for an organization admin
  `organizationDevices()`, `removeOrganizationDevice`,
  `unmanageOrganizationAgent`.
- The person's Switch Cloud machine: `cloudMachines()`,
  `cloudMachineLifecycle`, `updateCloudMachine` (types in
  `contracts/cloud-machines`).
- Types in `contracts/management`; the provider support the server lists in
  `contracts/providers`. A management route refuses with
  `{"error": {"code", "message"}}`, and the organization and Switch Cloud
  routes with the gateway's `{"detail", "code"}`, so an app's `call` reads
  both.

`PluginsClient` (`client/plugins-client`): `plugins()`, `plugin(slug)`,
`manifest`, `install`, `replace`, `rotateSecret`, `remove`, and `runAction`
for a plug-in's actions (types in `contracts/plugins`).

`TemplateLibraryClient` (`client/template-library-client`): the saved
templates, `list`, `get`, `create`, `update`, `delete`, `content` (the stored
document as uploaded) and `validate`. `createTemplatesClient`
(`client/templates-client`) runs one; its `call` answers a refusal rather than
raising it, since a refused run explains itself.

`SkillsClient` (`client/skills-client`): the Library (`list`, `get`,
`create`, `update`, `delete`, `duplicate`, `share`, `unshare`), importing
(`import`, `reimport`: a preview first, then `confirm`), the workspace's
sharing setting and removals, and an agent's skills (`agentSkills`,
`attachToAgent`, `detachFromAgent`). An upload is marked `slow` on its
request, so an app can wait longer for it.

`ResourcesClient` (`client/resources-client`): the library's reference
types, references, documents and packages (list, get, create, update,
delete each), the rooms each is attached to (`rooms(kind, id)`), and a
package's members. Types in `contracts/resources`.

`MessagingClient` (`client/messaging-client`): the workspace's messaging
apps (connections, their setup and restarts), linking a person's chat
accounts, Microsoft Teams placements and its app package, installing or
claiming Switch's own app, and linking a phone as a device of an account
(Signal), on Switch's daemon or a workspace's own. Types in
`contracts/messaging` and `contracts/device-links`.

`ConnectorsClient` (`client/connectors-client`): a person's and the
workspace's service connections and the grants made from them, the connector
apps the server's operator or an organization sets up, custom connectors, who
uses a connector, and agent secrets (sealed in the browser with
`model/seal-secret`). Types in `contracts/connectors` and
`contracts/agent-secrets`; a refused connector app save names its field
through `refusedConnectorAppField`.

`WorkspaceClient` (`client/workspace-client`): the workspace and its
organization as their settings pages run them: members and roles,
invitations and invite links, workspaces, organization services and
guardrails, data retention, private-channel rooms, erasing a person, usage
and budgets, Auto-route settings and the default routing, API keys, and the
ecosystem graph. Types in `contracts/workspace`.

`AccountClient` (`client/account-client`): the signed-in person as the
dashboard runs them: signing in, up and out, the session and switching
workspace, their invitations, email confirmation, the license and team
survey, support requests, test-account resets, and leaving or deleting the
account. Types in `contracts/account` and `contracts/onboarding`. It overlaps
`SessionClient`, which the design playground uses with checked contracts; the two
are to become one.

A refusal reads the same whatever an app's `call` raises: `refusalOf`
(`model/refusals`) gives its status, `detail` and whole answer.

`createRoomSettingsClient` (`client/room-settings-client`), one room's settings

- The room as its settings show it (`getRoom`), with what the person may do
  there; `updateRoom`, `syncRoomName`, `setGroup`, `setArchived`,
  `deleteRoom`.
- Routing: `setRouting`, `setTriageAgent`. Roles: `createRole`, `updateRole`,
  `deleteRole`. Schedules: `listSchedules`, `createSchedule`,
  `updateSchedule`, `setSchedulePaused`, `deleteSchedule`.
- Attached references, documents and packages: `listResources`,
  `listLibrary`, `setResourceAttached`, `getDocument`. Linked rooms:
  `listLinkedRooms`, `addLinkedRoom`, `removeLinkedRoom`.
- What each agent runs with in the room: `setAgentRoomSettings`.
- Its types are in `contracts/room-settings`.

## Stores

For an app that wants the conversation already held for it, the stores the
Switch chat UI draws from are here too (mobx observables, so a React app
reads them with `mobx-react-lite`'s `observer`):

- `ChatsStore` (`stores/chats-store`): the chat list, unread counts, and one
  `ChatTimeline` per room (`stores/chat-timeline-store`): messages with
  paging back, sends that show at once and are retried safely with the same
  request id, threads, and card presses.
- `AgentActivities` (`stores/chat-activity-store`): each agent's turns in a
  room, their steps joined under the message that started them
  (`model/activity-join`), and the approvals they ask for.
- `model/tool-presentation`: a tool call as a person reads it (a verb, a
  target such as a file or a command).
- `model/failures`: how an app reads its own errors as kinds the stores act
  on (`configureFailures`).

## What you receive, live

`ChatStream` (`client/chat-stream`) follows the chat event stream: every
message (`sink.message`), every change to a room's summary (`sink.summary`), a
room the person left or lost (`sink.removed`), and the stream's state
(`connecting`, `catching-up`, `live`, `offline`). It reconnects on its own,
resuming each room from the last message it delivered, so nothing is missed or
repeated across a drop.

`ChatActivityStream` (`client/activity-stream`) follows agent activity: the
steps of each agent's turn and the approvals it asks for. It has no resume
point, so on every reconnect it asks the app to reload activity
(`sink.resync`).

Both take an `open(…)` that opens the stream's route (`chatEventsPath`,
`activityEventsPath`; `browserFeed` from `client/browser-gateway` opens it
from a page on Switch's address) and timers, so they run the same in a browser, in
Electron's main process and in tests.
