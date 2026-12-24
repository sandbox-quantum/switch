/**
 * Launches that arrive while Console is quitting, kept so Console can start
 * again with them once it has quit.
 *
 * Only the deep link is carried across: `second-instance` receives the other
 * process's raw `argv`, and forwarding its flags to `app.relaunch` would let a
 * local process inject Chromium or Electron switches (`--gpu-launcher`,
 * `--inspect`, …). A plain launch after a deep link keeps the link, and a
 * later deep link replaces an earlier one, since that is the one the person
 * clicked last.
 */
export class LaunchesWhileQuitting {
  private launched = false;
  private link: string | null = null;

  constructor(private readonly findDeeplink: (argv: string[]) => string | undefined) {}

  /** Record a launch, given its arguments without the executable. */
  note(args: string[]): void {
    this.launched = true;
    const link = this.findDeeplink(args);
    if (link && !link.startsWith('-')) this.link = link;
  }

  /** The deep link to open after the restart, if any launch carried one. */
  get deeplink(): string | null {
    return this.link;
  }

  /** Arguments to start Console again with, or null when no launch arrived. */
  relaunchArgs(): string[] | null {
    if (!this.launched) return null;
    return this.link ? [this.link] : [];
  }
}
