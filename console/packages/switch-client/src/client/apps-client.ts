import { type App, type AppActionRun, appActionRunSchema, appSchema } from '../contracts/apps';
import type { ChatsClientDeps } from './chats-client';

const appPath = (slug: string) => `/apps/${encodeURIComponent(slug)}`;

/** The apps installed in the workspace, and running their actions. */
export class AppsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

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
