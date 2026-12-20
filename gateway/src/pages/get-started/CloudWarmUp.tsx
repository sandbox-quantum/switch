import { type ReactNode, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { AGENT_MANAGEMENT, HOSTED_AGENTS } from "../../data/featureFlags";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import { managementClient } from "../../data/clients";
import { ensureCloudMachine, fetchHostedMachines, wakeCloudMachine, wakeOnReturn } from "./onboarding";
import { GET_STARTED, sentKey } from "./paths";
import { failureReason } from "../../telemetry/failure";
import { reportDone, reportFailed } from "../../telemetry/onboarding";

/** Warmed in this tab already, so a page change does not ask again. */
const warmed = new Set<string>();

/** Whether this arrival is a first visit with no agents yet, asked once per tab. */
const decisions = new Map<string, Promise<boolean>>();

/**
 * Whether to send this person to Get started now: the first time they arrive
 * in a workspace where cloud devices can be had, with no agents yet. Asking
 * marks it as done, unless no device could be had, so a visit where Get
 * started could only say so doesn't count.
 */
export function firstVisitWithoutAgents(userId: string, tenantId: string): Promise<boolean> {
  const key = sentKey(userId, tenantId);
  const asked = decisions.get(key);
  if (asked) return asked;
  if (localStorage.getItem(key) !== null) return Promise.resolve(false);
  const decision = (async () => {
    const [hosted, agents] = await Promise.all([fetchHostedMachines(), managementClient.managedAgents()]);
    if (!hosted.available && hosted.machines.length === 0) return false;
    localStorage.setItem(key, new Date().toISOString());
    const send = agents.length === 0;
    if (send) reportDone("sent_to_get_started");
    return send;
  })();
  decision.catch((caught: unknown) => {
    reportFailed("sent_to_get_started", failureReason(caught));
    decisions.delete(key);
  });
  decisions.set(key, decision);
  return decision;
}

/**
 * Forgets that this person was sent to Get started in this workspace, so the
 * next time they arrive (after Start over signs them out) it runs as on a
 * first visit: the device warmed, and Get started opened.
 */
export function forgetGetStartedVisit(userId: string, tenantId: string): void {
  const key = sentKey(userId, tenantId);
  localStorage.removeItem(key);
  warmed.delete(key);
  decisions.delete(key);
}

/**
 * Holds the dashboard back on an arrival that may be a first visit, until it
 * is known whether to open Get started, so the person goes there straight
 * rather than seeing Home first. The shell only puts this in place when
 * nothing says the person was sent there already.
 */
export function FirstVisitGate({ children }: { children: ReactNode }) {
  const { user, session } = useAuth();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const userId = user?.id ?? null;
  const tenantId = session?.tenant?.id ?? null;
  const [stage, setStage] = useState<"deciding" | "sending" | "decided">("deciding");
  // The gate stays for the whole visit, and `navigate` changes with every
  // page: once it has decided, nothing may send the person back.
  const decidedOnce = useRef(false);
  const navigateTo = useRef(navigate);
  useEffect(() => {
    navigateTo.current = navigate;
  }, [navigate]);
  // The router moves in a transition, after the gate's own update: the page
  // asked for must not be drawn, opening its dialogs and redirects, meanwhile.
  const arrived = stage === "sending" && pathname === GET_STARTED;

  useEffect(() => {
    if (decidedOnce.current) return;
    if (userId === null || tenantId === null) {
      decidedOnce.current = true;
      setStage("decided");
      return;
    }
    let live = true;
    firstVisitWithoutAgents(userId, tenantId)
      .then((send) => {
        if (!live) return;
        decidedOnce.current = true;
        if (!send) {
          setStage("decided");
          return;
        }
        setStage("sending");
        navigateTo.current(GET_STARTED, { replace: true });
      })
      .catch((caught: unknown) => {
        console.warn("Whether to open Get started could not be read:", caught);
        if (!live) return;
        decidedOnce.current = true;
        setStage("decided");
      });
    return () => {
      live = false;
    };
  }, [userId, tenantId]);

  useEffect(() => {
    if (arrived) setStage("decided");
  }, [arrived]);

  return stage === "decided" || arrived ? <>{children}</> : null;
}

/**
 * Starts the person's cloud device as soon as they are in a workspace that
 * may have one, so it is warm by the time they need it; on a first visit with
 * no agents, one asleep or stopped is started too. Renders nothing.
 */
export default function CloudWarmUp() {
  const { user, session, capabilities } = useAuth();
  const on =
    capabilities.features[HOSTED_AGENTS] === true &&
    capabilities.features[AGENT_MANAGEMENT] === true;
  const userId = user?.id ?? null;
  const tenantId = session?.tenant?.id ?? null;

  useEffect(() => {
    if (!on || userId === null || tenantId === null) return;
    const key = sentKey(userId, tenantId);
    if (warmed.has(key)) return;
    warmed.add(key);
    void (async () => {
      try {
        const hosted = await fetchHostedMachines();
        if (!hosted.available) return;
        const isFirstVisit = await firstVisitWithoutAgents(userId, tenantId);
        let machine: CloudMachine | null = hosted.machines[0] ?? null;
        if ((machine === null || machine.desired_state === "retained") && isFirstVisit) {
          machine = await ensureCloudMachine().catch((caught: unknown): CloudMachine | null => {
            console.warn("Your cloud device could not be started ahead of time:", caught);
            return null;
          });
        }
        if (machine !== null && isFirstVisit) {
          await wakeCloudMachine(machine).catch((caught: unknown) =>
            console.warn("Your cloud device could not be started ahead of time:", caught),
          );
        }
      } catch (caught) {
        warmed.delete(key);
        console.warn("Your cloud device could not be started ahead of time:", caught);
      }
    })();
  }, [on, userId, tenantId]);

  // At each sign of the person (the page opened, its tab came back, a click
  // or a key), their sleeping device wakes and an awake one is kept from
  // sleeping, at most once a minute: a sleeping one shows its agents offline
  // otherwise. A page left open with nobody at it gives none of these, so it
  // never keeps a device awake.
  useEffect(() => {
    if (!on || userId === null || tenantId === null) return;
    let due = 0;
    const wake = () => {
      const now = Date.now();
      if (document.visibilityState === "hidden" || now < due) return;
      due = now + WAKE_EVERY_MS;
      void wakeOnReturn().catch((caught: unknown) => {
        // The next sign of the person tries again soon.
        due = now + WAKE_RETRY_MS;
        console.warn("Your cloud device could not be woken:", caught);
      });
    };
    wake();
    for (const sign of SIGNS_OF_THE_PERSON) window.addEventListener(sign, wake, { capture: true, passive: true });
    document.addEventListener("visibilitychange", wake);
    return () => {
      for (const sign of SIGNS_OF_THE_PERSON) window.removeEventListener(sign, wake, { capture: true });
      document.removeEventListener("visibilitychange", wake);
    };
  }, [on, userId, tenantId]);

  return null;
}

/** At most one wake a minute: focus, clicks and keys come often. */
const WAKE_EVERY_MS = 60_000;

/** After a wake that failed, how soon the next sign of the person tries again. */
const WAKE_RETRY_MS = 15_000;

const SIGNS_OF_THE_PERSON = ["focus", "pointerdown", "keydown"] as const;
