import { z } from 'zod';
import {
  type App,
  type AppActionRun,
  type AppManifest,
  appActionRunSchema,
  appSchema,
} from '../contracts/apps';
import type { ChatsClientDeps } from './chats-client';

const appPath = (slug: string) => `/apps/${encodeURIComponent(slug)}`;

/** The apps installed in the workspace: listing, installing, replacing and removing them, and running their actions. */
export class AppsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  /** Every app installed in the workspace. */
  async apps(): Promise<App[]> {
    return z
      .object({ apps: z.array(appSchema) })
      .parse(await (await this.deps.call('/apps', {})).json()).apps;
  }

  /** The manifest an app was installed from, to change and install again. */
  async manifest(slug: string): Promise<AppManifest> {
    return (await (await this.deps.call(`${appPath(slug)}/manifest`, {})).json()) as AppManifest;
  }

  async install(manifest: AppManifest): Promise<App> {
    return appSchema.parse(
      await (await this.deps.call('/apps', { method: 'POST', body: manifest })).json()
    );
  }

  async replace(slug: string, manifest: AppManifest): Promise<App> {
    return appSchema.parse(
      await (await this.deps.call(appPath(slug), { method: 'PUT', body: manifest })).json()
    );
  }

  /** Removes an app the workspace installed; one the server's configuration declares stays. */
  async remove(slug: string): Promise<void> {
    await this.deps.call(appPath(slug), { method: 'DELETE' });
  }

  /** One installed app, with its settings and its actions' inputs; a 404 when it is not installed. */
  async app(slug: string): Promise<App> {
    return appSchema.parse(await (await this.deps.call(appPath(slug), {})).json());
  }

  /**
   * Runs one of an app's actions with `params`, as the signed-in person, and
   * answers the rooms it made. It runs as a whole: on a failure nothing it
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
}
