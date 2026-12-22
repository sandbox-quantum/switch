import { useCallback } from "react";
import type {
  Plugin,
  PluginAbout,
  PluginDraft,
  PluginPublisher,
  PluginSetup,
} from "@switch-console/switch-client/contracts/plugins";
import { useAuth } from "../../data/AuthContext";
import { pluginsClient } from "../../data/clients";
import { useLoad } from "../workspace/useLoad";

/**
 * An app as the Apps pages show it: one that is live for the workspace
 * (`plugin`), or one uploaded and not live yet (`draft`), which only its
 * maker and the workspace's admins are given.
 */
export interface AppEntry {
  slug: string;
  name: string;
  description: string | null;
  about: PluginAbout;
  /** What it asks the workspace to fill in, and how many required ones are still empty. */
  setup: PluginSetup[];
  needsSetup: number;
  madeBy: PluginPublisher | null;
  /** The signed-in person may rename it, remove it and work on its versions. */
  canManage: boolean;
  plugin: Plugin | null;
  draft: PluginDraft | null;
}

export function appEntries(plugins: Plugin[], drafts: PluginDraft[]): AppEntry[] {
  const live = new Set(plugins.map((plugin) => plugin.slug));
  return [
    ...plugins.map(
      (plugin): AppEntry => ({
        slug: plugin.slug,
        name: plugin.name,
        description: plugin.description,
        about: plugin.about,
        setup: plugin.setup,
        needsSetup: plugin.needsSetup,
        madeBy: plugin.madeBy,
        canManage: plugin.canManage,
        plugin,
        draft: null,
      }),
    ),
    ...drafts
      .filter((draft) => !live.has(draft.slug))
      .map(
        (draft): AppEntry => ({
          slug: draft.slug,
          name: draft.name,
          description: draft.description,
          about: draft.about,
          setup: draft.setup,
          needsSetup: draft.needsSetup,
          madeBy: draft.madeBy,
          // The server lists a draft only to those who manage it.
          canManage: true,
          plugin: null,
          draft,
        }),
      ),
  ];
}

/** The workspace's apps, live ones first, then the signed-in person's drafts. */
export function useApps() {
  const { session } = useAuth();
  const load = useCallback(async () => {
    const [plugins, drafts] = await Promise.all([pluginsClient.plugins(), pluginsClient.drafts()]);
    return appEntries(plugins, drafts);
  }, [session?.tenant?.id]);
  return useLoad(load);
}

export const TILE_COLORS = ["pink", "green", "blue", "yellow", "lilac"] as const;
export type TileColor = (typeof TILE_COLORS)[number];

/** The tile's colour: the one the app names, or one its slug always lands on. */
export function tileColor(app: Pick<AppEntry, "slug" | "about">): TileColor {
  const named = TILE_COLORS.find((color) => color === app.about.color);
  if (named) return named;
  let sum = 0;
  for (const char of app.slug) sum += char.charCodeAt(0);
  return TILE_COLORS[sum % TILE_COLORS.length];
}

/** Who made the app, as a line of text; null where nobody is recorded. */
export function madeByLabel(app: Pick<AppEntry, "madeBy" | "plugin">): string | null {
  if (app.plugin?.declared) return "Switch";
  if (app.madeBy === null) return null;
  return app.madeBy.kind === "agent" ? `agent ${app.madeBy.name}` : app.madeBy.name;
}
