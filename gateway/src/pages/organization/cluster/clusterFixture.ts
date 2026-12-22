/** Answers of `GET /gateway/org/{org_id}/cluster` (contract v2) for tests: a
 * healthy cluster, and the states each card must handle. Made-up values. */

export const HEALTHY = {
  generated_at: "2026-12-22T08:12:00Z",
  deployment: { aws_account_alias: "acme-switch", aws_account_last4: "9012", region: "eu-west-2", alert_target_set: true },
  health: {
    state: "ok",
    lines: {
      server: { state: "ok", reason: null },
      devices: { state: "ok", reason: null },
      spares: { state: "ok", reason: null },
      proxy: { state: "ok", reason: null },
    },
    alerts: [],
  },
  version: {
    core: "0.9.0",
    box_image: "0.9.0",
    update_mode: "pinned",
    rollout: { target: null, stage: null, blocked: [] },
  },
  devices: {
    live: 9,
    asleep: 3,
    spare_ready: 5,
    spare_target: 5,
    ceiling: 60,
    per_person_limit: 3,
    nodes: { box: 3, ready: 3 },
  },
  cost: {
    state: "ok",
    month_to_date_usd: 1240.4,
    forecast_usd: 1900,
    updated_at: "2026-12-22T06:00:00Z",
    note: null,
  },
  selfcheck: { state: "pass", ran_at: "2026-12-22T08:12:00Z", failed: [] },
};

/** Just installed: nothing has reported. */
export const NOT_REPORTED_YET = {
  generated_at: "2026-12-22T08:12:00Z",
  deployment: { aws_account_alias: null, aws_account_last4: "9012", region: "eu-west-2", alert_target_set: false },
  health: {
    state: "unknown",
    lines: {
      server: { state: "unknown", reason: "no_report" },
      devices: { state: "unknown", reason: "no_report" },
      spares: { state: "unknown", reason: "no_report" },
      proxy: { state: "unknown", reason: "no_report" },
    },
    alerts: [],
  },
  version: { core: "0.9.0", box_image: null, update_mode: "pinned", rollout: { target: null, stage: null, blocked: [] } },
  devices: {
    live: 0,
    asleep: 0,
    spare_ready: 0,
    spare_target: 2,
    ceiling: 60,
    per_person_limit: 3,
    nodes: { box: 0, ready: 0 },
  },
  cost: { state: "unavailable", month_to_date_usd: null, forecast_usd: null, updated_at: null, note: "not_connected" },
  selfcheck: { state: "never_run", ran_at: null, failed: [] },
};

/** A claimed device not running, the proxy failing, and no spares. */
export const NEEDS_ATTENTION = {
  ...HEALTHY,
  health: {
    state: "critical",
    lines: {
      server: { state: "ok", reason: null },
      devices: { state: "critical", reason: "claimed_not_running" },
      spares: { state: "critical", reason: "none_ready" },
      proxy: { state: "warning", reason: "selfcheck_failed" },
    },
    alerts: [{ id: "A7", severity: "critical", count: 2, since: "2026-12-22T07:50:00Z" }],
  },
  selfcheck: {
    state: "fail",
    ran_at: "2026-12-22T08:12:00Z",
    failed: [{ check: "boxes: claimed devices", reason: "1 not running after 2 minutes" }],
  },
};
