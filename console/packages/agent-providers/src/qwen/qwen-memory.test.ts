import { describe, expect, it } from 'vitest';
import { PROVIDER_RUNTIMES, providerAgentEnvironment } from '../providers/registry';

describe("a Qwen Code agent's saved memory", () => {
  it('is kept under its own state root, so no two agents share it', () => {
    const one = providerAgentEnvironment('qwen', '/data/watchers/agent-1');
    const two = providerAgentEnvironment('qwen', '/data/watchers/agent-2');
    expect(one).toEqual({ QWEN_CODE_MEMORY_BASE_DIR: '/data/watchers/agent-1/provider-memory' });
    expect(two).toEqual({ QWEN_CODE_MEMORY_BASE_DIR: '/data/watchers/agent-2/provider-memory' });
  });

  it('is joined in the style of the root it is under, which may be another machine’s', () => {
    expect(providerAgentEnvironment('qwen', 'C:\\Users\\a\\watchers\\agent-1')).toEqual({
      QWEN_CODE_MEMORY_BASE_DIR: 'C:\\Users\\a\\watchers\\agent-1\\provider-memory',
    });
  });

  it('moves nothing else: settings, provider setup and sessions stay where Qwen keeps them', () => {
    const env = providerAgentEnvironment('qwen', '/data/watchers/agent-1');
    expect(Object.keys(env)).toEqual(['QWEN_CODE_MEMORY_BASE_DIR']);
  });

  it('is, beside Hermes’ own profile, the only thing any provider keeps per agent this way', () => {
    expect(
      PROVIDER_RUNTIMES.filter((runtime) => runtime.agentEnvironment).map((runtime) => runtime.id)
    ).toEqual(['qwen', 'hermes']);
    expect(providerAgentEnvironment('claude', '/data/watchers/agent-1')).toEqual({});
  });
});
