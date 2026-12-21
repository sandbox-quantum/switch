import { z } from 'zod';
import {
  type InstalledPlugin,
  type Plugin,
  type PluginActionRun,
  type PluginManifest,
  installedPluginSchema,
  pluginActionRunSchema,
  pluginSchema,
} from '../contracts/plugins';
import type { ChatsClientDeps } from './chats-client';

const pluginPath = (slug: string) => `/plugins/${encodeURIComponent(slug)}`;

/** The plug-ins installed in the workspace: listing, installing, changing and removing them, their stores' secrets, and running their actions. */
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

  /** A new secret for the plug-in's store, shown this once; the old one stops working. */
  async rotateSecret(slug: string): Promise<InstalledPlugin> {
    return installedPluginSchema.parse(
      await (await this.deps.call(`${pluginPath(slug)}/secret`, { method: 'POST' })).json()
    );
  }

  /** Removes a plug-in the workspace installed, with every item it keeps in a room; one the server's configuration declares stays. */
  async remove(slug: string): Promise<void> {
    await this.deps.call(pluginPath(slug), { method: 'DELETE' });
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
