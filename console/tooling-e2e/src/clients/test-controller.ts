import {
  managementErrorCode,
  sleep,
  TEST_CONTROLLER_PLATFORM,
  type AgentEvent,
  type HarnessAgent,
  type ManagedAgentDefinition,
  type SwitchClient,
} from './switch-client.ts';

/**
 * The harness's own agent controller, the only way an agent is acted as.
 *
 * Every agent runs through an agent controller: the server issues no key of
 * an agent's own, and a controller acts for the agents placed on it. So the
 * harness enrolls a controller of its own, the way any machine joins a
 * workspace (an enrollment code from the signed-in user, spent on
 * `POST /v1/management/controllers/enroll` for a long-lived credential, which
 * is exchanged for hour-long access tokens), and creates its agents as
 * managed agents placed on it (`POST /gateway/management/agents`). It then:
 *
 * - acts as each of them on the agent routes with its access token and the
 *   agent named in `X-Switch-Agent-Id` ({@link accessToken}, used by
 *   `SwitchClient`);
 * - receives their events on its own stream, the socket
 *   `/v1/controllers/{id}/connection/ws`, as `agent.event` frames tagged with
 *   the agent, answering every server `ping` with a `pong` carrying each
 *   agent's cursor. The per-agent event routes (`/agents/{id}/notifications`
 *   and the rest) are refused to a controller.
 *
 * It runs nothing: it reports the one provider its agents are defined with
 * installed and signed in, which placing an agent on it needs, and starts no
 * session. Each agent's notifications (what addresses it, as Switch decides,
 * {@link isNotifiable}) wait in an inbox until a scenario takes them.
 *
 * A dropped socket is not reopened: a scenario waiting on it fails, saying why
 * it ended.
 */

/** The provider every test controller's agents are defined with. */
const PROVIDER = 'opencode';

/** Placement refusals that clear once the controller is online, has reported, and is signed in. */
export const NOT_READY_CODES = new Set([
  'controller_offline',
  'provider_not_installed',
  'provider_login_missing',
]);

/** Exchanged again this long before the access token runs out. */
const TOKEN_MARGIN_MS = 5 * 60_000;
/** How long a new placement may be refused as not ready before it is a failure. */
const PLACEMENT_DEADLINE_MS = 30_000;
/** How long an agent placed here may take to be attached to the stream. */
const ATTACH_DEADLINE_MS = 30_000;
const POLL_MS = 100;

/** What another process needs to act for a controller's agents. The credential is a secret. */
export interface SavedController {
  id: string;
  name: string;
  credential: string;
}

/** Whether an agent filtering to what addresses it is handed this event, as Switch decides. */
export function isNotifiable(event: AgentEvent): boolean {
  if (event.type === 'message') return event.payload?.addressed === true;
  if (event.type === 'room_join') return event.payload?.listening === true;
  if (event.type === 'command') return false;
  return event.type.startsWith('task_');
}

export class TestController {
  readonly id: string;
  readonly name: string;
  /** The signed-in user who enrolled it, and owns the agents placed on it. */
  readonly owner: SwitchClient;
  private readonly credential: string;
  private token: { value: string; expiresAtMs: number } | null = null;
  private socket: WebSocket | null = null;
  /** Why its socket ended, once it has. */
  private ended: string | null = null;
  private revision = 0;
  private seq = Date.now();
  private reportTimer: ReturnType<typeof setTimeout> | null = null;
  private readonly cursors: Record<string, number> = {};
  private readonly attached = new Set<string>();
  private readonly inboxes = new Map<string, AgentEvent[]>();
  private readonly gaps: string[] = [];

  private constructor(owner: SwitchClient, saved: SavedController) {
    this.owner = owner;
    this.id = saved.id;
    this.name = saved.name;
    this.credential = saved.credential;
  }

  /** Enroll a new controller as `owner`'s user, in their current workspace. */
  static async enroll(
    owner: SwitchClient,
    params: { name: string; description: string }
  ): Promise<TestController> {
    const code = await owner.createEnrollmentCode();
    const { controllerId, credential } = await owner.enrollController({ code, ...params });
    return new TestController(owner, { id: controllerId, name: params.name, credential });
  }

  /**
   * A controller another process enrolled, from what it saved: it acts for
   * the agents already placed on it, and opens no socket.
   */
  static resume(owner: SwitchClient, saved: SavedController): TestController {
    return new TestController(owner, saved);
  }

  saved(): SavedController {
    return { id: this.id, name: this.name, credential: this.credential };
  }

  /** An access token, exchanged for again when the one held is close to running out. */
  async accessToken(): Promise<string> {
    if (this.token === null || Date.now() > this.token.expiresAtMs - TOKEN_MARGIN_MS) {
      const { accessToken, expiresAtMs } = await this.owner.controllerToken(
        this.id,
        this.credential
      );
      this.token = { value: accessToken, expiresAtMs };
    }
    return this.token.value;
  }

  /**
   * Open its connection and attach its socket, then report its status: once
   * this returns, agents can be placed on it.
   */
  async connect(): Promise<void> {
    if (this.socket !== null) throw new Error(`Test controller ${this.name} is already connected.`);
    const token = await this.accessToken();
    const connection = await this.owner.openControllerConnection(this.id, token, {
      ...this.cursors,
    });
    const socket = this.owner.controllerSocket(this.id, token, connection);
    this.socket = socket;
    this.ended = null;
    await new Promise<void>((resolve, reject) => {
      let attached = false;
      socket.addEventListener('message', (message) => {
        const frame = JSON.parse(String(message.data)) as { event?: unknown; data?: unknown };
        if (frame.event === 'connection_state' && !attached) {
          attached = true;
          const state = (frame.data ?? {}) as { assignment_revision?: unknown };
          if (typeof state.assignment_revision === 'number') {
            this.revision = state.assignment_revision;
          }
          resolve();
        }
        this.onFrame(frame);
      });
      socket.addEventListener('close', (event) => {
        this.ended ??= `closed with ${event.code}${event.reason ? ` (${event.reason})` : ''}`;
        this.socket = null;
        this.stopReporting();
        if (!attached) {
          reject(
            new Error(
              `Test controller ${this.name}'s socket ended before it attached: ${this.ended}`
            )
          );
        }
      });
    });
    await this.report();
  }

  /**
   * Create an agent owned by this controller's owner and placed here. The
   * caller registers its removal, then waits for it with {@link attachment}.
   * A placement refused as not ready yet is asked again for a while: a
   * refused create registers nothing.
   */
  async createAgent(params: { name: string; description: string }): Promise<HarnessAgent> {
    const definition: ManagedAgentDefinition = {
      provider: PROVIDER,
      model: null,
      instructions: '',
      auto_mode: false,
      auto_approve: false,
      directory: null,
    };
    const until = Date.now() + PLACEMENT_DEADLINE_MS;
    for (;;) {
      try {
        const made = await this.owner.createManagedAgent({
          ...params,
          controllerId: this.id,
          definition,
        });
        return { ...made, controller: this };
      } catch (error) {
        const code = managementErrorCode(error);
        if (code === null || !NOT_READY_CODES.has(code) || Date.now() > until) throw error;
        await sleep(1_000);
      }
    }
  }

  /**
   * Wait until `agent` is attached to this controller's stream, from which
   * point every event of its own reaches the stream: a message sent to it
   * before then could start past where its events begin here.
   */
  async attachment(agent: HarnessAgent): Promise<void> {
    const until = Date.now() + ATTACH_DEADLINE_MS;
    while (!this.attached.has(agent.id)) {
      this.ensureOpen();
      if (Date.now() > until) {
        throw new Error(
          `Agent ${agent.name} (${agent.id}) was placed on test controller ${this.name} but ` +
            `never attached to its stream within ${ATTACH_DEADLINE_MS}ms.`
        );
      }
      await sleep(POLL_MS);
    }
  }

  /**
   * Wait for a notification of `agent`'s satisfying `predicate`, taking
   * everything that reached it along the way. Returns `{ match: null, seen }`
   * on timeout rather than throwing, so a caller can report what it did see.
   * Notifications arrive in the order Switch sent them, so what this takes
   * before the match reached the agent before it.
   */
  async waitForNotification(
    agent: HarnessAgent,
    predicate: (event: AgentEvent) => boolean,
    deadlineMs: number
  ): Promise<{ match: AgentEvent | null; seen: AgentEvent[] }> {
    const until = Date.now() + deadlineMs;
    const seen: AgentEvent[] = [];
    const inbox = this.inbox(agent.id);
    for (;;) {
      for (let event = inbox.shift(); event !== undefined; event = inbox.shift()) {
        seen.push(event);
        if (predicate(event)) return { match: event, seen };
      }
      this.ensureOpen();
      if (Date.now() >= until) return { match: null, seen };
      await sleep(POLL_MS);
    }
  }

  /** Every notification of `agent`'s that arrives within `seconds`, and any waiting already. */
  async pollNotifications(agent: HarnessAgent, seconds: number): Promise<AgentEvent[]> {
    const until = Date.now() + seconds * 1000;
    while (Date.now() < until) {
      this.ensureOpen();
      await sleep(POLL_MS);
    }
    return this.inbox(agent.id).splice(0);
  }

  /** Close its socket. Its agents stay placed on it, and it still acts for them. */
  async close(): Promise<void> {
    this.stopReporting();
    const socket = this.socket;
    if (socket === null) return;
    const closed = new Promise<void>((resolve) =>
      socket.addEventListener('close', () => resolve())
    );
    this.ended = 'closed by the harness';
    socket.close(1000);
    await Promise.race([closed, sleep(5_000)]);
    this.socket = null;
  }

  /** Close its socket and revoke it: its credential and tokens stop working. */
  async revoke(): Promise<void> {
    await this.close();
    await this.owner.revokeController(this.id);
  }

  private inbox(agentId: string): AgentEvent[] {
    let inbox = this.inboxes.get(agentId);
    if (inbox === undefined) {
      inbox = [];
      this.inboxes.set(agentId, inbox);
    }
    return inbox;
  }

  private ensureOpen(): void {
    if (this.socket !== null) return;
    const gaps = this.gaps.length > 0 ? `; gaps: ${this.gaps.join(' | ')}` : '';
    throw new Error(
      `Test controller ${this.name} has no socket (${this.ended ?? 'never connected'}), so ` +
        `its agents' events cannot reach the harness${gaps}.`
    );
  }

  private onFrame(frame: { event?: unknown; data?: unknown }): void {
    const data = (frame.data ?? {}) as Record<string, unknown>;
    const agentId = typeof data.agent_id === 'string' ? data.agent_id : null;
    switch (frame.event) {
      case 'ping':
        this.socket?.send(JSON.stringify({ type: 'pong', cursors: this.cursors }));
        return;
      case 'agent.attached':
        if (agentId === null) return;
        this.advance(agentId, data.from_seq);
        if (!this.attached.has(agentId)) {
          this.attached.add(agentId);
          this.reportSoon();
        }
        return;
      case 'agent.event': {
        if (agentId === null) return;
        this.advance(agentId, data.seq);
        const event = data.event as AgentEvent | undefined;
        if (event !== undefined && isNotifiable(event)) this.inbox(agentId).push(event);
        return;
      }
      case 'agent.gap':
        if (agentId === null) return;
        this.gaps.push(`${agentId}: ${String(data.reason)}`);
        if (typeof data.resumed_at === 'number') this.cursors[agentId] = data.resumed_at;
        return;
      case 'agent.detached':
        if (agentId !== null) this.attached.delete(agentId);
        return;
      case 'evicted':
        this.ended = `evicted: ${String(data.code)} (${String(data.reason)})`;
        return;
      case 'refused':
        this.ended = `refused: ${JSON.stringify(data)}`;
        return;
      case 'credential.revoked':
        this.ended = 'its credential was revoked';
        return;
      default:
        // connection_state, agent.rooms, agent.warm, agent.session_command,
        // agent.approval_outcome, assignment.changed, operation.pending: it
        // runs no session, so nothing here acts on them.
        return;
    }
  }

  private advance(agentId: string, seq: unknown): void {
    if (typeof seq === 'number' && seq > (this.cursors[agentId] ?? -1)) {
      this.cursors[agentId] = seq;
    }
  }

  private reportSoon(): void {
    this.report().catch((error: unknown) => {
      console.warn(
        `Test controller ${this.name}'s status report failed: ${error instanceof Error ? error.message : String(error)}`
      );
    });
  }

  private stopReporting(): void {
    if (this.reportTimer !== null) clearTimeout(this.reportTimer);
    this.reportTimer = null;
  }

  /**
   * Its status report: the provider installed and signed in, and the agents
   * attached to its stream running. Sent again before the server's interval
   * is up, while its socket is open.
   */
  private async report(): Promise<void> {
    const now = new Date().toISOString();
    const reportWithinS = await this.owner.reportControllerStatus(
      this.id,
      await this.accessToken(),
      {
        seq: this.seq++,
        observed_at: now,
        controller: { version: 'e2e', protocol: 2, assignment_revision: this.revision },
        machine: {
          platform: TEST_CONTROLLER_PLATFORM,
          disk_free_bytes: 50 * 2 ** 30,
          disk_total_bytes: 100 * 2 ** 30,
          mem_free_bytes: 8 * 2 ** 30,
          mem_total_bytes: 16 * 2 ** 30,
          sessions_running: 0,
          sessions_max: 40,
        },
        providers: [
          {
            provider: PROVIDER,
            installed: true,
            version: 'e2e',
            auth: 'ok',
            auth_source: 'e2e',
            checked_at: now,
          },
        ],
        tools: [],
        agents: [...this.attached].map((agentId) => ({
          agent_id: agentId,
          applied_revision: null,
          process: 'running',
          attached: true,
          sessions: { active: 0, ids: [] },
          restarts_10m: 0,
          oom_kills: 0,
          since: now,
        })),
      }
    );
    this.stopReporting();
    if (this.socket === null) return;
    this.reportTimer = setTimeout(() => this.reportSoon(), (reportWithinS * 1000) / 2);
    this.reportTimer.unref();
  }
}

/**
 * Enroll and connect a test controller as `owner`'s user, its revocation
 * handed to `defer` as soon as it exists, so a failure part way still
 * revokes it.
 */
export async function startTestController(
  owner: SwitchClient,
  params: { name: string; description: string },
  defer: (label: string, run: () => Promise<void>) => void
): Promise<TestController> {
  const controller = await TestController.enroll(owner, params);
  defer(`test controller ${controller.name} (${controller.id})`, () => controller.revoke());
  await controller.connect();
  return controller;
}

/**
 * Create an agent on `controller` and wait for it to be attached there, its
 * deletion (by its owner, by name) handed to `defer` as soon as it exists.
 */
export async function placeAgent(
  controller: TestController,
  params: { name: string; description: string },
  defer: (label: string, run: () => Promise<void>) => void
): Promise<HarnessAgent> {
  const agent = await controller.createAgent(params);
  defer(`agent ${agent.name} (${agent.id})`, () => controller.owner.deleteAgentByName(agent.name));
  await controller.attachment(agent);
  return agent;
}
