/** The kind of room the playground keeps to itself: Switch lists only these here, and these only here. */
export const DESIGN_ROOM_KIND = "design";

/** The plug-in that keeps the designs, and its item type, as registered in Switch. */
export const DESIGN_PLUGIN = "design-store";
export const DESIGN_ITEM_TYPE = "design";

/** The name the playground tells Switch it is, on every request. */
export const CLIENT_NAME = "playground";

/**
 * What a deployment sets at run time, in `config.json` beside the app (the
 * gateway image writes it from the chart's values); a dev server has none and
 * uses `VITE_DESIGNER_AGENT` from `playground/.env`.
 */
type Runtime = { designerAgent?: string };
let runtime: Runtime = {};

/** Reads `config.json`, before the app starts. A missing file is a dev server; a broken one is an error. */
export async function loadRuntimeConfig(): Promise<void> {
  const response = await fetch(`${import.meta.env.BASE_URL}config.json`, { cache: "no-store" });
  if (response.status === 404) return;
  const type = response.headers.get("content-type") ?? "";
  if (!response.ok) throw new Error(`The playground's config.json could not be read (${response.status}).`);
  // A dev server answers an unknown path with the app's own page.
  if (!type.includes("json")) return;
  runtime = (await response.json()) as Runtime;
}

function designerAgent(): string {
  if (new URLSearchParams(window.location.search).has("sample")) return "designer";
  const name = runtime.designerAgent?.trim() || (import.meta.env.VITE_DESIGNER_AGENT as string | undefined)?.trim();
  if (!name)
    throw new Error(
      "No designer agent is configured: set `designerAgent` in the playground's config.json (the chart's playground values), or VITE_DESIGNER_AGENT in playground/.env for the dev server.",
    );
  return name;
}

/** Read when a design is made, so a missing setting shows there rather than blanking the app. */
export const config = { designerAgent };
