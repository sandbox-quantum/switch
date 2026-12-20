import type { Plugin } from "@switch-console/switch-client/contracts/plugins";
import { makeAutoObservable, runInAction } from "mobx";
import { NEW_DESIGN_ACTION, PLUGIN_SLUG } from "../config";
import { describe, plugins } from "../switch";

/** The playground's own plug-in in Switch: its settings (the default designer) and its actions. */
export class PlaygroundPlugin {
  plugin: Plugin | null = null;
  error: string | null = null;

  constructor() {
    makeAutoObservable(this);
  }

  async load(): Promise<void> {
    try {
      const plugin = await plugins.plugin(PLUGIN_SLUG);
      runInAction(() => {
        this.plugin = plugin;
        this.error = null;
      });
    } catch (error) {
      runInAction(() => {
        this.error = `The playground plug-in is not installed in this workspace, so designs cannot be started: ${describe(error)}`;
      });
    }
  }

  /** The agent a new design gets as its designer unless the person picks another; null when the plug-in names none. */
  get defaultDesigner(): string | null {
    const name = this.plugin?.settings.designerAgent;
    return typeof name === "string" && name.trim() ? name.trim() : null;
  }

  /** Whether the plug-in has the action that starts a design. */
  get canStartDesigns(): boolean {
    return !!this.plugin?.actions.some((action) => action.name === NEW_DESIGN_ACTION);
  }
}
