import type { App } from "@switch-console/switch-client/contracts/apps";
import { makeAutoObservable, runInAction } from "mobx";
import { APP_SLUG, NEW_DESIGN_ACTION } from "../config";
import { apps, describe } from "../switch";

/** The playground's own record in Switch: its settings (the default designer) and its actions. */
export class PlaygroundApp {
  app: App | null = null;
  error: string | null = null;

  constructor() {
    makeAutoObservable(this);
  }

  async load(): Promise<void> {
    try {
      const app = await apps.app(APP_SLUG);
      runInAction(() => {
        this.app = app;
        this.error = null;
      });
    } catch (error) {
      runInAction(() => {
        this.error = `The playground is not installed as an app in this workspace, so designs cannot be started: ${describe(error)}`;
      });
    }
  }

  /** The agent a new design gets as its designer unless the person picks another; null when the app names none. */
  get defaultDesigner(): string | null {
    const name = this.app?.settings.designerAgent;
    return typeof name === "string" && name.trim() ? name.trim() : null;
  }

  /** Whether the app has the action that starts a design. */
  get canStartDesigns(): boolean {
    return !!this.app?.actions.some((action) => action.name === NEW_DESIGN_ACTION);
  }
}
