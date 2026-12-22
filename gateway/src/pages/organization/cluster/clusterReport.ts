/** Organization settings › Cluster: what Core answers at
 * `GET /gateway/org/{org_id}/cluster`, read defensively.
 *
 * The answer comes from several sources (open alerts, the box operator's
 * latest report, Cost Explorer, the latest self-check), any of which may be
 * missing, and an older operator may report fewer fields. So each section is
 * read on its own: one that is absent or malformed reads as null, and its card
 * says it couldn't be read while the other cards still show. A field missing
 * inside a section reads as null too, shown as "not reported", never as zero.
 *
 * Counts, states and fixed codes only: the answer carries no person's name or
 * e-mail, and no full account id. */

export type LineState = "ok" | "warning" | "critical" | "unknown";
export type HealthLineKey = "server" | "devices" | "spares" | "proxy";
export const HEALTH_LINES: readonly HealthLineKey[] = ["server", "devices", "spares", "proxy"];

export interface HealthLine {
  state: LineState;
  /** A fixed code the page turns into words, or null. */
  reason: string | null;
}

export interface Alert {
  id: string;
  severity: "warning" | "critical" | "info";
  count: number;
  since: string | null;
}

export interface Deployment {
  accountAlias: string | null;
  /** Exactly four digits, or null. */
  accountLast4: string | null;
  region: string | null;
  alertTargetSet: boolean | null;
}

export interface Health {
  state: LineState;
  lines: Record<HealthLineKey, HealthLine | null>;
  alerts: Alert[];
}

export interface Version {
  core: string | null;
  boxImage: string | null;
  updateMode: "pinned" | "automatic" | null;
  rolloutTarget: string | null;
  rolloutStage: string | null;
  blocked: number;
}

export interface Devices {
  live: number | null;
  asleep: number | null;
  spareReady: number | null;
  spareTarget: number | null;
  ceiling: number | null;
  perPersonLimit: number | null;
  nodesBox: number | null;
  nodesReady: number | null;
}

export type CostState = "ok" | "account_wide" | "unavailable";

export interface Cost {
  state: CostState;
  monthToDateUsd: number | null;
  forecastUsd: number | null;
  updatedAt: string | null;
  note: string | null;
}

export type CheckState = "pass" | "fail" | "warn" | "info";

export interface SelfCheck {
  state: "pass" | "fail" | "never_run";
  ranAt: string | null;
  failed: { check: string; reason: string }[];
  /** Every check's own result (contract v2.2), or null from a Core that
   * sends only `failed`. */
  results: { check: string; state: CheckState; reason: string }[] | null;
}

export interface ClusterReport {
  generatedAt: string | null;
  deployment: Deployment | null;
  health: Health | null;
  version: Version | null;
  devices: Devices | null;
  cost: Cost | null;
  selfcheck: SelfCheck | null;
}

type Raw = Record<string, unknown>;

function record(value: unknown): Raw | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as Raw) : null;
}

/** A short single-line string, or null: nothing from the answer reaches the
 * page longer than a line. */
function text(value: unknown, max = 200): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (trimmed === "" || trimmed.length > max || /[\r\n]/.test(trimmed)) return null;
  return trimmed;
}

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
}

function amount(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[]): T | null {
  return typeof value === "string" && (allowed as readonly string[]).includes(value) ? (value as T) : null;
}

const LINE_STATES: readonly LineState[] = ["ok", "warning", "critical", "unknown"];

function line(value: unknown): HealthLine | null {
  const raw = record(value);
  if (raw === null) return null;
  const state = oneOf(raw.state, LINE_STATES);
  if (state === null) return null;
  // A code is a short slug; anything else is not shown.
  const reason = typeof raw.reason === "string" && /^[a-z0-9_]{1,64}$/.test(raw.reason) ? raw.reason : null;
  return { state, reason };
}

/** An account name to show: never a full account id, whatever was sent. */
function alias(value: unknown): string | null {
  const name = text(value, 63);
  if (name === null || !/^[a-z0-9-]+$/.test(name)) return null;
  // Twelve digits in a row could be an account id: shown as none.
  return /\d{12}/.test(name) ? null : name;
}

function deployment(value: unknown): Deployment | null {
  const raw = record(value);
  if (raw === null) return null;
  const last4 = typeof raw.aws_account_last4 === "string" && /^\d{4}$/.test(raw.aws_account_last4)
    ? raw.aws_account_last4
    : null;
  const region = text(raw.region, 32);
  return {
    accountAlias: alias(raw.aws_account_alias),
    accountLast4: last4,
    region: region !== null && /^[a-z0-9-]+$/.test(region) ? region : null,
    alertTargetSet: typeof raw.alert_target_set === "boolean" ? raw.alert_target_set : null,
  };
}

function alerts(value: unknown): Alert[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    const raw = record(item);
    const id = raw === null ? null : text(raw.id, 16);
    if (raw === null || id === null || !/^[A-Z][0-9]{1,3}$/.test(id)) return [];
    return [
      {
        id,
        severity: oneOf(raw.severity, ["warning", "critical", "info"] as const) ?? "warning",
        count: count(raw.count) ?? 1,
        since: text(raw.since, 40),
      },
    ];
  });
}

function health(value: unknown): Health | null {
  const raw = record(value);
  if (raw === null) return null;
  const linesRaw = record(raw.lines) ?? {};
  const lines = Object.fromEntries(HEALTH_LINES.map((key) => [key, line(linesRaw[key])])) as Record<
    HealthLineKey,
    HealthLine | null
  >;
  return { state: oneOf(raw.state, LINE_STATES) ?? "unknown", lines, alerts: alerts(raw.alerts) };
}

/** A release name to show, never an image digest. */
function releaseName(value: unknown): string | null {
  const name = text(value, 80);
  if (name === null || name.includes("@") || /sha256/i.test(name) || /^[0-9a-f]{40,}$/.test(name)) return null;
  return name;
}

function version(value: unknown): Version | null {
  const raw = record(value);
  if (raw === null) return null;
  const rollout = record(raw.rollout) ?? {};
  return {
    core: releaseName(raw.core),
    boxImage: releaseName(raw.box_image),
    updateMode: oneOf(raw.update_mode, ["pinned", "automatic"] as const),
    rolloutTarget: releaseName(rollout.target),
    rolloutStage: text(rollout.stage, 40),
    blocked: Array.isArray(rollout.blocked) ? rollout.blocked.length : 0,
  };
}

function devices(value: unknown): Devices | null {
  const raw = record(value);
  if (raw === null) return null;
  const nodes = record(raw.nodes) ?? {};
  return {
    live: count(raw.live),
    asleep: count(raw.asleep),
    spareReady: count(raw.spare_ready),
    spareTarget: count(raw.spare_target),
    ceiling: count(raw.ceiling),
    perPersonLimit: count(raw.per_person_limit),
    nodesBox: count(nodes.box),
    nodesReady: count(nodes.ready),
  };
}

function cost(value: unknown): Cost | null {
  const raw = record(value);
  if (raw === null) return null;
  const state = oneOf(raw.state, ["ok", "account_wide", "unavailable"] as const);
  if (state === null) return null;
  const available = state !== "unavailable";
  return {
    state,
    // An unavailable cost has no amount, whatever was sent with it.
    monthToDateUsd: available ? amount(raw.month_to_date_usd) : null,
    forecastUsd: available ? amount(raw.forecast_usd) : null,
    updatedAt: text(raw.updated_at, 40),
    note: typeof raw.note === "string" && /^[a-z0-9_]{1,64}$/.test(raw.note) ? raw.note : null,
  };
}

function selfcheck(value: unknown): SelfCheck | null {
  const raw = record(value);
  if (raw === null) return null;
  const state = oneOf(raw.state, ["pass", "fail", "never_run"] as const);
  if (state === null) return null;
  const failed = Array.isArray(raw.failed)
    ? raw.failed.flatMap((item) => {
        const entry = record(item);
        const check = entry === null ? null : text(entry.check, 80);
        if (entry === null || check === null) return [];
        return [{ check, reason: text(entry.reason, 160) ?? "" }];
      })
    : [];
  const results = Array.isArray(raw.results)
    ? raw.results.flatMap((item) => {
        const entry = record(item);
        const check = entry === null ? null : text(entry.check, 80);
        const result = entry === null ? null : oneOf(entry.state, ["pass", "fail", "warn", "info"] as const);
        if (entry === null || check === null || result === null) return [];
        return [{ check, state: result, reason: text(entry.reason, 160) ?? "" }];
      })
    : null;
  return { state, ranAt: text(raw.ran_at, 40), failed, results };
}

/** Each section of the answer, read on its own. */
export function readClusterReport(body: unknown): ClusterReport {
  const raw = record(body) ?? {};
  return {
    generatedAt: text(raw.generated_at, 40),
    deployment: deployment(raw.deployment),
    health: health(raw.health),
    version: version(raw.version),
    devices: devices(raw.devices),
    cost: cost(raw.cost),
    selfcheck: selfcheck(raw.selfcheck),
  };
}
