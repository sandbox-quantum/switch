import { useEffect, useState } from "react";

/** The hosts to ask for a server's icon, most specific first: the server's
 *  own host, then the domain it sits under. */
export function faviconHosts(host: string): string[] {
  const labels = host.toLowerCase().split(".").filter(Boolean);
  // shortcut: "last two labels" misreads multi-part suffixes (example.co.uk gives co.uk), use the public suffix list if that matters
  const domain = labels.slice(-2).join(".");
  return labels.length > 2 ? [labels.join("."), domain] : [labels.join(".")];
}

export function faviconUrl(host: string): string {
  return `https://www.google.com/s2/favicons?domain=${encodeURIComponent(host)}&sz=64`;
}

/** Whether an image is a real icon. For a domain it does not know, the
 *  service answers with a 16px globe rather than an error. */
function loads(src: string): Promise<boolean> {
  return new Promise((resolve) => {
    const image = new Image();
    image.onload = () => resolve(image.naturalWidth >= 32);
    image.onerror = () => resolve(false);
    image.src = src;
  });
}

/** The first of `host`'s icons that is real; null while looking, for no
 *  host, or when none is. */
export function useFavicon(host: string | null): string | null {
  const [found, setFound] = useState<{ host: string; url: string | null } | null>(null);
  useEffect(() => {
    if (!host) return;
    let current = true;
    void (async () => {
      for (const candidate of faviconHosts(host)) {
        const url = faviconUrl(candidate);
        if (await loads(url)) {
          if (current) setFound({ host, url });
          return;
        }
      }
      if (current) setFound({ host, url: null });
    })();
    return () => {
      current = false;
    };
  }, [host]);
  return found && found.host === host ? found.url : null;
}
