import { z } from 'zod';
import {
  type AppsRolloutOverview,
  type CreateSetupAgentResponse,
  type HiddenOfficialApp,
  type InstalledApp,
  type App,
  type AppActionRun,
  type AppDraft,
  type AppManifest,
  type AppVersion,
  type AppVersionList,
  appsRolloutOverviewSchema,
  createSetupAgentResponseSchema,
  hiddenOfficialAppSchema,
  installedAppSchema,
  appActionRunSchema,
  appDraftSchema,
  appSchema,
  appVersionListSchema,
  appVersionSchema,
} from '../contracts/apps';
import type { ChatsClientDeps } from './chats-client';

const appPath = (slug: string) => `/apps/${encodeURIComponent(slug)}`;
const versionPath = (slug: string, version: number) => `${appPath(slug)}/versions/${version}`;

/**
 * The apps installed in the workspace: listing, installing, changing and
 * removing them, their stores' secrets, running their actions, and the
 * versions of the ones Switch hosts.
 */
export class AppsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  /** Every app installed in the workspace. */
  async apps(): Promise<App[]> {
    return z
      .object({ apps: z.array(appSchema) })
      .parse(await (await this.deps.call('/apps', {})).json()).apps;
  }

  /** One installed app, with its settings and its actions' inputs; a 404 when it is not installed. */
  async app(slug: string): Promise<App> {
    return appSchema.parse(await (await this.deps.call(appPath(slug), {})).json());
  }

  /** The manifest a app was installed from, to change and install again. */
  async manifest(slug: string): Promise<AppManifest> {
    return (await (
      await this.deps.call(`${appPath(slug)}/manifest`, {})
    ).json()) as AppManifest;
  }

  /** Installs a app; one with a store answers the secret it shares with Switch, this once. */
  async install(manifest: AppManifest): Promise<InstalledApp> {
    return installedAppSchema.parse(
      await (await this.deps.call('/apps', { method: 'POST', body: manifest })).json()
    );
  }

  /**
   * Changes a app to `manifest`. It keeps its id, its items and its
   * store's secret; one given a store answers a new secret, this once.
   */
  async replace(slug: string, manifest: AppManifest): Promise<InstalledApp> {
    return installedAppSchema.parse(
      await (await this.deps.call(appPath(slug), { method: 'PUT', body: manifest })).json()
    );
  }

  /**
   * Changes the name, description and tile colour a app is shown with,
   * for an admin or whoever made it; they stay as versions are made live. A
   * null description takes it away, a null colour is the package's own. Also
   * for one not installed yet.
   */
  async changeDetails(
    slug: string,
    details: { name: string; description: string | null; color: string | null }
  ): Promise<void> {
    await this.deps.call(appPath(slug), { method: 'PATCH', body: details });
  }

  /** Fills in what the app asks the workspace for, by key; an empty text empties one. */
  async fillSetup(slug: string, values: Record<string, string>): Promise<void> {
    await this.deps.call(`${appPath(slug)}/setup`, { method: 'PUT', body: { values } });
  }

  /** The app's cover image; a 404 where it has none. */
  async cover(slug: string): Promise<Blob> {
    return (await this.deps.call(`${appPath(slug)}/cover`, {})).blob();
  }

  /** Gives the app a cover image: a PNG, a JPEG or a WebP of at most 2 MB. */
  async setCover(slug: string, image: Blob): Promise<void> {
    const formData = new FormData();
    formData.append('image', image, image instanceof File ? image.name : 'cover');
    await this.deps.call(`${appPath(slug)}/cover`, { method: 'PUT', formData });
  }

  /** Shows the app with no cover image: its tile's colour instead. */
  async removeCover(slug: string): Promise<void> {
    await this.deps.call(`${appPath(slug)}/cover`, { method: 'DELETE' });
  }

  /** A new secret for the app's store, shown this once; the old one stops working. */
  async rotateSecret(slug: string): Promise<InstalledApp> {
    return installedAppSchema.parse(
      await (await this.deps.call(`${appPath(slug)}/secret`, { method: 'POST' })).json()
    );
  }

  /**
   * Removes a app the workspace installed, with every item it keeps in a
   * room, or the versions of one not installed yet; one the server's
   * configuration declares stays.
   */
  async remove(slug: string): Promise<void> {
    await this.deps.call(appPath(slug), { method: 'DELETE' });
  }

  /**
   * Uploads a package (a zip with `app.json` at its top and the built web
   * app under `ui/`) as the next version of the app its manifest names.
   * Nothing live changes: the version is a draft until it is made live.
   */
  async publishPackage(file: Blob, note?: string): Promise<AppVersion> {
    const formData = new FormData();
    formData.append('package', file, file instanceof File ? file.name : 'package.zip');
    if (note) formData.append('note', note);
    return appVersionSchema.parse(
      await (
        await this.deps.call('/apps/packages', { method: 'POST', formData, slow: true })
      ).json()
    );
  }

  /** A app's versions, newest first, and which is live; also for a slug with no app installed yet. */
  async versions(slug: string): Promise<AppVersionList> {
    return appVersionListSchema.parse(
      await (await this.deps.call(`${appPath(slug)}/versions`, {})).json()
    );
  }

  /**
   * Serves `version` to everyone in the workspace: installs the app from
   * that version's manifest, or changes the installed one to it. Going back
   * to an older version is this too. Answers as an install does, with the
   * store's secret where this made one, this once.
   */
  async makeLive(slug: string, version: number): Promise<InstalledApp> {
    return installedAppSchema.parse(
      await (await this.deps.call(`${versionPath(slug, version)}/live`, { method: 'POST' })).json()
    );
  }

  /** Deletes a version that is not live; the live one is refused. */
  async deleteVersion(slug: string, version: number): Promise<void> {
    await this.deps.call(versionPath(slug, version), { method: 'DELETE' });
  }

  /** The slugs with versions uploaded and no app installed yet, those the signed-in person manages. */
  async drafts(): Promise<AppDraft[]> {
    return z
      .object({ drafts: z.array(appDraftSchema) })
      .parse(await (await this.deps.call('/apps/drafts', {})).json()).drafts;
  }

  /**
   * Runs one of a app's actions with `params`, as the signed-in person,
   * and answers the rooms it made. It runs as a whole: on a failure nothing it
   * would have made is left behind.
   */
  async runAction(
    slug: string,
    action: string,
    params: Record<string, unknown>
  ): Promise<AppActionRun> {
    return appActionRunSchema.parse(
      await (
        await this.deps.call(`${appPath(slug)}/actions/${encodeURIComponent(action)}`, {
          method: 'POST',
          body: { params },
        })
      ).json()
    );
  }

  /** Official catalog apps hidden from this workspace (workspace admins). */
  async hiddenOfficialApps(): Promise<HiddenOfficialApp[]> {
    return z
      .object({ apps: z.array(hiddenOfficialAppSchema) })
      .parse(await (await this.deps.call('/apps/official/hidden', {})).json()).apps;
  }

  /** Set who in the workspace can see and open this app (`workspace` or `admins`). */
  async setVisibility(slug: string, visibility: 'workspace' | 'admins'): Promise<App> {
    return appSchema.parse(
      await (
        await this.deps.call(`${appPath(slug)}/visibility`, {
          method: 'PUT',
          body: { visibility },
        })
      ).json()
    );
  }

  /** Pin an official app to its current live version or resume auto-updates. */
  async setOfficialPin(slug: string, pinned: boolean): Promise<App> {
    return appSchema.parse(
      await (
        await this.deps.call(`${appPath(slug)}/official-pin`, {
          method: 'PUT',
          body: { pinned },
        })
      ).json()
    );
  }

  /** Hide an official app from this workspace (can be restored later). */
  async hideOfficial(slug: string): Promise<void> {
    await this.deps.call(`${appPath(slug)}/hide`, { method: 'POST' });
  }

  /** Restore a previously hidden official app to this workspace. */
  async restoreOfficial(slug: string): Promise<App> {
    return appSchema.parse(
      await (await this.deps.call(`${appPath(slug)}/restore`, { method: 'POST' })).json()
    );
  }

  /** Create the recommended agent for a setup slot and bind it in one step. */
  async createSetupAgent(
    slug: string,
    body: {
      setupKey: string;
      name?: string;
      machine?: string;
      provider?: string;
      model?: string;
    }
  ): Promise<CreateSetupAgentResponse> {
    return createSetupAgentResponseSchema.parse(
      await (
        await this.deps.call(`${appPath(slug)}/setup/create-agent`, {
          method: 'POST',
          body,
        })
      ).json()
    );
  }

  /** Operator-only: server-wide Apps rollout mode, organizations, and workspaces. */
  async rolloutOverview(): Promise<AppsRolloutOverview> {
    return appsRolloutOverviewSchema.parse(
      await (await this.deps.call('/shared-cloud/apps-access', {})).json()
    );
  }

  /** Operator-only: set default rollout mode (`allowlist` or `enabled_by_default`). */
  async setRolloutMode(mode: 'allowlist' | 'enabled_by_default', reason = ''): Promise<void> {
    await this.deps.call('/shared-cloud/apps-access/rollout-mode', {
      method: 'PUT',
      body: { mode, reason },
    });
  }

  /** Operator-only: enable, disable, or inherit Apps for an organization. */
  async setOrganizationAccess(
    organizationId: string,
    enabled: boolean | null,
    reason = ''
  ): Promise<void> {
    await this.deps.call(
      `/shared-cloud/apps-access/organizations/${encodeURIComponent(organizationId)}`,
      { method: 'PUT', body: { enabled, reason } }
    );
  }

  /** Operator-only: enable, disable, or inherit Apps for a workspace. */
  async setWorkspaceAccess(
    tenantId: string,
    enabled: boolean | null,
    reason = ''
  ): Promise<void> {
    await this.deps.call(
      `/shared-cloud/apps-access/workspaces/${encodeURIComponent(tenantId)}`,
      { method: 'PUT', body: { enabled, reason } }
    );
  }

  /** Operator-only: emergency kill-switch for a single app in a workspace. */
  async setAppOperatorDisabled(
    tenantId: string,
    slug: string,
    disabled: boolean,
    reason = ''
  ): Promise<void> {
    await this.deps.call(
      `/shared-cloud/apps-access/workspaces/${encodeURIComponent(tenantId)}/apps/${encodeURIComponent(slug)}/disable`,
      { method: 'PUT', body: { disabled, reason } }
    );
  }
}
