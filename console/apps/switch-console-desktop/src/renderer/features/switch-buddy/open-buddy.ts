import { focusComposerWhenOpened } from '@switch-console/chat-ui/components/chat-composer';
import { introduceChat } from '@switch-console/chat-ui/components/chat-entrance';
import type { ChatSummary } from '@switch-console/switch-client/contracts/chats';
import {
  buddyHandoffRequestId,
  buddyHandoffSpace,
  buddyRestartedHandoffRequestId,
} from '@switch-console/chat-ui/model/buddy-setup-step';
import {
  BUDDY_PRESET_CHATS,
  BUDDY_WELCOME_CHAT_NAME,
  buddyChannelOpener,
  buddyPresetChatGreeting,
  buddyPresetChatRequestId,
  buddyWelcomeMessage,
  isBuddyWelcomeChatName,
} from '@switch-console/chat-ui/model/buddy-welcome-message';
import { chatsStore, chatTitler } from '@renderer/features/chats/stores/chats';
import { bridgePlatformLabel } from '@renderer/lib/components/bridge-platform';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { appState } from '@renderer/lib/stores/app-state';
import type { RemoteBridge } from '@shared/core/switch-servers/switch-servers';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { rememberBuddyChat } from './buddy-chat';
import { firstNameOf } from './buddy-identity';
import { buddyIntroStore } from './buddy-intro-store';
import { buddyPerson } from './buddy-person';

/** What the buddy's first chat is called, as on the board; it keeps it. */
export const BUDDY_CHAT_NAME = BUDDY_WELCOME_CHAT_NAME;

export { buddyHandoffRequestId, buddyRestartedHandoffRequestId };

/** The buddy's chat, and whether this open made it rather than found it. */
type FoundBuddyChat = { chat: ChatSummary; made: boolean };

/** The buddy chats being found or made, by server and agent: one at a time each. */
const finding = new Map<string, Promise<FoundBuddyChat>>();

/**
 * The buddy's chat to open: the one named Welcome! (or legacy Welcome), else
 * its newest direct chat; a new Welcome! chat (along with the four preset
 * topic chats seeded beneath it) only when it has none. Opening the buddy
 * again — replaying onboarding, a second Start — lands in the same chat
 * rather than adding one each time, and never resurrects a deleted preset.
 *
 * Two opens at once share one look, so they cannot each find no chat and
 * each make one: the setup dialog's success and the buddy's page noticing it
 * now exists both open it in the same moment.
 */
function buddyChat(
  serverId: string,
  agent: { agentId: string; name: string }
): Promise<FoundBuddyChat> {
  const key = `${serverId}\u0000${agent.agentId}`;
  const running = finding.get(key);
  if (running) return running;
  const found = findOrMakeBuddyChat(serverId, agent).finally(() => finding.delete(key));
  finding.set(key, found);
  return found;
}

async function seedBuddyPresetChats(
  serverId: string,
  agent: { agentId: string; name: string }
): Promise<void> {
  // Seed in reverse sidebar order before Welcome! so the newest-first list
  // places Welcome! at the top followed by the presets in display order.
  for (const preset of [...BUDDY_PRESET_CHATS].reverse()) {
    try {
      const chat = await rpc.chats.create({
        serverId,
        agentIds: [agent.agentId],
        name: preset.name,
        requestId: buddyPresetChatRequestId(agent.agentId, preset.key),
        greeting: buddyPresetChatGreeting(preset, { agentName: agent.name }),
        preset: true,
      });
      rememberBuddyChat(serverId, chat.roomId, agent.agentId, Date.now());
      chatsStore.add(serverId, chat);
      chatTitler.created(chat, true);
    } catch {
      // A preset seeding hiccup should never block opening Welcome!.
    }
  }
}

async function findOrMakeBuddyChat(
  serverId: string,
  agent: { agentId: string; name: string }
): Promise<FoundBuddyChat> {
  const agentId = agent.agentId;
  const direct = (await rpc.chats.list(serverId)).filter(
    (chat) =>
      chat.channelType === 'direct' &&
      // A chat continued in a messaging app is not the Welcome chat.
      chat.bridgeType === null &&
      chat.agents.some((member) => member.id === agentId)
  );
  const existing = direct.find((chat) => isBuddyWelcomeChatName(chat.name)) ?? direct[0];
  if (existing) {
    rememberBuddyChat(serverId, existing.roomId, agentId, Date.now());
    return { chat: existing, made: false };
  }
  await seedBuddyPresetChats(serverId, agent);
  const chat = await rpc.chats.create({
    serverId,
    agentIds: [agentId],
    name: BUDDY_CHAT_NAME,
    // Fresh id each time: if the person deleted an earlier Welcome! chat, a
    // fixed id would collide with it and be refused (403).
    requestId: crypto.randomUUID(),
    // Said by the buddy as it joins the chat, in place of its usual line.
    greeting: buddyWelcomeMessage({
      firstName: firstNameOf(buddyPerson(serverId).name),
      agentName: agent.name,
    }),
  });
  rememberBuddyChat(serverId, chat.roomId, agentId, Date.now());
  chatsStore.add(serverId, chat);
  // Named here, so its first message does not rename it.
  chatTitler.created(chat, true);
  return { chat, made: true };
}

/**
 * Opens the person's buddy's page, in its chat. When the chat cannot
 * be had the agent's page still opens, and a toast says why.
 *
 * `entrance` is how its first message appears: said a paragraph at a time on
 * arriving from first run, as the dashboard brings buddy's welcome in (held
 * while the Free Beta notice that may open then is up); sliding in when the
 * chat is arrived at from elsewhere; at once where it is already on screen
 * (the buddy's page before it existed draws the same message). Only a chat
 * made by this open has an entrance: one found already holds messages the
 * person may have read elsewhere (the dashboard's Welcome! chat), and they
 * are drawn at once rather than said again.
 */
export async function openBuddyChat(
  serverId: string,
  agent: { agentId: string; name: string },
  entrance: 'typed' | 'slide-in' | 'in-place'
): Promise<void> {
  let roomId: string | null = null;
  try {
    const { chat, made } = await buddyChat(serverId, agent);
    roomId = chat.roomId;
    focusComposerWhenOpened(roomId);
    if (made && entrance === 'typed') introduceChat(roomId, 'agent-typed');
    if (made && entrance === 'slide-in') introduceChat(roomId, 'agent');
  } catch (cause) {
    toast({
      title: 'Could not open the chat with switch-buddy',
      description: failureText(cause, 'Switch did not answer.'),
      variant: 'destructive',
    });
  }
  appState.navigation.navigate('managedAgent', {
    serverId,
    agentId: agent.agentId,
    name: agent.name,
    ...(roomId ? { roomId } : {}),
  });
}

/**
 * Starts a new chat with the buddy, `text` its first message, as if typed
 * there, and opens it. The chat is named from that message. The message goes
 * through the chat's own timeline, which holds it until the server takes it:
 * it shows there as sending, and a send that fails stays in the chat with
 * Retry, as one typed there would. A buddy that is starting or offline reads
 * it when it is up.
 *
 * Raises when the chat cannot be made, before anything is sent or opened, so
 * the caller can keep the text rather than lose it.
 */
export async function askBuddy(
  serverId: string,
  agent: { agentId: string; name: string },
  text: string
): Promise<void> {
  const chat = await rpc.chats.create({
    serverId,
    agentIds: [agent.agentId],
    name: null,
    requestId: crypto.randomUUID(),
    greeting: null,
  });
  rememberBuddyChat(serverId, chat.roomId, agent.agentId, Date.now());
  chatsStore.add(serverId, chat);
  chatTitler.created(chat, false);
  const roomId = chat.roomId;
  chatsStore.timelines.get(serverId, roomId).send({
    body: text,
    threadRootId: null,
    mentionAgentIds: [],
    mentionUserIds: [],
    mentionSpans: [],
    files: [],
    requestId: null,
  });
  void chatTitler.sent(serverId, roomId, text);
  focusComposerWhenOpened(roomId);
  // Your message slides in as the chat opens, and the buddy's answer when it comes.
  introduceChat(roomId, 'own-and-agent');
  appState.navigation.navigate('managedAgent', {
    serverId,
    agentId: agent.agentId,
    name: agent.name,
    roomId,
  });
}

/**
 * Where the first run ends: the buddy's chat once it exists, else its page,
 * which waits for an AI provider. Skipping the buddy there also keeps its
 * pop-up away for the rest of this launch: it was just declined.
 */
export async function openBuddyAfterOnboarding(
  serverId: string,
  agent: { agentId: string; name: string } | null
): Promise<void> {
  if (agent) {
    await openBuddyChat(serverId, agent, 'typed');
    return;
  }
  buddyIntroStore.skipped();
  appState.navigation.navigate('switchBuddy', { serverId });
}

/** The handoffs under way, by request id: one at a time each. */
const handingOff = new Map<string, Promise<ChatSummary>>();

type HandoffBridge = Pick<RemoteBridge, 'id' | 'type'>;

function buddyHandoff(serverId: string, agentId: string, bridge: HandoffBridge, requestId: string) {
  return {
    serverId,
    agentIds: [agentId],
    name: null,
    bridgeId: bridge.id,
    requestId,
    greeting: buddyChannelOpener(
      firstNameOf(buddyPerson(serverId).name),
      bridgePlatformLabel(bridge.type),
      buddyHandoffSpace(bridge.type)
    ),
  };
}

/** Makes the person's private Slack or Discord channel with their buddy, or opens their Teams chat with the Switch app, the buddy opening it. */
export function continueBuddyInChannel(
  serverId: string,
  agent: { agentId: string },
  bridge: HandoffBridge,
  requestId: string
): Promise<ChatSummary> {
  const params = buddyHandoff(serverId, agent.agentId, bridge, requestId);
  const running = handingOff.get(params.requestId);
  if (running) return running;
  const made = rpc.chats
    .create(params)
    .then((chat) => {
      chatsStore.add(serverId, chat);
      return chat;
    })
    .finally(() => handingOff.delete(params.requestId));
  handingOff.set(params.requestId, made);
  return made;
}

/**
 * The buddy's channel on this connection when a hand-off was started
 * there, finishing it if it was cut short; null when none was. Never makes one.
 *
 * When the first hand-off was made for an account no longer linked, the one
 * started again for the account linked now (`accountIds`, the person's
 * accounts on the bridge) is the answer, if there is one; else the server's
 * refusal stands, for the person to start again.
 */
export async function resumeBuddyInChannel(
  serverId: string,
  agentId: string,
  bridge: HandoffBridge,
  accountIds: string[]
): Promise<ChatSummary | null> {
  try {
    return await resumeHandoff(
      serverId,
      agentId,
      bridge,
      buddyHandoffRequestId(agentId, bridge.id)
    );
  } catch (cause) {
    if (!isChatApiError(cause, 'LINKED_ACCOUNT_CHANGED') || accountIds.length !== 1) throw cause;
    const restarted = await resumeHandoff(
      serverId,
      agentId,
      bridge,
      buddyRestartedHandoffRequestId(agentId, bridge.id, accountIds[0])
    );
    if (restarted === null) throw cause;
    return restarted;
  }
}

async function resumeHandoff(
  serverId: string,
  agentId: string,
  bridge: HandoffBridge,
  requestId: string
): Promise<ChatSummary | null> {
  try {
    const chat = await rpc.chats.create({
      ...buddyHandoff(serverId, agentId, bridge, requestId),
      resumeOnly: true,
    });
    chatsStore.add(serverId, chat);
    return chat;
  } catch (cause) {
    if (isChatApiError(cause, 'NO_SUCH_OPERATION')) return null;
    throw cause;
  }
}

function isChatApiError(cause: unknown, apiCode: string): boolean {
  return (
    cause instanceof RpcError &&
    cause.code === 'ChatApiError' &&
    cause.stringField('apiCode') === apiCode
  );
}
