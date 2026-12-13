import type { WorkflowSpec, WorkflowStarterView } from "@switch-console/chat-ui/model/workflow-types";

export interface WorkflowStarter {
  id: string;
  title: string;
  subtitle: string;
  logos: string[];
  source?: "builtin" | "template";
  templateId?: string | null;
  sampleEvent: {
    roomKey: string;
    label: string;
    body: string;
    reaction?: string;
  };
  spec: WorkflowSpec;
}

export function starterFromApi(view: WorkflowStarterView): WorkflowStarter {
  return {
    id: view.id,
    title: view.title,
    subtitle: view.subtitle,
    logos: view.logos,
    source: view.source ?? "builtin",
    templateId: view.template_id ?? null,
    sampleEvent: {
      roomKey: view.sample_event.room_key,
      label: view.sample_event.label,
      body: view.sample_event.body,
      reaction: view.sample_event.reaction ?? undefined,
    },
    spec: view.spec,
  };
}

export const WORKFLOW_STARTERS: readonly WorkflowStarter[] = [
  {
    id: "pagerduty-incident-response",
    title: "PagerDuty & Incident Response",
    subtitle: "Filter noisy alerts in triage and escalate SEV-1 incidents into a private war room.",
    logos: ["pagerduty", "datadog", "github", "notion"],
    sampleEvent: {
      roomKey: "triage",
      label: "Simulate SEV-1 alert",
      body: "SEV-1 checkout 5xx error rate at 4.3%: https://acme.pagerduty.com/incidents/P98765",
      reaction: "🚨",
    },
    spec: {
      title: "PagerDuty & Incident Response",
      description: "Two-room incident triage and private escalation workflow.",
      params: {
        incident: {
          type: "string",
          label: "Incident",
          default: "Checkout 5xx Spike",
        },
      },
      rooms: [
        {
          key: "triage",
          name: "#alerts-triage",
          require_private: false,
          role: "Filters noisy alerts, groups duplicates, and checks service health.",
          agents: [
            {
              name: "triage-bot",
              provider: "claude",
              auto_approve: false,
              addressing: "room",
            },
          ],
          triggers: [
            { kind: "url_pattern", pattern: "pagerduty_incident" },
            { kind: "reaction", emojis: ["rotating_light"] },
          ],
          skills: [{ id: "sev-triage", overrides: { error_rate_threshold_pct: 2.0 } }],
          docs: [],
          roles: [{ name: "on-call", exclusive: false }],
          kickoff: "Alerts triage is live. Drop PagerDuty links or react 🚨 to escalate.",
          connectors: [{ service: "pagerduty", tier: "read", scope: "Core Platform" }],
        },
        {
          key: "incident",
          name: "#incident-room",
          require_private: true,
          role: "Correlates Datadog spikes with recent GitHub deploys and drafts the postmortem.",
          agents: [
            {
              name: "deploy-investigator",
              provider: "claude",
              auto_approve: false,
              addressing: "room",
            },
            {
              name: "postmortem-scribe",
              provider: "gemini",
              auto_approve: false,
              addressing: "room",
            },
          ],
          triggers: [],
          skills: [{ id: "postmortem-drafter", overrides: {} }],
          docs: [
            {
              name: "Incident Timeline",
              description: "Running log of impact, root cause, and mitigation steps.",
              template: "# Incident Timeline\n\n- Impact:\n- Recent deploys:\n- Mitigation:\n",
            },
          ],
          roles: [{ name: "incident-commander", exclusive: true }],
          kickoff:
            "Incident room active for {incident}. @deploy-investigator tracks deploys; @postmortem-scribe maintains the Incident Timeline doc.",
          connectors: [
            { service: "datadog", tier: "read", scope: "checkout-api" },
            { service: "github", tier: "read", scope: "acme/api" },
            { service: "notion", tier: "write", scope: "Engineering Wiki" },
          ],
        },
      ],
      handoffs: [
        {
          from_room: "triage",
          to_room: "incident",
          label: "when 5xx error rate > 2% or 🚨",
          deterministic_reactions: ["rotating_light"],
          agent_criteria: "Escalate when 5xx error rate exceeds 2% or incident is SEV-1.",
        },
      ],
    },
  },
  {
    id: "pr-review-express",
    title: "PR Review Express",
    subtitle: "First-pass code and CI check review the moment a GitHub PR link lands in the room.",
    logos: ["github"],
    sampleEvent: {
      roomKey: "reviews",
      label: "Simulate PR link",
      body: "Ready for review: https://github.com/org/repo/pull/1",
      reaction: "👀",
    },
    spec: {
      title: "PR Review Express",
      description: "Fast single-room GitHub PR review workflow.",
      rooms: [
        {
          key: "reviews",
          name: "#pr-reviews",
          require_private: false,
          role: "Summarizes diffs, checks CI status, and flags risky changes.",
          agents: [
            {
              name: "pr-reviewer",
              provider: "claude",
              auto_approve: false,
              addressing: "room",
            },
          ],
          triggers: [
            { kind: "url_pattern", pattern: "github_pr" },
            { kind: "reaction", emojis: ["eyes"] },
          ],
          skills: [{ id: "pr-reviewer", overrides: {} }],
          docs: [],
          roles: [],
          kickoff: "PR Review Express is live. Paste a GitHub PR URL or react 👀 to trigger a review.",
          connectors: [{ service: "github", tier: "read", scope: null }],
        },
      ],
      handoffs: [],
    },
  },
  {
    id: "blank",
    title: "Start from a blank board",
    subtitle: "Design a custom single- or multi-room workflow from scratch with Switch Buddy.",
    logos: [],
    sampleEvent: {
      roomKey: "main",
      label: "Send test message",
      body: "Hello sandbox room — checking agent response.",
    },
    spec: {
      title: "Untitled Workflow",
      description: "",
      rooms: [
        {
          key: "main",
          name: "#workflow-room",
          require_private: false,
          role: "Describe what agents in this room should watch and handle.",
          agents: [
            {
              name: "workflow-agent",
              provider: "claude",
              auto_approve: false,
              addressing: "room",
            },
          ],
          triggers: [],
          skills: [],
          docs: [],
          roles: [],
          kickoff: "Workflow room is live.",
          connectors: [],
        },
      ],
      handoffs: [],
    },
  },
];

export const WORKFLOW_AI_SCHEMA_PROMPT = `Generate a portable Switch workflow bundle in YAML using schema \`switch.workflow/v1\`.
Output ONLY valid YAML (no secrets or credentials). The user will import this file directly into Switch Workflows and bind their own connectors locally.

\`\`\`yaml
schema: switch.workflow/v1
title: "<Concise workflow title>"
description: "<One-sentence summary>"
verification_scenarios:
  - "<Concrete test scenario Switch Buddy should verify in Sandbox>"
rooms:
  - key: "primary"
    name: "#room-name"
    require_private: false
    role: "<Clear room behavior instructions for the agents>"
    agents:
      - name: "agent-name"
        provider: "claude"   # claude | codex | gemini
        auto_approve: false
        addressing: "room"   # room | owner | owner-agents | anyone
        instructions: "<Optional agent-specific guidance>"
    triggers:
      - kind: "url_pattern"
        pattern: "github_pr" # github_pr | pagerduty_incident | linear_issue | datadog_monitor
      - kind: "reaction"
        emojis: ["eyes"]
    skills:
      - id: "pr-reviewer"
        overrides: {}
    docs: []
    roles: []
    kickoff: "<First message posted when going live>"
    connectors:
      - service: "github"    # optional connector slug; omit scope if user will pick later
        tier: "read"         # off | read | write | destructive
        scope: null
handoffs: []
# For multi-room workflows, add handoffs:
#   - from_room: "triage"
#     to_room: "incident"
#     label: "when 5xx > 2% or 🚨"
#     deterministic_reactions: ["rotating_light"]
#     agent_criteria: "Escalate when 5xx error rate exceeds 2%."
\`\`\`
`;

export function buildSpecFromPrompt(prompt: string): WorkflowSpec {
  const clean = prompt.trim();
  const title = clean.length > 52 ? `${clean.slice(0, 49)}...` : clean || "Custom Workflow";
  const lower = clean.toLowerCase();
  const wantsIncident =
    lower.includes("incident") || lower.includes("pagerduty") || lower.includes("alert");
  if (wantsIncident) {
    return { ...WORKFLOW_STARTERS[0].spec, title };
  }
  const wantsPr = lower.includes("pr") || lower.includes("pull request") || lower.includes("github");
  if (wantsPr) {
    return { ...WORKFLOW_STARTERS[1].spec, title };
  }
  return {
    ...WORKFLOW_STARTERS[2].spec,
    title,
    rooms: [
      {
        ...WORKFLOW_STARTERS[2].spec.rooms[0],
        role: clean || WORKFLOW_STARTERS[2].spec.rooms[0].role,
      },
    ],
  };
}
