import type {
  DeviceLink,
  DeviceLinkStart,
  DeviceLinkTarget,
  OwnDaemon,
  SignalDaemonChecked,
} from '../contracts/device-links';
import {
  type BridgeDetail,
  type ExternalUserSummary,
  type BridgeTypeInfo,
  type BridgeUpdateInput,
  type LinkedIdentity,
  type PendingIdentity,
  type LinkCode,
  type ClaimedAccount,
  type DirectorySearch,
  type UnconfirmedLink,
  type TeamPlacements,
  type DownloadedFile,
  type InstalledApp,
  type DisconnectedApp,
  type ClaimablePlatform,
  type InstallablePlatforms,
  type ChatClaim,
} from '../contracts/messaging';
import type {
  ZulipAccount,
  ZulipAccountChecked,
  ZulipAccountToCheck,
  ZulipBot,
  ZulipBotChecked,
  ZulipServerInfo,
} from '../contracts/zulip-setup';
import { refusalOf } from '../model/refusals';
import type { ChatsClientDeps, ChatsRequest } from './chats-client';
import {
  deviceLinkBody,
  deviceLinkFromJson,
  deviceLinkRefusal,
  deviceLinkStartedFromJson,
  signalDaemonCheckedFromJson,
} from './device-links-wire';
import {
  zulipAccountBody,
  zulipAccountCheckedFromJson,
  zulipAgentBotsBody,
  zulipBotBody,
  zulipBotCheckedFromJson,
  zulipServerBody,
  zulipServerInfoFromJson,
} from './zulip-setup-wire';

/** The workspace's messaging apps: connections and their setup, linking chat accounts, Microsoft Teams placements, and installing Switch's own app. */
export class MessagingClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(path: string, request: ChatsRequest = {}): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  private async none(path: string, request: ChatsRequest): Promise<void> {
    await this.deps.call(path, request);
  }

  async bridges(): Promise<BridgeDetail[] | null> {
    return this.json<BridgeDetail[]>('/collaborations');
  }

  async bridgeTypes(): Promise<BridgeTypeInfo[] | null> {
    return this.json<BridgeTypeInfo[]>('/collaborations/types');
  }

  async createBridge(
    bridgeType: string,
    displayName: string,
    connectionConfig: Record<string, unknown>,
    // Posting true for a platform that doesn't support channel creation returns 400.
    channelCreationEnabled: boolean,
    // Makes it the app new rooms use when none is named.
    setAsDefault: boolean
  ): Promise<BridgeDetail> {
    return this.json<BridgeDetail>('/collaborations', {
      method: 'POST',
      body: {
        bridge_type: bridgeType,
        display_name: displayName,
        connection_config: connectionConfig,
        channel_creation_enabled: channelCreationEnabled,
        set_as_default: setAsDefault,
      },
    });
  }

  /** Slack's create-app page, filled in with the app Switch needs, and its manifest for pasting by hand. */
  async slackOwnAppSetup(): Promise<{
    create_url: string;
    manifest?: Record<string, unknown>;
  }> {
    return this.json('/collaborations/setup/slack');
  }

  /** Whether a Slack app's two tokens work, and its workspace. A refusal says which token is wrong. The check takes
   * several of Slack's calls, so it waits as long as a slow request does. */
  async checkSlackTokens(
    botToken: string,
    appToken: string
  ): Promise<{ workspace_id: string; workspace_name: string; bot_name: string }> {
    return this.json('/collaborations/setup/slack/check', {
      method: 'POST',
      body: {
        bot_token: botToken,
        app_token: appToken,
      },
      slow: true,
    });
  }

  /** A Zulip organization as its server describes itself, and whether Switch works with it. A refusal says why in
   * plain words. */
  async checkZulipServer(serverUrl: string): Promise<ZulipServerInfo> {
    return zulipServerInfoFromJson(
      await this.json<unknown>('/collaborations/setup/zulip/server', {
        method: 'POST',
        body: zulipServerBody(serverUrl),
        slow: true,
      })
    );
  }

  /** Whether a person's Zulip account can make the Switch bot, the person's name and the turn mode. A refusal says
   * what is wrong with the account. The body carries the key: do not log it. */
  async checkZulipAccount(account: ZulipAccountToCheck): Promise<ZulipAccountChecked> {
    return zulipAccountCheckedFromJson(
      await this.json<unknown>('/collaborations/setup/zulip/account', {
        method: 'POST',
        body: zulipAccountBody(account),
        slow: true,
      })
    );
  }

  /** Whether a Zulip bot's email and key work, its owner and the turn mode, and likewise the agent bots owner where
   * one is given. A refusal says what is wrong with the bot or the account. The body carries the keys: do not log
   * it. */
  async checkZulipBot(bot: ZulipBot): Promise<ZulipBotChecked> {
    return zulipBotCheckedFromJson(
      await this.json<unknown>('/collaborations/setup/zulip/check', {
        method: 'POST',
        body: zulipBotBody(bot),
        slow: true,
      })
    );
  }

  async bridgeUsers(bridgeId: string): Promise<ExternalUserSummary[] | null> {
    return this.json<ExternalUserSummary[]>(`/collaborations/${bridgeId}/users`);
  }

  // Union of external (bridged human) users across every bridge. Used by the
  // addressing-policy editor, whose `users` dimension keys off ExternalUser ids.
  async allExternalUsers(): Promise<ExternalUserSummary[] | null> {
    const bridges = await this.bridges();
    if (bridges === null) return null;
    const perBridge = await Promise.all(bridges.map((b) => this.bridgeUsers(b.bridge_id)));
    const byId = new Map<string, ExternalUserSummary>();
    for (const users of perBridge) {
      for (const u of users ?? []) byId.set(u.id, u);
    }
    return [...byId.values()];
  }

  // Throws rather than returning false: a connection created by installing the
  // Switch app is refused here with a 409 saying to disconnect the app instead,
  // and a caller that only sees "it didn't work" would leave the operator
  // clicking Delete at a row that will never go.
  async deleteBridge(bridgeId: string): Promise<{ ok: boolean }> {
    return this.json<{ ok: boolean }>(`/collaborations/${bridgeId}`, { method: 'DELETE' });
  }

  // Stops and starts the app in every server process. What it learned about its
  // platform at start is learned again: a Slack workspace that has since allowed
  // user groups gets one per agent.
  async restartBridge(bridgeId: string): Promise<BridgeDetail> {
    return this.json<BridgeDetail>(`/collaborations/${bridgeId}/restart`, { method: 'POST' });
  }

  // Throws with the server's reason, so a refused switch says why rather than
  // flicking back as if nothing had been asked.
  async updateBridge(bridgeId: string, update: BridgeUpdateInput): Promise<BridgeDetail> {
    return this.json<BridgeDetail>(`/collaborations/${bridgeId}`, {
      method: 'PATCH',
      body: update,
    });
  }

  /** Put new tokens on a connection to the workspace's own app, after the old ones were rotated or leaked. Switch
   * checks them with the platform before saving and restarts the connection with them; a token it won't take is
   * refused with a sentence of its own. The body carries the tokens: do not log it. */
  async replaceBridgeTokens(
    bridgeId: string,
    tokens: Record<string, string>
  ): Promise<BridgeDetail> {
    return this.json<BridgeDetail>(`/collaborations/${bridgeId}`, {
      method: 'PATCH',
      body: { connection_config: tokens },
      slow: true,
    });
  }

  /** Name the account that makes a Zulip connection's agent bots, or with null turn agent bots off. Switch signs in
   * to Zulip as that account before saving, and refuses one it won't take with a sentence of its own. The body
   * carries the key: do not log it. */
  async setZulipAgentBotsOwner(
    bridgeId: string,
    owner: ZulipAccount | null
  ): Promise<BridgeDetail> {
    return this.json<BridgeDetail>(`/collaborations/${bridgeId}`, {
      method: 'PATCH',
      body: zulipAgentBotsBody(owner),
      slow: true,
    });
  }

  async myIdentities(): Promise<LinkedIdentity[]> {
    return this.json<LinkedIdentity[]>('/auth/me/identities');
  }

  async myPendingIdentities(): Promise<PendingIdentity[]> {
    return this.json<PendingIdentity[]>('/auth/me/identities/pending');
  }

  async searchBridgeDirectory(bridgeId: string, query: string): Promise<DirectorySearch> {
    return this.json<DirectorySearch>(
      `/collaborations/${bridgeId}/directory?query=${encodeURIComponent(query)}`
    );
  }

  /** Start linking an account to the signed-in person. */
  async claimBridgeIdentity(
    bridgeId: string,
    person: { external_user_id: string; username: string }
  ): Promise<ClaimedAccount> {
    return this.json<ClaimedAccount>(`/collaborations/${bridgeId}/identities`, {
      method: 'POST',
      body: {
        external_user_id: person.external_user_id,
        username: person.username,
        expects_confirmation: true,
        // Asks Switch to message the account a number to tap as well; a server
        // that sends none ignores it and the code is the way.
        wants_prompt: true,
      },
    });
  }

  /** A fresh code for the signed-in person's link to this account, and a new
   *  message to tap, replacing any issued before. */
  async issueLinkCode(bridgeId: string, identityId: string): Promise<LinkCode> {
    return this.json<LinkCode>(`/collaborations/${bridgeId}/identities/${identityId}/code`, {
      method: 'POST',
      body: { wants_prompt: true },
    });
  }

  /** Stop waiting for the account to confirm. Never unlinks: an older link
   *  being confirmed keeps counting. */
  async cancelLinkRequest(bridgeId: string, identityId: string): Promise<void> {
    await this.json<ClaimedAccount>(
      `/collaborations/${bridgeId}/identities/${identityId}/request`,
      { method: 'DELETE' }
    );
  }

  /** Unlink the signed-in person from this account, and drop any link to it
   *  still waiting. Anyone else linked to it stays linked. */
  async releaseBridgeIdentity(bridgeId: string, identityId: string): Promise<void> {
    await this.json<ClaimedAccount>(`/collaborations/${bridgeId}/identities/${identityId}`, {
      method: 'DELETE',
    });
  }

  async unconfirmedLinks(bridgeId: string): Promise<UnconfirmedLink[]> {
    return this.json<UnconfirmedLink[]>(`/collaborations/${bridgeId}/identities/unconfirmed`);
  }

  /** Stop trusting these older links until each owner confirms theirs. Returns
   *  how many stopped counting. */
  async requireLinkConfirmation(
    bridgeId: string,
    links: readonly UnconfirmedLink[]
  ): Promise<number> {
    const result = await this.json<{ moved: number }>(
      `/collaborations/${bridgeId}/identities/require-confirmation`,
      {
        method: 'POST',
        body: { links: links.map((link) => ({ id: link.id, user_id: link.user_id })) },
      }
    );
    return result.moved;
  }

  /** Make a team the connection's default for new channels, which also turns
   *  channel creation on. Raises the server's reason — the team
   *  is not one Switch is in, the connection is restarting, Microsoft could not
   *  be asked — rather than returning null, so the dialog can say which. */
  async setDefaultTeamsTeam(bridgeId: string, teamId: string): Promise<BridgeDetail> {
    return this.json<BridgeDetail>(`/collaborations/${bridgeId}`, {
      method: 'PATCH',
      body: {
        connection_config: { team_id: teamId },
        channel_creation_enabled: true,
      },
    });
  }

  // Throws, carrying the server's own words: a 404 means this connection is not
  // on the distributed app, 503 that it is not running right now, and 502 that
  // Microsoft refused the call — all of them are read by the panel rather than
  // collapsed into a boolean.
  async teamPlacements(bridgeId: string): Promise<TeamPlacements> {
    return this.json<TeamPlacements>(`/collaborations/${bridgeId}/teams`);
  }

  async addBridgeToTeam(bridgeId: string, teamId: string): Promise<void> {
    return this.none(`/collaborations/${bridgeId}/teams/${encodeURIComponent(teamId)}`, {
      method: 'POST',
    });
  }

  async removeBridgeFromTeam(bridgeId: string, teamId: string): Promise<void> {
    return this.none(`/collaborations/${bridgeId}/teams/${encodeURIComponent(teamId)}`, {
      method: 'DELETE',
    });
  }

  // The app package for a Teams admin to upload by hand, when the app is not in
  // the organisation's catalogue yet. Fetched (rather than a plain link) so the
  // panel can keep the admin on the page and report a failure in place, the
  // same way a template's download does.
  async teamsAppPackage(bridgeId: string): Promise<DownloadedFile> {
    const res = await this.deps.call(`/collaborations/${bridgeId}/teams-package`, {});
    const match = res.headers.get('Content-Disposition')?.match(/filename="?([^"]+)"?/);
    return { blob: await res.blob(), filename: match?.[1] ?? 'switch-teams-app.zip' };
  }

  async installablePlatforms(): Promise<InstallablePlatforms> {
    const res = await this.json<{
      platforms: string[];
      claimable?: ClaimablePlatform[];
      linkable?: string[];
    }>('/messaging-apps');
    return Object.assign([...res.platforms], {
      claimable: res.claimable ?? [],
      linkable: res.linkable ?? [],
    });
  }

  /** Starts linking a phone to `platform` on the daemon `target` names: Switch's own, the workspace's own, or the one
   * an own connection already uses. The server waits for the daemon to make a code, so this waits as long as a slow
   * request does. A refusal the person can act on (another link under way, too many this hour, the daemon refusing)
   * comes back as such, with when to try again where the server says; anything else throws. */
  async beginMessagingAppLink(
    platform: string,
    target: DeviceLinkTarget
  ): Promise<DeviceLinkStart> {
    let res: Response;
    try {
      res = await this.deps.call(linksPath(platform), {
        method: 'POST',
        body: deviceLinkBody(target),
        slow: true,
      });
    } catch (error) {
      const refused = refusalOf(error);
      const start = refused === null ? null : deviceLinkRefusal(refused.status, refused.body);
      if (start !== null) return start;
      throw error;
    }
    return {
      kind: 'started',
      link: deviceLinkStartedFromJson(await res.json(), res.headers.get('date')),
    };
  }

  /** Where a link has got to: waiting for its scan, linked (with the account, or the new connection and the phone's
   * confirmation), or ended. */
  async messagingAppLink(platform: string, linkId: string): Promise<DeviceLink> {
    return deviceLinkFromJson(
      await this.json<unknown>(`${linksPath(platform)}/${encodeURIComponent(linkId)}`)
    );
  }

  async cancelMessagingAppLink(platform: string, linkId: string): Promise<void> {
    await this.none(`${linksPath(platform)}/${encodeURIComponent(linkId)}`, { method: 'DELETE' });
  }

  /** Whether a workspace's own signal-cli daemon answers, its version and accounts. A refusal says why in plain words.
   * Switch waits a while for a daemon that doesn't answer before saying so, so this waits as long as a slow request
   * does: the usual wait could give up first and blame Switch instead. */
  async checkSignalDaemon(daemon: OwnDaemon): Promise<SignalDaemonChecked> {
    return signalDaemonCheckedFromJson(
      await this.json<unknown>('/collaborations/setup/signal/check', {
        method: 'POST',
        body: { daemon_url: daemon.daemonUrl, daemon_secret: daemon.daemonSecret },
        slow: true,
      })
    );
  }

  async installedApps(): Promise<InstalledApp[]> {
    const res = await this.json<{ installs: InstalledApp[] }>('/messaging-apps/installs');
    return res.installs;
  }

  // Answers with a URL rather than redirecting, because the install has to begin
  // in a top-level window on the platform's own domain — a redirect returned to
  // this fetch would be followed by the fetch.
  async beginAppInstall(platform: string): Promise<string> {
    const res = await this.json<{ authorize_url: string }>(`/messaging-apps/${platform}/install`, {
      method: 'POST',
    });
    return res.authorize_url;
  }

  async beginChatClaim(platform: string): Promise<ChatClaim> {
    return this.json<ChatClaim>(`/messaging-apps/${platform}/claim`, { method: 'POST' });
  }

  // Throwing, because 502 here means the platform refused to revoke, nothing was
  // destroyed, and trying again is the right next move — all of which is in the
  // message and none of which survives a boolean.
  async disconnectApp(installId: string): Promise<DisconnectedApp> {
    return this.json<DisconnectedApp>(`/messaging-apps/installs/${installId}`, {
      method: 'DELETE',
    });
  }
}

function linksPath(platform: string): string {
  return `/messaging-apps/${encodeURIComponent(platform)}/links`;
}
