import { useEffect, useState } from "react";

export type Route = { page: "home" } | { page: "design"; roomId: string };

function read(): Route {
  const match = /^#\/d\/([^/]+)$/.exec(window.location.hash);
  return match ? { page: "design", roomId: decodeURIComponent(match[1]) } : { page: "home" };
}

export function href(route: Route): string {
  return route.page === "design" ? `#/d/${encodeURIComponent(route.roomId)}` : "#/";
}

export function navigate(route: Route): void {
  window.location.hash = href(route);
}

export function useRoute(): Route {
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const onChange = () => setRoute(read());
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}
