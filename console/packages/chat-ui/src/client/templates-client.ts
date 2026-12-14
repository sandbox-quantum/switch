export type TemplateSkillPlanStatus =
  | 'new'
  | 'clash'
  | 'reused'
  | 'from_library'
  | 'built_in'
  | 'not_found';

export type TemplateSkillPlanRow = {
  slug: string;
  status: TemplateSkillPlanStatus;
  suggestedSlug: string | null;
  existingSkillId: string | null;
};

export type TemplateSkillStatusTone = 'success' | 'warning' | 'info' | 'default' | 'error';

export function templateSkillStatusMeta(row: TemplateSkillPlanRow): {
  label: string;
  tone: TemplateSkillStatusTone;
  description: string;
} {
  switch (row.status) {
    case 'new':
      return {
        label: 'New',
        tone: 'success',
        description: 'Added to your Library from this template.',
      };
    case 'clash':
      return {
        label: 'Name in use',
        tone: 'warning',
        description: 'You already have a different skill with this name.',
      };
    case 'reused':
      return {
        label: 'Reused',
        tone: 'info',
        description: 'Your copy from the last time you used this template.',
      };
    case 'from_library':
      return {
        label: 'From your Library',
        tone: 'info',
        description: 'Your existing Library skill.',
      };
    case 'built_in':
      return {
        label: 'Built in',
        tone: 'default',
        description: "Switch's own skill.",
      };
    case 'not_found':
      return {
        label: 'Not found',
        tone: 'error',
        description: `This template needs a skill called ${row.slug} that you don't have.`,
      };
  }
}

export type TemplateAgentSkillPlan = {
  agentSlot: string;
  agentName: string;
  skills: TemplateSkillPlanRow[];
};

export type TemplatePreviewResult = {
  skillPlan: TemplateAgentSkillPlan[];
  waitingForInputs?: boolean;
};

export type TemplateRunProblem = {
  slot: string;
  code: string;
  message: string;
};

export type TemplateRunAgent = {
  slot: string;
  name: string;
  description: string;
  displayName: string;
  instructions: string | null;
  provider: string;
  machine: string;
  model: string | null;
  advancedConfig: Record<string, unknown> | null;
  isolation: string | null;
  autoMode: boolean;
  autoApprove: string[];
  directory: string | null;
  addressing: string | null;
  connections: string[];
  skills?: (string | Record<string, unknown>)[];
};

export type ProvisionedRoom = {
  id: string;
  name: string;
  description: string | null;
  created: string;
};

export type TemplateRunResult =
  | {
      kind: 'created';
      createdAgents: {
        slot: string;
        agentId: string;
        name: string;
        machine: { id: string; name: string };
        listening: boolean;
      }[];
      room: ProvisionedRoom | null;
    }
  | {
      kind: 'refused';
      code: string;
      message: string;
      problems: TemplateRunProblem[];
      leftBehind: string[];
    };

export type TemplatesClientDeps = {
  call: (path: string, request: { method?: string; body?: unknown }) => Promise<Response>;
};

export function createTemplatesClient(deps: TemplatesClientDeps) {
  return {
    async runTemplateWithAgents(body: {
      agents: TemplateRunAgent[];
      yamlText: string | null;
      inputs: Record<string, string | number | boolean>;
      templateName: string;
      templateId?: string | null;
      skillResolutions?: Record<string, string>;
    }): Promise<TemplateRunResult> {
      return postTemplateRun(deps, '/rooms/from-template', {
        agents: body.agents.map((a) => ({
          slot: a.slot,
          name: a.name,
          description: a.description,
          display_name: a.displayName,
          instructions: a.instructions,
          provider: a.provider,
          machine: a.machine,
          model: a.model,
          advanced_config: a.advancedConfig,
          isolation: a.isolation,
          auto_mode: a.autoMode,
          auto_approve: a.autoApprove,
          directory: a.directory,
          addressing: a.addressing,
          connections: a.connections,
          ...(a.skills && a.skills.length > 0 ? { skills: a.skills } : {}),
        })),
        yaml: body.yamlText,
        inputs: body.inputs,
        template_name: body.templateName,
        ...(body.templateId ? { template_id: body.templateId } : {}),
        ...(body.skillResolutions && Object.keys(body.skillResolutions).length > 0
          ? { skill_resolutions: body.skillResolutions }
          : {}),
      });
    },

    async previewTemplate(
      templateId: string,
      body?: {
        template?: string;
        inputs?: Record<string, unknown>;
        filled?: Record<string, string>;
      }
    ): Promise<TemplatePreviewResult> {
      const res = await deps.call(`/templates/${encodeURIComponent(templateId)}/preview`, {
        method: 'POST',
        body: body ?? {},
      });
      if (!res.ok) {
        throw new Error(`Template preview failed: ${res.status} ${res.statusText}`);
      }
      const json = (await res.json()) as {
        waiting_for_inputs?: boolean;
        skill_plan?: {
          agent_slot: string;
          agent_name: string;
          skills: {
            slug: string;
            status: TemplateSkillPlanStatus;
            suggested_slug?: string | null;
            existing_skill_id?: string | null;
          }[];
        }[];
      };
      return {
        waitingForInputs: Boolean(json.waiting_for_inputs),
        skillPlan: (json.skill_plan ?? []).map((group) => ({
          agentSlot: group.agent_slot,
          agentName: group.agent_name,
          skills: (group.skills ?? []).map((row) => ({
            slug: row.slug,
            status: row.status,
            suggestedSlug: row.suggested_slug ?? null,
            existingSkillId: row.existing_skill_id ?? null,
          })),
        })),
      };
    },

    async runTemplateDocument(body: {
      template: string;
      inputs: Record<string, string | number | boolean>;
      filled: Record<string, string>;
      templateName: string;
      templateId: string | null;
      skillResolutions?: Record<string, string>;
    }): Promise<TemplateRunResult> {
      return postTemplateRun(deps, '/rooms/from-template-document', {
        template: body.template,
        inputs: body.inputs,
        filled: body.filled,
        template_name: body.templateName,
        ...(body.templateId !== null ? { template_id: body.templateId } : {}),
        ...(body.skillResolutions && Object.keys(body.skillResolutions).length > 0
          ? { skill_resolutions: body.skillResolutions }
          : {}),
      });
    },
  };
}

async function postTemplateRun(
  deps: TemplatesClientDeps,
  path: string,
  body: Record<string, unknown>
): Promise<TemplateRunResult> {
  const res = await deps.call(path, { method: 'POST', body });
  if (!res.ok) {
    if (res.status === 409 || res.status === 400 || res.status === 422) {
      const json = (await res.json().catch(() => ({}))) as {
        code?: string;
        detail?: string | { error_code?: string; message?: string; slug?: string };
        problems?: TemplateRunProblem[];
        left_behind?: string[];
      };
      if (json.detail && typeof json.detail === 'object' && json.detail.message) {
        return {
          kind: 'refused',
          code: json.detail.error_code ?? 'invalid_skills',
          message: json.detail.message,
          problems: [],
          leftBehind: [],
        };
      }
      if (json.code && typeof json.detail === 'string') {
        return {
          kind: 'refused',
          code: json.code,
          message: json.detail,
          problems: json.problems ?? [],
          leftBehind: json.left_behind ?? [],
        };
      }
      if (typeof json.detail === 'string') {
        if (res.status === 422) {
          return {
            kind: 'refused',
            code: 'invalid_skills',
            message: json.detail,
            problems: [],
            leftBehind: [],
          };
        }
        throw new Error(json.detail);
      }
    }
    throw new Error(`Template run failed: ${res.status} ${res.statusText}`);
  }
  const json = (await res.json()) as {
    created_agents: {
      slot: string;
      agent_id: string;
      name: string;
      machine: { id: string; name: string };
      listening: boolean;
    }[];
    room: {
      id?: string;
      room_id?: string;
      name?: string;
      room_name?: string;
      description?: string | null;
      created?: string;
    } | null;
  };
  const rawRoom = json.room;
  const roomId = rawRoom ? (rawRoom.room_id ?? rawRoom.id ?? '') : '';
  const room: ProvisionedRoom | null =
    rawRoom && roomId
      ? {
          id: roomId,
          name: rawRoom.room_name ?? rawRoom.name ?? '',
          description: rawRoom.description ?? null,
          created: rawRoom.created ?? '',
        }
      : null;
  return {
    kind: 'created',
    createdAgents: json.created_agents.map((a) => ({
      slot: a.slot,
      agentId: a.agent_id,
      name: a.name,
      machine: a.machine,
      listening: a.listening,
    })),
    room,
  };
}
