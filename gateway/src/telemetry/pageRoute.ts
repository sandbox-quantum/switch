import { useEffect, useRef } from "react";
import { matchRoutes, useLocation } from "react-router";
import { ROUTES } from "../routes/routeTable";
import { report } from "./report";

/** The pages outside the route table: the sign-in page, an invitation link,
 * Console's sign-in link, and the screens shown before a workspace is open. */
const OUTSIDE_THE_TABLE = ["/", "/login", "/invite", "/auth/handoff"];

const PATTERNS = [...new Set([...ROUTES.map((route) => route.path), ...OUTSIDE_THE_TABLE])].map(
  (path) => ({ path }),
);

/** The route a pathname is the page of, with every parameter written `:id`
 * (`/chats/agents/:id`), or `other` for none: what `page_viewed` reports,
 * never the pathname itself, which can hold an id. */
export function pageRoute(pathname: string): string {
  const matched = matchRoutes(PATTERNS, pathname);
  const path = matched?.[0]?.route.path;
  return path === undefined ? "other" : path.replace(/:[A-Za-z_]+/g, ":id");
}

/** How long a page must stay put to count as viewed: a redirect replaces
 * the address within a render or two, and only where it lands is a view. */
export const SETTLE_MS = 300;

/** Reports `page_viewed` each time the route changes, from one place. */
export function useReportPageViews(): void {
  const { pathname } = useLocation();
  const last = useRef<string | null>(null);
  useEffect(() => {
    const route = pageRoute(pathname);
    const timer = setTimeout(() => {
      if (route === last.current) return;
      last.current = route;
      report("page_viewed", { page: route });
    }, SETTLE_MS);
    return () => clearTimeout(timer);
  }, [pathname]);
}

/** Mounts `useReportPageViews` where a component is wanted. */
export function ReportPageViews(): null {
  useReportPageViews();
  return null;
}
