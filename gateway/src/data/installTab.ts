/**
 * The tab an install of Switch's own messaging app runs in. It is opened at
 * the click, before anything is awaited, because a browser blocks a tab
 * opened later. The platform's consent page loads in it once Switch answers
 * with the address, and Switch's page at the end closes it again; the page
 * that started the install stays where it was.
 *
 * Where the browser refused the tab, the consent page takes this one instead,
 * so the install still happens.
 */
export interface InstallTab {
  open: (url: string) => void;
  cancel: () => void;
}

export function openInstallTab(): InstallTab {
  const tab = window.open("", "_blank");
  return {
    open: (url) => {
      if (tab === null) window.location.assign(url);
      else tab.location.href = url;
    },
    cancel: () => tab?.close(),
  };
}

/** Calls `onBack` once, the next time this window has the focus again: the person is back from the install's tab. */
export function whenBack(onBack: () => void): void {
  window.addEventListener("focus", onBack, { once: true });
}
