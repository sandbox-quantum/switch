import { buttonVariants } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { Check, ExternalLink } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { Link as RouterLink } from "react-router";
import type { GitHubConnection } from "@switch-console/switch-client/contracts/connectors";

type Connected = Extract<GitHubConnection, { status: "connected" }>;
type StepState = "done" | "current" | "upcoming";

/** How often GitHub is asked again while an install is awaited, and for how long. */
export const INSTALL_POLL_MS = 5_000;
export const INSTALL_WAIT_MS = 10 * 60_000;

/** Whether the setup steps are still to show: signed in through the App, and
 * either no installation reaches a repository yet or no agent uses it. */
export function setupUnfinished(github: GitHubConnection | null, agentGranted: boolean): github is Connected {
  return (
    github !== null &&
    github.status === "connected" &&
    github.method === "oauth" &&
    !(github.installations.length > 0 && agentGranted)
  );
}

function Step({
  n,
  state,
  title,
  children,
}: {
  n: number;
  state: StepState;
  title: string;
  children: ReactNode;
}) {
  return (
    <li
      aria-current={state === "current" ? "step" : undefined}
      className={`flex items-start gap-3 rounded-lg border p-4 ${state === "current" ? "border-foreground" : "border-border"}`}
    >
      <span
        aria-hidden
        className={`flex size-7 flex-none items-center justify-center rounded-full text-sm font-semibold ${
          state === "done"
            ? "bg-background-success text-foreground-success"
            : state === "current"
              ? "bg-background-neutral text-foreground-neutral"
              : "border border-border text-foreground-muted"
        }`}
      >
        {state === "done" ? <Check className="size-4" /> : n}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-2">
        <h3 className="text-sm font-semibold text-foreground">
          {n}. {title}
          {state === "done" && <span className="sr-only"> (done)</span>}
        </h3>
        {children}
      </div>
    </li>
  );
}

/**
 * GitHub's setup after signing in through the Switch GitHub App: install the
 * App where the repositories are, then choose agents. Each step is ticked from
 * what GitHub and Switch report, never from what the person says they did;
 * while an install is awaited GitHub is asked again on return to the tab and
 * every few seconds for a while.
 */
export default function GitHubSetupSteps({
  github,
  agentGranted,
  canAddAgent,
  onRefresh,
}: {
  github: Connected;
  agentGranted: boolean;
  /** Whether the viewer has an agent the Agents section below can add. */
  canAddAgent: boolean;
  onRefresh: () => void;
}) {
  const installed = github.installations.length > 0;
  const [waitingSince, setWaitingSince] = useState<number | null>(null);
  const waiting = waitingSince !== null && !installed;

  useEffect(() => {
    if (installed) return;
    const again = () => {
      if (document.visibilityState === "visible") onRefresh();
    };
    window.addEventListener("focus", again);
    document.addEventListener("visibilitychange", again);
    return () => {
      window.removeEventListener("focus", again);
      document.removeEventListener("visibilitychange", again);
    };
  }, [installed, onRefresh]);

  useEffect(() => {
    if (!waiting) return;
    const timer = window.setInterval(() => {
      if (Date.now() - waitingSince >= INSTALL_WAIT_MS) setWaitingSince(null);
      else onRefresh();
    }, INSTALL_POLL_MS);
    return () => window.clearInterval(timer);
  }, [waiting, waitingSince, onRefresh]);

  const repositories = github.installations.reduce((sum, i) => sum + i.repositories.length, 0);
  const hidden = github.sso_hidden_organizations;

  return (
    <section aria-label="Set up GitHub" className="flex flex-col gap-3">
      <h2 className="text-sm font-semibold text-foreground">Set up GitHub</h2>
      <ol className="flex flex-col gap-2">
        <Step n={1} state="done" title="Sign in with GitHub">
          <p className="text-sm text-foreground-muted">{github.login}</p>
        </Step>
        <Step n={2} state={installed ? "done" : "current"} title="Install on GitHub">
          {installed ? (
            <p className="text-sm text-foreground-muted">
              {repositories === 1 ? "1 repository" : `${repositories} repositories`}
            </p>
          ) : github.install_url === null ? (
            <p className="text-sm text-foreground-muted">The Switch GitHub App isn&apos;t set up here.</p>
          ) : (
            <>
              <p className="text-sm text-foreground-muted">Pick an account and repositories.</p>
              <div>
                <a
                  href={github.install_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className={buttonVariants()}
                  onClick={() => setWaitingSince(Date.now())}
                >
                  Install on GitHub
                  <ExternalLink className="size-4" />
                </a>
              </div>
              {waiting && (
                <p role="status" className="flex items-center gap-2 text-sm text-foreground-muted">
                  <Spinner />
                  Waiting for GitHub… An org owner may need to approve.
                </p>
              )}
            </>
          )}
          {hidden.length > 0 && (
            <p className="text-sm text-foreground-warning">
              Single sign-on hides {hidden.join(", ")}. Reconnect and authorize {hidden.length === 1 ? "it" : "them"}.
            </p>
          )}
        </Step>
        <Step
          n={3}
          state={agentGranted && installed ? "done" : installed ? "current" : "upcoming"}
          title="Choose agents"
        >
          <p className="text-sm text-foreground-muted">
            {!installed ? (
              "Available once repositories appear."
            ) : canAddAgent || agentGranted ? (
              "Add an agent below."
            ) : (
              <>
                You have no agent to add yet.{" "}
                <RouterLink to="/agents" className="text-foreground underline underline-offset-2">
                  Create one
                </RouterLink>
                , then come back here.
              </>
            )}
          </p>
        </Step>
      </ol>
    </section>
  );
}
