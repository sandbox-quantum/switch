import { z } from 'zod';

/** One dimension of an addressing rule: `"*"` for any, else the ids it lists (none matches nobody). */
const dimensionSchema = z.union([z.literal('*'), z.array(z.string())]);

/**
 * One allow-rule of an agent's addressing policy, as Switch stores it
 * (`switch_core/addressing.py`): a sender is let in when the rule matches its
 * room, the room's group, and who it is.
 */
export const addressingRuleSchema = z.object({
  rooms: dimensionSchema,
  room_groups: dimensionSchema,
  users: dimensionSchema,
  agents: dimensionSchema,
  owner: z.boolean(),
  owner_agents: z.boolean(),
  platform: z.boolean(),
});
export type AddressingRule = z.infer<typeof addressingRuleSchema>;

/** Who may address an agent; null is open to anyone, and so is a policy with no rules. */
export const addressingPolicySchema = z.object({ rules: z.array(addressingRuleSchema) }).nullable();
export type AddressingPolicy = z.infer<typeof addressingPolicySchema>;

/** A rule as a client writes it: the symbolic subjects left out read as false, as they do on the server. */
export type AddressingRuleInput = Omit<AddressingRule, 'owner' | 'owner_agents' | 'platform'> &
  Partial<Pick<AddressingRule, 'owner' | 'owner_agents' | 'platform'>>;

/** A policy as a client writes it; null opens the agent to anyone. */
export type AddressingPolicyInput = { rules: AddressingRuleInput[] } | null;

/**
 * Owner-only addressing: the owner alone, none of the owner's agents, as
 * Switch Console sends it.
 */
export const OWNER_ONLY_POLICY: NonNullable<AddressingPolicy> = {
  rules: [
    {
      rooms: '*',
      room_groups: '*',
      users: [],
      agents: [],
      owner: true,
      owner_agents: false,
      platform: false,
    },
  ],
};
