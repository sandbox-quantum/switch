/**
 * HTTP client for the in-repo Fake Slack server's `/_control/*` endpoints
 * (`console/tooling-e2e/fake-slack/server.py`).
 */

export interface SlackSimUser {
  id: string;
  name: string;
  real_name: string;
  is_bot: boolean;
}

export interface SlackSimMessage {
  type: string;
  ts: string;
  channel: string;
  user: string;
  bot_id?: string | null;
  text: string;
  blocks: Record<string, unknown>[];
  username?: string | null;
  icon_url?: string | null;
  thread_ts?: string | null;
  reactions?: string[];
  created_at_ms: number;
  updated_at_ms: number;
}

export interface SlackSimStats {
  method_calls: Record<string, number>;
  faults_injected: Record<string, number>;
}

export class SlackSimClient {
  private readonly baseUrl: string;

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl.endsWith('/') ? baseUrl.slice(0, -1) : baseUrl;
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    const response = await fetch(`${this.baseUrl}${path}`, {
      method,
      headers: {
        Accept: 'application/json',
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(15_000),
    });
    if (!response.ok) {
      throw new Error(
        `Fake Slack ${method} ${path} -> ${response.status}: ${(await response.text()).slice(0, 300)}`
      );
    }
    return (await response.json()) as T;
  }

  async health(): Promise<{ ok: boolean; team_id: string; bot_user_id: string }> {
    return this.request('GET', '/_control/health');
  }

  async createUser(username: string, realName?: string): Promise<SlackSimUser> {
    const res = await this.request<{ user: SlackSimUser }>('POST', '/_control/users', {
      username,
      ...(realName ? { real_name: realName } : {}),
    });
    return res.user;
  }

  async postMessage(params: {
    channelId: string;
    userId: string;
    text: string;
    threadTs?: string | null;
  }): Promise<{ ok: boolean; ts: string; message: SlackSimMessage }> {
    return this.request('POST', '/_control/messages', {
      channel_id: params.channelId,
      user_id: params.userId,
      text: params.text,
      ...(params.threadTs ? { thread_ts: params.threadTs } : {}),
    });
  }

  async messages(channelId: string, sinceMs = 0): Promise<SlackSimMessage[]> {
    const res = await this.request<{ messages: SlackSimMessage[] }>(
      'GET',
      `/_control/channels/${encodeURIComponent(channelId)}/messages?since_ms=${sinceMs}`
    );
    return res.messages;
  }

  async injectFault(params: {
    method: string;
    status?: number;
    retryAfter?: number;
    count?: number;
    error?: string;
  }): Promise<void> {
    await this.request('POST', '/_control/fault', {
      method: params.method,
      status: params.status ?? 429,
      retry_after: params.retryAfter ?? 1,
      count: params.count ?? 1,
      error: params.error ?? 'ratelimited',
    });
  }

  async stats(): Promise<SlackSimStats> {
    return this.request('GET', '/_control/stats');
  }
}
