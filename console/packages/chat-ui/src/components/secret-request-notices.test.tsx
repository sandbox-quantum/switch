// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import type {
  ChatAgent,
  ChatMessage,
  ChatSecretRequest,
} from '@switch-console/switch-client/contracts/chats';
import {
  ChatTimeline,
  type TimelineApi,
} from '@switch-console/switch-client/stores/chat-timeline-store';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { type AnswerSecretRequestProps, ChatHostProvider } from '../host';
import { stubChatHost } from '../testing';
import { NO_ENTRANCE } from './chat-entrance';
import { ChatTimelineView } from './chat-timeline';

afterEach(cleanup);

const ASKED =
  'helper asked its owner for a secret. Only Ada can answer, in Switch Console or the dashboard.';
const TOLD = 'Your secret request r_1 was granted; call list_my_secrets.';

const api: TimelineApi = {
  messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
  threadMessages: async () => [],
  upload: async () => {
    throw new Error('No uploads in this test.');
  },
  send: async () => [],
  press: async () => [],
  newId: () => 'req-1',
};

function notice(seq: number, body: string, secretRequest: ChatSecretRequest): ChatMessage {
  return {
    messageId: `m${seq}`,
    seq,
    roomId: 'room-1',
    sentAt: new Date().toISOString(),
    sender: { clientId: 'admin', name: '', kind: 'system', agentId: null, userId: null },
    source: 'switch',
    body,
    format: null,
    threadRootId: null,
    threadReplyCount: 0,
    threadLastReplySeq: null,
    attachments: [],
    clientTxn: null,
    namedAgentIds: [],
    namedUserIds: [],
    mentions: [],
    kickoff: null,
    agentChange: null,
    agentChangeSettled: null,
    secretRequest,
    ui: null,
    uiAnswer: null,
    uiPress: null,
  };
}

const asked = notice(1, ASKED, {
  requestId: 'r_1',
  agentId: 'a1',
  state: 'asked',
  expiresAt: '2099-01-01T00:00:00+00:00',
});
const told = notice(2, TOLD, {
  requestId: 'r_1',
  agentId: 'a1',
  state: 'granted',
  expiresAt: null,
});

function agent(ownedByViewer: boolean): ChatAgent {
  return {
    id: 'a1',
    name: 'helper',
    displayName: null,
    iconUrl: null,
    provider: null,
    alias: null,
    ownerName: 'Ada',
    ownedByViewer,
  };
}

function draw(messages: ChatMessage[], ownedByViewer: boolean, answering: string[] = []) {
  const timeline = new ChatTimeline('room-1', api);
  for (const message of messages) timeline.apply(message);
  const AnswerSecretRequest = (props: AnswerSecretRequestProps) => {
    answering.push(`${props.requestId}:${props.answer?.state ?? 'open'}`);
    return <p>the owner's form</p>;
  };
  render(
    <ChatHostProvider host={stubChatHost({ AnswerSecretRequest })}>
      <ChatTimelineView
        serverId="s"
        timeline={timeline}
        agents={[agent(ownedByViewer)]}
        people={[]}
        activities={[]}
        onReply={() => {}}
        entrance={NO_ENTRANCE}
        direct={false}
      />
    </ChatHostProvider>
  );
}

describe("Switch's notices about a secret request in a chat", () => {
  it("draws the owner the app's form, and folds the answer into it", () => {
    const answering: string[] = [];
    draw([asked, told], true, answering);
    expect(screen.getByText("the owner's form")).toBeInTheDocument();
    expect(answering.at(-1)).toBe('r_1:granted');
    expect(screen.queryByText(/Only Ada can answer/)).toBeNull();
    expect(screen.queryByText(/list_my_secrets|list my secrets/)).toBeNull();
    expect(screen.queryByText(/r_1/)).toBeNull();
  });

  it('draws anyone else a card of who asked and how it ended', () => {
    draw([asked, told], false);
    expect(screen.queryByText("the owner's form")).toBeNull();
    expect(screen.getByText(/asked for a secret/)).toHaveTextContent(
      'helper asked for a secret · owned by Ada'
    );
    expect(screen.getByText(/Given by Ada/)).toBeInTheDocument();
    expect(screen.queryByText(/list_my_secrets|r_1/)).toBeNull();
  });

  it('says who answered when the request is not loaded, never the agent-facing words', () => {
    draw([told], false);
    expect(screen.getByText('Ada gave the secret helper asked for')).toBeInTheDocument();
    expect(screen.queryByText(/list_my_secrets|r_1/)).toBeNull();
  });
});
