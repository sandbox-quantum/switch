import { DEFAULT_SKILL_LIMITS } from '@switch-console/chat-ui/model/skill-files';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { SkillFilesEditor, hasCompanionFileErrors, rowsFromFilesMap } from '@renderer/features/library/skill-files-editor';
import { SkillImportDialog } from '@renderer/features/library/skill-import-dialog';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const rpcMock = vi.hoisted(() => ({
  getSkillLimits: vi.fn(),
  importSkill: vi.fn(),
  reimportSkill: vi.fn(),
  pickSkillFolder: vi.fn(),
  pickSkillZip: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  rpc: { workspaces: rpcMock },
}));

describe('Console SkillImportDialog & SkillFilesEditor (interactive)', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.clearAllMocks();
    rpcMock.getSkillLimits.mockResolvedValue(DEFAULT_SKILL_LIMITS);
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  });

  async function mount(node: React.ReactNode) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await act(async () => {
      root.render(<QueryClientProvider client={qc}>{node}</QueryClientProvider>);
    });
  }

  function findButton(label: RegExp): HTMLButtonElement {
    const btn = Array.from(document.querySelectorAll('button')).find((b) =>
      label.test(b.textContent ?? '')
    );
    if (!btn) throw new Error(`Button matching ${label} not found`);
    return btn;
  }

  it('previews a picked zip with Runnable pill and confirms import with previewSha256', async () => {
    const onImported = vi.fn();
    rpcMock.pickSkillZip.mockResolvedValue('/home/user/demo.zip');
    rpcMock.importSkill
      .mockResolvedValueOnce({
        kind: 'confirmation',
        confirmation: {
          requiresConfirmation: true,
          previewSha256: 'sha-abc',
          slug: 'demo-skill',
          suggestedSlug: 'demo-skill',
          existingSkillId: null,
          title: 'Demo Skill',
          description: 'Runs a script',
          sourceKind: 'zip',
          files: [
            { path: 'SKILL.md', sizeBytes: 42, runnable: false },
            { path: 'scripts/run.sh', sizeBytes: 24, runnable: true },
          ],
          totalSizeBytes: 66,
          skippedFiles: [],
        },
      })
      .mockResolvedValueOnce({
        kind: 'created',
        skill: {
          id: 'sk-1',
          slug: 'demo-skill',
          title: 'Demo Skill',
          description: 'Runs a script',
          ownerId: 'u-1',
          ownerName: 'Ada',
          attachedAgentsCount: 0,
          fileCount: 2,
          sourceKind: 'zip',
          importedAt: null,
          createdAt: '2026-12-14T00:00:00Z',
          updatedAt: '2026-12-14T00:00:00Z',
          content: '# Demo\n',
          files: { 'scripts/run.sh': '#!/bin/sh\necho ok\n' },
          attachedAgents: [],
          editedSinceImport: false,
        },
      });

    await mount(
      <SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} onImported={onImported} />
    );

    expect(document.body.textContent).not.toContain('GitHub');

    await act(async () => {
      findButton(/choose a zip/i).click();
    });
    await act(async () => {
      findButton(/^Continue$/i).click();
    });

    expect(document.body.textContent).toContain('scripts/run.sh');
    expect(document.body.textContent).toContain('Runnable');

    await act(async () => {
      findButton(/^Import 2 files$/i).click();
    });

    expect(rpcMock.importSkill).toHaveBeenLastCalledWith(
      expect.objectContaining({
        workspaceId: 'ws-1',
        preview: false,
        confirm: true,
        previewSha256: 'sha-abc',
      })
    );
    expect(onImported).toHaveBeenCalledTimes(1);
  });

  it('handles stale 409 preview_changed on re-import confirm and returns cleanly to Step 1', async () => {
    rpcMock.pickSkillFolder.mockResolvedValue('/home/user/demo-folder');
    rpcMock.reimportSkill
      .mockResolvedValueOnce({
        kind: 'confirmation',
        confirmation: {
          requiresConfirmation: true,
          previewSha256: 'sha-stale',
          skillId: 'sk-1',
          slug: 'demo-skill',
          title: 'Demo Skill',
          sourceKind: 'folder',
          fileCount: 1,
          totalSizeBytes: 30,
          files: [{ path: 'SKILL.md', sizeBytes: 30, runnable: false }],
          diff: { changed: 1, added: 0, removed: 0 },
          skippedFiles: [],
          renamedFrom: null,
          editedSinceImport: false,
          descriptionPreserved: false,
          attachedAgents: [],
        },
      })
      .mockRejectedValueOnce(
        new RpcError({
          __switchConsoleRpcError: true,
          code: 'GatewayError',
          message:
            'Switch gateway returned 409: {"detail":{"error_code":"preview_changed","message":"This skill changed since you opened the preview."}}',
          data: {
            kind: 'http',
            status: 409,
            code: 'preview_changed',
            detail: 'This skill changed since you opened the preview.',
          },
        })
      );

    await mount(
      <SkillImportDialog
        workspaceId="ws-1"
        reimportTarget={{ id: 'sk-1', title: 'Demo Skill', slug: 'demo-skill' }}
        onClose={vi.fn()}
      />
    );

    await act(async () => {
      findButton(/choose a folder/i).click();
    });
    await act(async () => {
      findButton(/^Continue$/i).click();
    });
    await act(async () => {
      findButton(/^Replace skill$/i).click();
    });

    expect(document.body.textContent).toContain(
      'This skill changed since you opened the preview.'
    );
    expect(document.body.textContent).not.toContain('Switch gateway returned');
    expect(findButton(/^Continue$/i)).toBeTruthy();
  });

  it('enforces lowered per-file limits on new files while exempting unchanged existing files', async () => {
    const existing = { 'big.md': 'x'.repeat(2048) };
    const rows = rowsFromFilesMap(existing);
    const lowered = { ...DEFAULT_SKILL_LIMITS, maxFileBytes: 1024, maxTotalBytes: 4096 };

    // Unchanged existing file is exempt even when over lowered 1 KB cap
    expect(hasCompanionFileErrors(rows, '# Hi\n', lowered, existing)).toBe(false);
    // Editing that file above the lowered cap is flagged
    const edited = rows.map((r) => ({ ...r, content: 'y'.repeat(2048) }));
    expect(hasCompanionFileErrors(edited, '# Hi\n', lowered, existing)).toBe(true);

    await mount(
      <SkillFilesEditor
        rows={edited}
        mainContent="# Hi\n"
        limits={lowered}
        unchangedFiles={existing}
        onChange={vi.fn()}
      />
    );
    expect(container.textContent).toContain('Companion files can be up to 1 KB.');
  });
});
