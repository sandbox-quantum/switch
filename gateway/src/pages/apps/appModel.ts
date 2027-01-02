import { useCallback } from "react";
import type {
  App,
  AppAbout,
  AppDraft,
  AppPublisher,
  AppSetup,
} from "@switch-console/switch-client/contracts/apps";
import { useAuth } from "../../data/AuthContext";
import { appsClient } from "../../data/clients";
import { useLoad } from "../workspace/useLoad";

/**
 * An app as the Apps pages show it: one that is live for the workspace
 * (`app`), or one uploaded and not live yet (`draft`), which only its
 * maker and the workspace's admins are given.
 */
export interface AppEntry {
  slug: string;
  name: string;
  description: string | null;
  about: AppAbout;
  /** What it asks the workspace to fill in, and how many required ones are still empty. */
  setup: AppSetup[];
  needsSetup: number;
  madeBy: AppPublisher | null;
  /** The signed-in person may rename it, remove it and work on its versions. */
  canManage: boolean;
  /** Official Switch catalog app. */
  official: boolean;
  /** Who in the workspace can open this app. */
  visibility: "workspace" | "admins";
  /** Emergency server-operator disable flag. */
  disabledByOperator: boolean;
  app: App | null;
  draft: AppDraft | null;
}

export function appEntries(apps: App[], drafts: AppDraft[]): AppEntry[] {
  const live = new Set(apps.map((app) => app.slug));
  return [
    ...apps.map(
      (app): AppEntry => ({
        slug: app.slug,
        name: app.name,
        description: app.description,
        about: app.about,
        setup: app.setup,
        needsSetup: app.needsSetup,
        madeBy: app.madeBy,
        canManage: app.canManage,
        official: app.official ?? false,
        visibility: app.visibility ?? "workspace",
        disabledByOperator: app.disabledByOperator ?? false,
        app,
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
          official: false,
          visibility: "workspace",
          disabledByOperator: false,
          app: null,
          draft,
        }),
      ),
  ];
}

/** The workspace's apps, live ones first, then the signed-in person's drafts. */
export function useApps() {
  const { session } = useAuth();
  const load = useCallback(async () => {
    const [apps, drafts] = await Promise.all([appsClient.apps(), appsClient.drafts()]);
    return appEntries(apps, drafts);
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
export function madeByLabel(app: Pick<AppEntry, "madeBy">): string | null {
  if (app.madeBy === null) return null;
  return app.madeBy.kind === "agent" ? `agent ${app.madeBy.name}` : app.madeBy.name;
}
