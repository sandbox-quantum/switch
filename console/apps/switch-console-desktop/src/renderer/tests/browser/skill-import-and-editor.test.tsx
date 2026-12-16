import { DEFAULT_SKILL_LIMITS } from '@switch-console/chat-ui/model/skill-files';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  SkillFilesEditor,
  hasCompanionFileErrors,
  rowsFromFilesMap,
} from '@renderer/features/library/skill-files-editor';
import { SkillImportDialog } from '@renderer/features/library/skill-import-dialog';
import { RpcError } from '@shared/lib/ipc/rpc-error';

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
  pickSkillFile: vi.fn(),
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

  function hasButton(label: RegExp): boolean {
    return Array.from(document.querySelectorAll('button')).some((b) =>
      label.test(b.textContent ?? '')
    );
  }

  function dropFile(file: File) {
    const dropzone = document.querySelector('[aria-busy]')!;
    const drop = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(drop, 'dataTransfer', {
      value: {
        types: ['Files'],
        files: [file],
        items: [{ webkitGetAsEntry: () => ({ isFile: true, isDirectory: false }) }],
      },
    });
    dropzone.dispatchEvent(drop);
  }

  const HEADER_MESSAGE =
    "This file doesn't have a skill header (name and description at the top). Are you sure it's a skill?";

  const mdConfirmation = {
    kind: 'confirmation',
    confirmation: {
      requiresConfirmation: true,
      previewSha256: 'sha-md',
      slug: 'release-notes',
      suggestedSlug: 'release-notes',
      existingSkillId: null,
      title: 'Release',
      description: 'Write release notes',
      sourceKind: 'folder',
      files: [{ path: 'SKILL.md', sizeBytes: 60, runnable: false }],
      totalSizeBytes: 60,
      skippedFiles: [],
    },
  };

  function findButton(label: RegExp): HTMLButtonElement {
    const btn = Array.from(document.querySelectorAll('button')).find((b) =>
      label.test(b.textContent ?? '')
    );
    if (!btn) throw new Error(`Button matching ${label} not found`);
    return btn;
  }

  it('previews a picked zip with Runnable pill and confirms import with previewSha256', async () => {
    const onImported = vi.fn();
    rpcMock.pickSkillFile.mockResolvedValue('/home/user/demo.zip');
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

    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} onImported={onImported} />);

    expect(document.body.textContent).not.toContain('GitHub');
    expect(hasButton(/^Continue$/i)).toBe(false);

    await act(async () => {
      findButton(/choose a file/i).click();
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

  it('goes straight to the preview when a .md is picked, whatever its case', async () => {
    rpcMock.pickSkillFile.mockResolvedValue('/home/user/Notes.MD');
    rpcMock.importSkill.mockResolvedValueOnce(mdConfirmation);

    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} />);
    await act(async () => {
      findButton(/choose a file/i).click();
    });

    expect(rpcMock.importSkill).toHaveBeenCalledWith(
      expect.objectContaining({ source: { kind: 'md', filePath: '/home/user/Notes.MD' } })
    );
    expect(document.body.textContent).toContain('From Notes.MD');
    expect(findButton(/^Import 1 file$/i)).toBeTruthy();

    // Back returns to an empty step 1.
    await act(async () => {
      findButton(/Back/).click();
    });
    expect(document.body.textContent).toContain("Drop a folder, a .zip or a skill's .md file here");
    expect(document.body.textContent).not.toContain('Notes.MD');
  });

  it('shows a spinner while the check runs', async () => {
    rpcMock.pickSkillFile.mockResolvedValue('/home/user/demo.zip');
    rpcMock.importSkill.mockReturnValueOnce(new Promise(() => {}));

    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} />);
    await act(async () => {
      findButton(/choose a file/i).click();
    });

    expect(document.body.textContent).toContain('Reading files…');
    expect(document.querySelector('[aria-busy]')?.getAttribute('aria-busy')).toBe('true');
    expect(hasButton(/choose a file/i)).toBe(false);
  });

  it('refuses a dropped .txt, then checks the next pick straight away', async () => {
    window.electronAPI.getPathForFile = () => '/home/user/notes.txt';
    rpcMock.pickSkillFile.mockResolvedValue('/home/user/release.md');
    rpcMock.importSkill.mockResolvedValueOnce(mdConfirmation);
    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} />);
    await act(async () => {
      dropFile(new File(['hi'], 'notes.txt'));
    });

    expect(document.body.textContent).toContain(
      'Only a folder, a .zip archive, or a .md skill file can be imported.'
    );
    expect(document.body.textContent).toContain('notes.txt');
    expect(document.body.textContent).toContain('Drop another item, or');
    expect(rpcMock.importSkill).not.toHaveBeenCalled();

    await act(async () => {
      findButton(/choose a file/i).click();
    });
    expect(findButton(/^Import 1 file$/i)).toBeTruthy();
  });

  it('says so when a dropped zip gives no path, instead of leaving the dialog empty', async () => {
    window.electronAPI.getPathForFile = () => '';
    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} />);
    await act(async () => {
      dropFile(new File(['PK'], 'bundle.zip'));
    });

    expect(document.body.textContent).toContain("Switch Console couldn't read what was dropped.");
    expect(document.body.textContent).toContain('bundle.zip');
    expect(rpcMock.importSkill).not.toHaveBeenCalled();
  });

  it('sends a dropped .md as text, so one in a hidden folder imports without a path read', async () => {
    const getPath = vi.fn(() => '/home/user/.claude/skills/notes/SKILL.md');
    window.electronAPI.getPathForFile = getPath;
    rpcMock.importSkill.mockResolvedValueOnce(mdConfirmation);
    const text = '---\nname: release-notes\ndescription: Write release notes\n---\n';
    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} />);
    await act(async () => {
      dropFile(new File([text], 'SKILL.md'));
    });

    await vi.waitFor(() => expect(findButton(/^Import 1 file$/i)).toBeTruthy());
    expect(rpcMock.importSkill).toHaveBeenCalledWith(
      expect.objectContaining({ source: { kind: 'mdText', fileName: 'SKILL.md', text } })
    );
    expect(getPath).not.toHaveBeenCalled();
  });

  it('lets a pick made while a dropped .md is read take over', async () => {
    rpcMock.pickSkillFile.mockResolvedValue('/home/user/demo.zip');
    rpcMock.importSkill.mockResolvedValue(mdConfirmation);
    const md = new File(['---\nname: late\ndescription: d\n---\n'], 'late.md');
    let finishRead!: (text: string) => void;
    vi.spyOn(md, 'text').mockReturnValue(new Promise((resolve) => (finishRead = resolve)));
    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} />);

    await act(async () => {
      dropFile(md);
    });
    await act(async () => {
      findButton(/choose a file/i).click();
    });
    await act(async () => {
      finishRead('---\nname: late\ndescription: d\n---\n');
    });

    expect(rpcMock.importSkill).toHaveBeenCalledTimes(1);
    expect(rpcMock.importSkill).toHaveBeenCalledWith(
      expect.objectContaining({ source: { kind: 'zip', filePath: '/home/user/demo.zip' } })
    );
  });

  it('refuses a dropped .md bigger than a SKILL.md may be, before reading it', async () => {
    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} />);
    const big = new File(['x'.repeat(DEFAULT_SKILL_LIMITS.maxSkillBytes + 1)], 'big.md');
    const read = vi.spyOn(big, 'text');
    await act(async () => {
      dropFile(big);
    });

    expect(document.body.textContent).toContain('That file is too big for a skill');
    expect(read).not.toHaveBeenCalled();
    expect(rpcMock.importSkill).not.toHaveBeenCalled();
  });

  it.each([
    { flow: 'import', reimport: false },
    { flow: 're-import', reimport: true },
  ])(
    'on $flow, shows the header message when the server finds the .md header broken',
    async ({ reimport }) => {
      rpcMock.pickSkillFile.mockResolvedValue('/home/user/notes.md');
      const refusal = new RpcError({
        __switchConsoleRpcError: true,
        code: 'GatewayError',
        message: 'Switch gateway returned 422: Invalid YAML frontmatter in SKILL.md',
        data: {
          kind: 'http',
          status: 422,
          code: 'invalid_skill_md',
          detail: 'Invalid YAML frontmatter in SKILL.md: mapping values are not allowed here',
        },
      });
      (reimport ? rpcMock.reimportSkill : rpcMock.importSkill).mockRejectedValueOnce(refusal);

      await mount(
        <SkillImportDialog
          workspaceId="ws-1"
          reimportTarget={reimport ? { id: 'sk-1', title: 'Notes', slug: 'notes' } : null}
          onClose={vi.fn()}
        />
      );
      await act(async () => {
        findButton(/choose a file/i).click();
      });

      expect(document.body.textContent).toContain(HEADER_MESSAGE);
      expect(document.body.textContent).not.toContain('HTTP 422');
      expect(document.body.textContent).toContain('notes.md');

      // × clears the refused pick back to an empty step 1.
      await act(async () => {
        (document.querySelector('[aria-label="Clear selection"]') as HTMLButtonElement).click();
      });
      expect(document.body.textContent).not.toContain(HEADER_MESSAGE);
      expect(document.body.textContent).toContain(
        "Drop a folder, a .zip or a skill's .md file here"
      );
    }
  );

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
      findButton(/^Replace skill$/i).click();
    });

    expect(document.body.textContent).toContain('This skill changed since you opened the preview.');
    expect(document.body.textContent).not.toContain('Switch gateway returned');
    expect(document.body.textContent).toContain('demo-folder');
    expect(hasButton(/choose a file/i)).toBe(true);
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

  it('does not pass renderer limits over IPC and disables Replace mine instead during confirm', async () => {
    let resolveConfirm!: (v: unknown) => void;
    const confirmPromise = new Promise((r) => {
      resolveConfirm = r;
    });
    rpcMock.pickSkillFolder.mockResolvedValue('/home/user/demo-folder');
    rpcMock.importSkill
      .mockResolvedValueOnce({
        kind: 'confirmation',
        confirmation: {
          requiresConfirmation: true,
          previewSha256: 'sha-dup',
          slug: 'demo',
          suggestedSlug: 'demo-2',
          existingSkillId: 'sk-existing',
          title: 'Demo',
          description: '',
          sourceKind: 'folder',
          files: [{ path: 'SKILL.md', sizeBytes: 20, runnable: false }],
          totalSizeBytes: 20,
          skippedFiles: [],
        },
      })
      .mockReturnValueOnce(confirmPromise);

    const onImported = vi.fn();
    await mount(<SkillImportDialog workspaceId="ws-1" onClose={vi.fn()} onImported={onImported} />);

    await act(async () => {
      findButton(/choose a folder/i).click();
    });

    // Finding #5: renderer must never send `limits` over IPC.
    const firstCallArg = rpcMock.importSkill.mock.calls[0]?.[0] as Record<string, unknown>;
    expect('limits' in firstCallArg).toBe(false);

    // Start confirm (in-flight): "Replace mine instead…" must be disabled so it cannot lock dialog.
    act(() => {
      findButton(/^Import 1 file$/i).click();
    });
    const replaceInsteadBtn = findButton(/Replace mine instead/i);
    expect(replaceInsteadBtn.disabled).toBe(true);

    await act(async () => {
      resolveConfirm({
        kind: 'created',
        skill: { id: 'sk-2', slug: 'demo-2', title: 'Demo' },
      });
    });
    expect(onImported).toHaveBeenCalledTimes(1);
  });

  it('rejects oversized and dot-files before reading and uses pathCollisionKey for clashes', async () => {
    const existingRows = rowsFromFilesMap({ 'straße.md': 'hello' });
    const lowered = { ...DEFAULT_SKILL_LIMITS, maxFileBytes: 10, maxTotalBytes: 20 };
    const onChange = vi.fn();

    await mount(
      <SkillFilesEditor
        rows={existingRows}
        mainContent="# Hi"
        limits={lowered}
        onChange={onChange}
      />
    );

    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    const hugeFile = new File(['x'.repeat(50)], 'huge.md', { type: 'text/markdown' });
    const arrayBufferSpy = vi.spyOn(hugeFile, 'arrayBuffer');
    const dotFile = new File(['hi'], '.hidden.md', { type: 'text/markdown' });
    const clashFile = new File(['ok'], 'STRASSE.md', { type: 'text/markdown' });

    const dt = new DataTransfer();
    dt.items.add(hugeFile);
    dt.items.add(dotFile);
    dt.items.add(clashFile);

    await act(async () => {
      input.files = dt.files;
      input.dispatchEvent(new Event('change', { bubbles: true }));
      await new Promise((r) => setTimeout(r, 30));
    });

    // Oversized file must be rejected before arrayBuffer() is called.
    expect(arrayBufferSpy).not.toHaveBeenCalled();
    expect(container.textContent).toContain('huge.md');
    expect(container.textContent).toContain('.hidden.md');
    // Unicode casefold clash triggers the Replace prompt instead of appending a duplicate.
    expect(container.textContent).toContain('Replace STRASSE.md?');
  });

  function dropOnFilesZone(files: File[]) {
    const dt = new DataTransfer();
    for (const f of files) dt.items.add(f);
    const zone = container.querySelector('[role="group"][aria-label="Drop files to add them"]')!;
    zone.dispatchEvent(
      new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt })
    );
  }

  it('adds files dropped on the empty More files zone, with the limits shown from the start', async () => {
    const onChange = vi.fn();
    await mount(<SkillFilesEditor rows={[]} mainContent="# Hi" onChange={onChange} />);
    expect(container.textContent).toContain('Up to 20 files, 256 KB in total.');

    await act(async () => {
      dropOnFilesZone([new File(['# A'], 'a.md'), new File(['echo b'], 'b.sh')]);
    });

    await vi.waitFor(() => expect(onChange).toHaveBeenCalled());
    const added = (onChange.mock.calls[0]![0] as { path: string }[]).map((r) => r.path);
    expect(added).toEqual(['a.md', 'b.sh']);
  });

  it('asks before replacing a dropped file whose name clashes', async () => {
    await mount(
      <SkillFilesEditor
        rows={rowsFromFilesMap({ 'notes.md': '# Old' })}
        mainContent="# Hi"
        onChange={vi.fn()}
      />
    );
    await act(async () => {
      dropOnFilesZone([new File(['# New'], 'Notes.md')]);
    });

    await vi.waitFor(() => expect(container.textContent).toContain('Replace Notes.md?'));
  });

  it('ignores a drop when More files is full', async () => {
    const onChange = vi.fn();
    await mount(
      <SkillFilesEditor
        rows={rowsFromFilesMap({ 'notes.md': '# Notes' })}
        mainContent="# Hi"
        limits={{ ...DEFAULT_SKILL_LIMITS, maxExtraFiles: 1 }}
        onChange={onChange}
      />
    );
    const zone = container.querySelector('[role="group"][aria-label="Drop files to add them"]')!;
    expect(zone.getAttribute('aria-disabled')).toBe('true');

    // A drop that's taken starts reading the file synchronously.
    const file = new File(['# B'], 'b.md');
    const read = vi.spyOn(file, 'arrayBuffer');
    await act(async () => {
      dropOnFilesZone([file]);
    });
    expect(read).not.toHaveBeenCalled();
    expect(onChange).not.toHaveBeenCalled();
  });
});
