import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SkillImportDialog } from '@renderer/features/library/skill-import-dialog';
import { RpcError } from '@shared/lib/ipc/rpc-error';

const workspaceRpc = vi.hoisted(() => ({
  getWorkspaceSkillsSettings: vi.fn(),
  pickSkillFolder: vi.fn(),
  pickSkillZip: vi.fn(),
  readDroppedSkillPath: vi.fn(),
  importSkill: vi.fn(),
  reimportSkill: vi.fn(),
  getSkill: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  rpc: { workspaces: workspaceRpc },
}));

describe('SkillImportDialog (browser)', () => {
  let container: HTMLDivElement;
  let root: Root;
  let queryClient: QueryClient;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    workspaceRpc.getWorkspaceSkillsSettings.mockResolvedValue({
      githubImportEnabled: false,
      workspaceGithubImportEnabled: true,
      orgGithubImportEnabled: true,
      serverFlagEnabled: false,
      disabledBy: 'server_flag',
    });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it('shows exact copy without wrapper when picking a folder with no SKILL.md', async () => {
    workspaceRpc.pickSkillFolder.mockRejectedValueOnce(
      new RpcError({
        __switchConsoleRpcError: true,
        code: 'SkillPickerError',
        message: "There's no SKILL.md in that folder.",
      } as unknown as ConstructorParameters<typeof RpcError>[0])
    );

    await act(async () => {
      root.render(
        <QueryClientProvider client={queryClient}>
          <SkillImportDialog workspaceId="ws-1" onClose={() => {}} onImported={() => {}} />
        </QueryClientProvider>
      );
    });

    const buttons = Array.from(document.body.querySelectorAll('button'));
    const pickBtn = buttons.find((b) => b.textContent?.includes('Choose a folder'));
    expect(pickBtn).toBeDefined();

    await act(async () => {
      pickBtn!.click();
      await Promise.resolve();
    });

    const bodyText = document.body.textContent ?? '';
    expect(bodyText).toContain("There's no SKILL.md in that folder.");
    expect(bodyText).not.toContain('Could not read that folder.');
  });
});
