/** What each card of Organization settings › Cluster says, from the answer
 * read by `clusterReport.ts`. Plain functions, so every state of every card is
 * tested without drawing the page.
 *
 * Words are plain: no "EKS", "Helm" or "Terraform". A number that wasn't
 * reported reads "not reported", never 0, and cost that can't be read never
 * reads as $0. */

import type {
  ClusterReport,
  Cost,
  Deployment,
  Devices,
  Health,
  HealthLineKey,
  LineState,
  SelfCheck,
  Version,
} from "./clusterReport";
import { HEALTH_LINES } from "./clusterReport";

/** How a card or a line looks: green, amber, red, or grey for no data. */
export type Tone = "ok" | "warning" | "critical" | "unknown";

export interface ViewLine {
  tone: Tone;
  text: string;
  /** A card's main figure ("headline"), or one shown quieter ("secondary"). */
  style?: "headline" | "secondary";
  /** An alert's code, shown in grey after the words. */
  code?: string;
}

export interface CardView {
  title: string;
  /** The card's own state, for its marker. */
  tone: Tone;
  lines: ViewLine[];
  /** The line at the foot of the card: when it was updated, or what to do. */
  footer: string;
  /** Set when the card's data couldn't be read: the card says so and the
   * other cards still show. */
  unreadable?: true;
  /** False on cards of plain facts (Version, Devices, Cost): a tick there would read as "checked and fine". */
  icons?: false;
  /** A small grey pill beside the title, read out with it. */
  tag?: string;
  /** Every line, behind "Show every check", where the card shows a summary. */
  details?: ViewLine[];
}

export interface Problem {
  tone: "warning" | "critical";
  text: string;
  /** What to do about it. */
  action: string;
  /** An alert's code (A4), with how many are open, shown in grey. */
  code?: string;
}

/** Where the steps to update, change or roll back are. */
export const HOW_TO_UPDATE_PATH = "/settings/org/self-deploy";

/** A self-check runs every hour: one older than this is stale. */
export const STALE_SELFCHECK_MS = 2 * 60 * 60 * 1000;

export const NOT_REPORTED = "not reported";

const LINE_LABELS: Record<HealthLineKey, string> = {
  server: "Switch",
  devices: "Devices",
  spares: "Spare devices",
  proxy: "Web proxy",
};

/** Each health line's reason code, in words. A code this page doesn't know
 * reads as the line's state alone. */
const REASONS: Record<HealthLineKey, Record<string, string>> = {
  server: {
    operator_report_stale: "The cloud devices' manager hasn't reported for over 10 minutes.",
    no_report: "Not reported yet.",
  },
  devices: {
    claimed_not_running: "A device someone is using isn't running.",
    alert_open: "A device alert is open.",
    no_report: "Not reported yet.",
  },
  spares: {
    below_target: "Fewer spare devices are ready than wanted, so some first starts are slower.",
    none_ready: "No spare devices are ready, so first starts are slow.",
    no_report: "Not reported yet.",
  },
  proxy: {
    selfcheck_failed: "The self-check found a problem with the web proxy.",
    alert_open: "A web proxy alert is open.",
    no_report: "Not reported yet.",
  },
};

const OK_WORDS: Record<HealthLineKey, string> = {
  server: "Switch is answering.",
  devices: "Devices are running.",
  spares: "Spare devices are ready.",
  proxy: "The web proxy is working.",
};

/** What to do about a line that isn't green. */
const ACTIONS: Record<HealthLineKey, string> = {
  server: "Run the self-check from a terminal, and give your agent its output.",
  devices: "Run the self-check from a terminal: it names the device's problem.",
  spares: "Spares refill on their own. If this stays, run the self-check from a terminal.",
  proxy: "Run the self-check from a terminal, and give your agent its output.",
};

/** Each alert's code, in words a customer can act on. A code not listed reads as "An alert is open". */
export const ALERT_WORDS: Record<string, string> = {
  A1: "A device was stopped by the cluster to free room",
  A2: "A device keeps restarting",
  A3: "A safety check failed",
  A4: "One of the cluster's computers is low on memory or can't be read",
  A5: "A device's memory use can't be read",
  A6: "A Switch service is running fewer copies than it should",
  A7: "The cluster's report to Switch is late",
  A8: "A device couldn't be paused",
  A9: "A device couldn't be turned off",
  A10: "The most devices allowed has been reached",
  A11: "The cluster's manager made many changes at once",
  A12: "A device was removed without a reason on record",
  A13: "A device's removal is stuck",
  A14: "The cluster's device list is nearly full",
  A15: "Devices from the older version are waiting to be moved",
  A16: "Devices from the older version are overdue to be moved",
  A17: "A device update was moved back",
  A18: "A device update is stuck",
  A19: "A device wasn't moved to the new version",
  A20: "A device woke on an old version",
  A23: "A device's move back to the previous version failed",
  A24: "A device was held back from an urgent update",
  A25: "Updates are paused until there's room",
  A26: "A device couldn't find room to start and gave up",
  A27: "A device update needs a person to look at it",
};

const TONE_ORDER: Record<Tone, number> = { ok: 0, unknown: 1, warning: 2, critical: 3 };

function worst(tones: Tone[]): Tone {
  return tones.reduce<Tone>((a, b) => (TONE_ORDER[b] > TONE_ORDER[a] ? b : a), "ok");
}

function fmtCount(value: number | null): string {
  return value === null ? NOT_REPORTED : String(value);
}

/** "08:12 today", "08:12 yesterday" or "14 Jan, 08:12", in the reader's own
 * time; null when the time can't be read. */
export function when(iso: string | null, now: Date): string | null {
  if (iso === null) return null;
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return null;
  const time = at.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  const day = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const days = Math.round((day(now) - day(at)) / 86_400_000);
  if (days === 0) return `${time} today`;
  if (days === 1) return `${time} yesterday`;
  return `${at.toLocaleDateString(undefined, { day: "numeric", month: "short" })}, ${time}`;
}

function dollars(value: number): string {
  return `$${Math.round(value).toLocaleString("en-US")}`;
}

/** The line under the title: "AWS account acme-switch (…9012) · eu-west-2".
 * Never a full account id. Null when nothing about the account was reported. */
export function accountLine(deployment: Deployment | null): string | null {
  if (deployment === null) return null;
  const last4 = deployment.accountLast4 === null ? null : `…${deployment.accountLast4}`;
  let account: string | null = null;
  if (deployment.accountAlias !== null) {
    account = `AWS account ${deployment.accountAlias}${last4 === null ? "" : ` (${last4})`}`;
  } else if (last4 !== null) {
    account = `AWS account ${last4}`;
  }
  const parts = [account, deployment.region].filter((p): p is string => p !== null);
  return parts.length === 0 ? null : parts.join(" · ");
}

export interface Pill {
  tone: Tone;
  label: string;
}

/** The pill beside the title: the worst state on the page, the cluster's
 * health and the Problems card both, so a failed check is never shown beside
 * "Healthy". Red "Needs attention" for anything critical, amber "Check" for a
 * warning, and "Healthy" only when Problems is empty. */
export function pill(report: ClusterReport, now: Date): Pill {
  const found = problems(report, now);
  const health = report.health?.state ?? "unknown";
  if (health === "critical" || found.some((p) => p.tone === "critical")) {
    return { tone: "critical", label: "Needs attention" };
  }
  if (health === "warning" || found.length > 0) return { tone: "warning", label: "Check" };
  if (health === "unknown") return { tone: "unknown", label: "Not reported yet" };
  return { tone: "ok", label: "Healthy" };
}

/** Whether the cluster has reported nothing yet: shown as the empty state. */
export function noReportYet(report: ClusterReport): boolean {
  const health = report.health;
  const linesUnknown =
    health === null || HEALTH_LINES.every((key) => (health.lines[key]?.state ?? "unknown") === "unknown");
  return linesUnknown && (report.selfcheck === null || report.selfcheck.state === "never_run");
}

export const EMPTY_STATE = "Your cluster hasn't reported yet. It appears here a few minutes after install.";

function unreadable(title: string, what: string): CardView {
  return { title, tone: "unknown", lines: [{ tone: "unknown", text: `Couldn't read ${what}.` }], footer: "", unreadable: true };
}

function lineWords(key: HealthLineKey, state: LineState, reason: string | null): string {
  if (state === "ok") return OK_WORDS[key];
  const known = reason === null ? undefined : REASONS[key][reason];
  if (known !== undefined) return known;
  return state === "unknown" ? "Not reported yet." : "Needs a look.";
}

export function healthCard(health: Health | null, deployment: Deployment | null, generatedAt: string | null, now: Date): CardView {
  if (health === null) return unreadable("Health", "the cluster's health");
  const lines: ViewLine[] = HEALTH_LINES.map((key) => {
    const line = health.lines[key];
    const state = line?.state ?? "unknown";
    return { tone: state, text: `${LINE_LABELS[key]}: ${lineWords(key, state, line?.reason ?? null)}` };
  });
  const alertSet = deployment?.alertTargetSet ?? null;
  lines.push(
    alertSet === null
      ? { tone: "unknown", text: `Alert email: ${NOT_REPORTED}` }
      : alertSet
        ? { tone: "ok", text: "Alert email set" }
        : { tone: "warning", text: "Alert email not set. See How to update." },
  );
  const checked = when(generatedAt, now);
  return {
    title: "Health",
    tone: worst(lines.slice(0, HEALTH_LINES.length).map((l) => l.tone)),
    lines,
    footer: checked === null ? "" : `Checked ${checked}`,
  };
}

export function versionCard(version: Version | null): CardView {
  if (version === null) return unreadable("Version", "the version");
  const lines: ViewLine[] = [
    { tone: version.core === null ? "unknown" : "ok", text: `Switch ${version.core ?? NOT_REPORTED}` },
    { tone: version.boxImage === null ? "unknown" : "ok", text: `Cloud devices ${version.boxImage ?? NOT_REPORTED}` },
  ];
  if (version.updateMode !== null) {
    lines.push({
      tone: "ok",
      text: version.updateMode === "pinned" ? "Updates: pinned (you choose when)" : "Updates: automatic",
    });
  }
  if (version.rolloutTarget !== null) {
    const stage = version.rolloutStage === null ? "" : ` (${version.rolloutStage})`;
    lines.push({ tone: "ok", text: `Cloud devices updating to ${version.rolloutTarget}${stage}` });
  }
  if (version.blocked > 0) {
    lines.push({ tone: "warning", text: "The cloud devices' update is paused." });
  }
  return { title: "Version", tone: worst(lines.map((l) => l.tone)), lines, footer: "How to update", icons: false };
}

export function devicesCard(devices: Devices | null): CardView {
  if (devices === null) return unreadable("Devices", "the devices");
  const known = (...values: (number | null)[]): Tone => (values.some((v) => v === null) ? "unknown" : "ok");
  const lines: ViewLine[] = [
    {
      tone: known(devices.live, devices.asleep, devices.spareReady),
      text: `${fmtCount(devices.live)} in use · ${fmtCount(devices.asleep)} asleep · ${fmtCount(devices.spareReady)} spare`,
    },
    { tone: known(devices.ceiling), text: `Most devices allowed: ${fmtCount(devices.ceiling)}` },
    { tone: known(devices.perPersonLimit), text: `Devices per person: ${fmtCount(devices.perPersonLimit)}` },
  ];
  if (devices.nodesBox !== null) {
    const ready = devices.nodesReady ?? 0;
    lines.push({
      tone: ready < devices.nodesBox ? "warning" : "ok",
      text: `Device capacity: ${fmtCount(devices.nodesReady)} of ${devices.nodesBox} ready`,
    });
  }
  return {
    title: "Devices",
    tone: worst(lines.map((l) => l.tone)),
    icons: false,
    lines,
    footer: "Limits are set at install. Change them by re-running the install from a terminal.",
  };
}

const COST_WHY: Record<string, string> = {
  not_connected: "The install hasn't given Switch permission to read your AWS cost.",
  no_permission: "Switch isn't allowed to read your AWS cost.",
};

export const ACCOUNT_WIDE_TITLE = "Cost: whole AWS account";
export const ACCOUNT_WIDE_TAG = "Not just Switch";
export const ACCOUNT_WIDE_NOTE =
  "This is everything billed to this AWS account. To see Switch's cost on its own, turn on the switch:deployment cost tag in AWS Billing. Switch's figure then appears here within 24 hours.";

export function costCard(cost: Cost | null, now: Date): CardView {
  if (cost === null) return unreadable("Cost", "the cost");
  const updated = when(cost.updatedAt, now);
  const footer = `From your AWS billing${updated === null ? "" : ` · updated ${updated}`}`;
  if (cost.state === "unavailable" && cost.note === "loading") {
    // Just after a restart, before the first reading: not a problem to fix, and still no figure.
    return { title: "Cost", tone: "unknown", lines: [{ tone: "unknown", text: "Cost is loading…" }], footer: "", icons: false };
  }
  if (cost.state === "unavailable" || cost.monthToDateUsd === null) {
    // Never a figure: an unknown cost is not $0.
    const why = (cost.note !== null ? COST_WHY[cost.note] : undefined) ?? null;
    const lines: ViewLine[] = [{ tone: "unknown", text: "Cost isn't connected yet." }];
    if (why !== null) lines.push({ tone: "unknown", text: why });
    lines.push({ tone: "unknown", text: "See How to update to turn it on." });
    return { title: "Cost", tone: "unknown", lines, footer: "", icons: false };
  }
  if (cost.state === "account_wide") {
    // Everything billed to the account, not Switch's own cost: said in the title and a tag, the figure quiet, and
    // no forecast (a whole-account projection says nothing about Switch).
    return {
      title: ACCOUNT_WIDE_TITLE,
      tag: ACCOUNT_WIDE_TAG,
      tone: "unknown",
      icons: false,
      lines: [
        { tone: "unknown", text: `${dollars(cost.monthToDateUsd)} so far this month`, style: "secondary" },
        { tone: "unknown", text: ACCOUNT_WIDE_NOTE },
      ],
      footer: "From your AWS billing · updated daily",
    };
  }
  const lines: ViewLine[] = [
    { tone: "ok", text: `About ${dollars(cost.monthToDateUsd)} so far this month`, style: "headline" },
  ];
  if (cost.forecastUsd !== null) lines.push({ tone: "ok", text: `Estimate for the month: ~${dollars(cost.forecastUsd)}` });
  return { title: "Cost", tone: "ok", lines, footer, icons: false };
}

export function selfcheckStale(selfcheck: SelfCheck | null, now: Date): boolean {
  if (selfcheck === null || selfcheck.ranAt === null) return false;
  const at = new Date(selfcheck.ranAt).getTime();
  return !Number.isNaN(at) && now.getTime() - at > STALE_SELFCHECK_MS;
}

export const RUN_SELFCHECK = "./selfcheck.sh all";

const CHECK_TONE: Record<"pass" | "fail" | "warn" | "info", Tone> = {
  pass: "ok",
  fail: "critical",
  warn: "warning",
  info: "unknown",
};
const CHECK_WORD: Record<"pass" | "fail" | "warn" | "info", string> = {
  pass: "Passed:",
  fail: "Failed:",
  warn: "Warning:",
  info: "Note:",
};

export function selfcheckCard(selfcheck: SelfCheck | null, now: Date): CardView {
  if (selfcheck === null) return unreadable("Last self-check", "the last self-check");
  if (selfcheck.state === "never_run") {
    return {
      title: "Last self-check",
      tone: "unknown",
      lines: [
        { tone: "unknown", text: "No self-check has reported yet." },
        { tone: "unknown", text: `Run one from a terminal: ${RUN_SELFCHECK}` },
      ],
      footer: "",
    };
  }
  const lines: ViewLine[] = [];
  let details: ViewLine[] | undefined;
  if (selfcheck.results !== null && selfcheck.results.length > 0) {
    const results = selfcheck.results;
    const passed = results.filter((r) => r.state === "pass").length;
    const toLine = (r: (typeof results)[number]): ViewLine => ({
      tone: CHECK_TONE[r.state],
      text: `${CHECK_WORD[r.state]} ${r.check}${r.reason === "" ? "" : `: ${r.reason}`}`,
    });
    lines.push({
      tone: results.some((r) => r.state === "fail") ? "critical" : results.some((r) => r.state === "warn") ? "warning" : "ok",
      text: `${passed} of ${results.length} checks passed`,
    });
    // Worst first: failures, then warnings, then notes. WARN and INFO stay visible.
    for (const state of ["fail", "warn", "info"] as const) {
      lines.push(...results.filter((r) => r.state === state).map(toLine));
    }
    details = results.map(toLine);
  } else if (selfcheck.state === "pass") {
    lines.push({ tone: "ok", text: "Every check passed" });
  } else {
    const n = selfcheck.failed.length;
    lines.push({ tone: "critical", text: `${n === 0 ? "A check" : `${n} ${n === 1 ? "check" : "checks"}`} failed` });
    lines.push(
      ...selfcheck.failed.map((f): ViewLine => ({ tone: "critical", text: f.reason === "" ? f.check : `${f.check}: ${f.reason}` })),
    );
  }
  if (selfcheckStale(selfcheck, now)) {
    lines.push({ tone: "warning", text: "Stale: it last ran over 2 hours ago, and should run every hour." });
  }
  lines.push({ tone: "ok", text: `Run again from a terminal: ${RUN_SELFCHECK}` });
  const ran = when(selfcheck.ranAt, now);
  return {
    title: "Last self-check",
    tone: worst(lines.map((l) => l.tone)),
    lines,
    footer: ran ?? "",
    ...(details === undefined ? {} : { details }),
  };
}

/** Everything amber or red, with what to do. */
export function problems(report: ClusterReport, now: Date): Problem[] {
  const found: Problem[] = [];
  const health = report.health;
  if (health !== null) {
    for (const key of HEALTH_LINES) {
      const line = health.lines[key];
      if (line === null || (line.state !== "warning" && line.state !== "critical")) continue;
      found.push({ tone: line.state, text: `${LINE_LABELS[key]}: ${lineWords(key, line.state, line.reason)}`, action: ACTIONS[key] });
    }
    const emailSet = report.deployment?.alertTargetSet === true;
    for (const alert of health.alerts) {
      if (alert.severity === "info") continue;
      found.push({
        tone: alert.severity,
        text: `${ALERT_WORDS[alert.id] ?? "An alert is open"}.`,
        action: `Details: run ${RUN_SELFCHECK}${emailSet ? ". Your alert email has more." : ""}`,
        code: alert.count > 1 ? `${alert.id}, ${alert.count} open` : alert.id,
      });
    }
  }
  if (report.deployment?.alertTargetSet === false) {
    found.push({ tone: "warning", text: "Alert email not set.", action: "Set one by re-running the install: see How to update." });
  }
  const selfcheck = report.selfcheck;
  if (selfcheck !== null) {
    const failing = selfcheck.results?.filter((r) => r.state === "fail") ?? selfcheck.failed;
    const warning = selfcheck.results?.filter((r) => r.state === "warn") ?? [];
    const what = (reason: string) => (reason === "" ? "Run the self-check from a terminal." : reason);
    for (const f of failing) found.push({ tone: "critical", text: `Self-check: ${f.check} failed.`, action: what(f.reason) });
    for (const w of warning) found.push({ tone: "warning", text: `Self-check: ${w.check} warned.`, action: what(w.reason) });
    if (selfcheck.state === "fail" && failing.length === 0) {
      found.push({ tone: "critical", text: "The self-check failed.", action: what("") });
    }
  }
  if (selfcheckStale(selfcheck, now)) {
    found.push({ tone: "warning", text: "The self-check hasn't run for over 2 hours.", action: `Run one from a terminal: ${RUN_SELFCHECK}` });
  }
  if ((report.version?.blocked ?? 0) > 0) {
    found.push({ tone: "warning", text: "The cloud devices' update is paused.", action: "Run the self-check from a terminal: it says why." });
  }
  return found.sort((a, b) => TONE_ORDER[b.tone] - TONE_ORDER[a.tone]);
}

export function problemsCard(report: ClusterReport, now: Date): CardView {
  const found = problems(report, now);
  return {
    title: "Problems",
    tone: worst(found.map((p) => p.tone)),
    lines:
      found.length === 0
        ? [{ tone: "ok", text: "None right now" }]
        : found.map((p): ViewLine => ({
            tone: p.tone,
            text: `${p.text} ${p.action}`,
            ...(p.code === undefined ? {} : { code: p.code }),
          })),
    footer: "Shown here if a check fails, a device won't start, or a limit is near.",
  };
}

/** The six cards, in the page's order. */
export function cards(report: ClusterReport, now: Date): CardView[] {
  return [
    healthCard(report.health, report.deployment, report.generatedAt, now),
    versionCard(report.version),
    devicesCard(report.devices),
    costCard(report.cost, now),
    selfcheckCard(report.selfcheck, now),
    problemsCard(report, now),
  ];
}
