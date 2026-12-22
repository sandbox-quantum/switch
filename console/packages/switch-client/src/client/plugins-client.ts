import { z } from 'zod';
import {
  type InstalledPlugin,
  type Plugin,
  type PluginActionRun,
  type PluginDraft,
  type PluginManifest,
  type PluginVersion,
  type PluginVersionList,
  installedPluginSchema,
  pluginActionRunSchema,
  pluginDraftSchema,
  pluginSchema,
  pluginVersionListSchema,
  pluginVersionSchema,
} from '../contracts/plugins';
import type { ChatsClientDeps } from './chats-client';

const pluginPath = (slug: string) => `/plugins/${encodeURIComponent(slug)}`;
const versionPath = (slug: string, version: number) => `${pluginPath(slug)}/versions/${version}`;

/**
 * The plug-ins installed in the workspace: listing, installing, changing and
 * removing them, their stores' secrets, running their actions, and the
 * versions of the ones Switch hosts.
 */
export class PluginsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  /** Every plug-in installed in the workspace. */
  async plugins(): Promise<Plugin[]> {
    return z
      .object({ plugins: z.array(pluginSchema) })
      .parse(await (await this.deps.call('/plugins', {})).json()).plugins;
  }

  /** One installed plug-in, with its settings and its actions' inputs; a 404 when it is not installed. */
  async plugin(slug: string): Promise<Plugin> {
    return pluginSchema.parse(await (await this.deps.call(pluginPath(slug), {})).json());
  }

  /** The manifest a plug-in was installed from, to change and install again. */
  async manifest(slug: string): Promise<PluginManifest> {
    return (await (
      await this.deps.call(`${pluginPath(slug)}/manifest`, {})
    ).json()) as PluginManifest;
  }

  /** Installs a plug-in; one with a store answers the secret it shares with Switch, this once. */
  async install(manifest: PluginManifest): Promise<InstalledPlugin> {
    return installedPluginSchema.parse(
      await (await this.deps.call('/plugins', { method: 'POST', body: manifest })).json()
    );
  }

  /**
   * Changes a plug-in to `manifest`. It keeps its id, its items and its
   * store's secret; one given a store answers a new secret, this once.
   */
  async replace(slug: string, manifest: PluginManifest): Promise<InstalledPlugin> {
    return installedPluginSchema.parse(
      await (await this.deps.call(pluginPath(slug), { method: 'PUT', body: manifest })).json()
    );
  }

  /**
   * Renames a plug-in or changes its description, for an admin or whoever
   * made it; a null description takes it away.
   */
  async changeDetails(
    slug: string,
    details: { name: string; description: string | null }
  ): Promise<Plugin> {
    return pluginSchema.parse(
      await (await this.deps.call(pluginPath(slug), { method: 'PATCH', body: details })).json()
    );
  }

  /** The plug-in's cover image; a 404 where it has none. */
  async cover(slug: string): Promise<Blob> {
    return (await this.deps.call(`${pluginPath(slug)}/cover`, {})).blob();
  }

  /** A new secret for the plug-in's store, shown this once; the old one stops working. */
  async rotateSecret(slug: string): Promise<InstalledPlugin> {
    return installedPluginSchema.parse(
      await (await this.deps.call(`${pluginPath(slug)}/secret`, { method: 'POST' })).json()
    );
  }

  /**
   * Removes a plug-in the workspace installed, with every item it keeps in a
   * room, or the versions of one not installed yet; one the server's
   * configuration declares stays.
   */
  async remove(slug: string): Promise<void> {
    await this.deps.call(pluginPath(slug), { method: 'DELETE' });
  }

  /**
   * Uploads a package (a zip with `plugin.json` at its top and the built web
   * app under `ui/`) as the next version of the plug-in its manifest names.
   * Nothing live changes: the version is a draft until it is made live.
   */
  async publishPackage(file: Blob, note?: string): Promise<PluginVersion> {
    const formData = new FormData();
    formData.append('package', file, file instanceof File ? file.name : 'package.zip');
    if (note) formData.append('note', note);
    return pluginVersionSchema.parse(
      await (
        await this.deps.call('/plugins/packages', { method: 'POST', formData, slow: true })
      ).json()
    );
  }

  /** A plug-in's versions, newest first, and which is live; also for a slug with no plug-in installed yet. */
  async versions(slug: string): Promise<PluginVersionList> {
    return pluginVersionListSchema.parse(
      await (await this.deps.call(`${pluginPath(slug)}/versions`, {})).json()
    );
  }

  /**
   * Serves `version` to everyone in the workspace: installs the plug-in from
   * that version's manifest, or changes the installed one to it. Going back
   * to an older version is this too. Answers as an install does, with the
   * store's secret where this made one, this once.
   */
  async makeLive(slug: string, version: number): Promise<InstalledPlugin> {
    return installedPluginSchema.parse(
      await (await this.deps.call(`${versionPath(slug, version)}/live`, { method: 'POST' })).json()
    );
  }

  /** Deletes a version that is not live; the live one is refused. */
  async deleteVersion(slug: string, version: number): Promise<void> {
    await this.deps.call(versionPath(slug, version), { method: 'DELETE' });
  }

  /** The slugs with versions uploaded and no plug-in installed yet, those the signed-in person manages. */
  async drafts(): Promise<PluginDraft[]> {
    return z
      .object({ drafts: z.array(pluginDraftSchema) })
      .parse(await (await this.deps.call('/plugins/drafts', {})).json()).drafts;
  }

  /**
   * Runs one of a plug-in's actions with `params`, as the signed-in person,
   * and answers the rooms it made. It runs as a whole: on a failure nothing it
   * would have made is left behind.
   */
  async runAction(
    slug: string,
    action: string,
    params: Record<string, unknown>
  ): Promise<PluginActionRun> {
    return pluginActionRunSchema.parse(
      await (
        await this.deps.call(`${pluginPath(slug)}/actions/${encodeURIComponent(action)}`, {
          method: 'POST',
          body: { params },
        })
      ).json()
    );
  }
}
