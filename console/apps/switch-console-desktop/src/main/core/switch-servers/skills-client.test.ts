import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { DEFAULT_SKILL_LIMITS } from '@switch-console/chat-ui/model/skill-files';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { clearPickedSkillFilePaths, recordPickedSkillFilePath } from './skill-fs-picker';
import { importSkill } from './skills-client';

const gatewayFetchMock = vi.hoisted(() => vi.fn());
vi.mock('./gateway-client', () => ({ gatewayFetch: gatewayFetchMock }));

const server = {} as SwitchServer;
let tempDir: string | null = null;

async function pickedMd(name: string, content: string): Promise<string> {
  tempDir = await mkdtemp(path.join(os.tmpdir(), 'skill-md-'));
  const filePath = path.join(tempDir, name);
  await writeFile(filePath, content);
  recordPickedSkillFilePath(filePath);
  return filePath;
}

afterEach(async () => {
  gatewayFetchMock.mockReset();
  clearPickedSkillFilePaths();
  if (tempDir) await rm(tempDir, { recursive: true, force: true });
  tempDir = null;
});

describe('importSkill from a lone .md file', () => {
  it('uploads it as a one-file folder holding SKILL.md', async () => {
    const filePath = await pickedMd(
      'Release-Notes.MD',
      '---\nname: release-notes\ndescription: Write release notes\n---\n\n# Release\n'
    );
    let sent: FormData | undefined;
    gatewayFetchMock.mockImplementation(
      (_server: unknown, url: string, init?: { formData?: FormData }) => {
        if (url === '/skills/limits') throw new Error('limits unavailable');
        sent = init?.formData;
        return Promise.resolve(
          new Response(
            JSON.stringify({
              requires_confirmation: true,
              preview_sha256: 'sha',
              slug: 'release-notes',
              suggested_slug: 'release-notes',
              title: 'Release',
              description: 'Write release notes',
              source_kind: 'folder',
              files: [{ path: 'SKILL.md', size_bytes: 70 }],
              total_size_bytes: 70,
            })
          )
        );
      }
    );

    const outcome = await importSkill(server, { source: { kind: 'md', filePath }, preview: true });

    expect(outcome.kind).toBe('confirmation');
    // Never the file name: a header with no name must not be named after the file.
    expect(sent?.has('folder_name')).toBe(false);
    expect(sent?.getAll('paths')).toEqual(['SKILL.md']);
    const files = sent?.getAll('files') as File[];
    expect(files).toHaveLength(1);
    expect(files[0]!.name).toBe('SKILL.md');
    expect(await files[0]!.text()).toContain('name: release-notes');
  });

  it('refuses a .md without a skill header before uploading anything', async () => {
    const filePath = await pickedMd('notes.md', '# Just some notes\n');
    gatewayFetchMock.mockImplementation((_server: unknown, url: string) => {
      if (url === '/skills/limits') throw new Error('limits unavailable');
      throw new Error('should not upload');
    });

    await expect(
      importSkill(server, { source: { kind: 'md', filePath }, preview: true })
    ).rejects.toMatchObject({
      name: 'SkillFileRefusedError',
      message: expect.stringMatching(/doesn't have a skill header/),
    });
    expect(gatewayFetchMock).not.toHaveBeenCalledWith(server, '/skills/import', expect.anything());
  });

  it('refuses a .md bigger than a SKILL.md may be before uploading anything', async () => {
    const filePath = await pickedMd(
      'big.md',
      '---\nname: big\ndescription: Big\n---\n' + 'x'.repeat(DEFAULT_SKILL_LIMITS.maxSkillBytes)
    );
    gatewayFetchMock.mockImplementation((_server: unknown, url: string) => {
      if (url === '/skills/limits') throw new Error('limits unavailable');
      throw new Error('should not upload');
    });

    await expect(
      importSkill(server, { source: { kind: 'md', filePath }, preview: true })
    ).rejects.toMatchObject({
      name: 'SkillFileRefusedError',
      message: expect.stringMatching(/too big for a skill/),
    });
    expect(gatewayFetchMock).not.toHaveBeenCalledWith(server, '/skills/import', expect.anything());
  });

  it('refuses a preview that fell back to the default name', async () => {
    const filePath = await pickedMd(
      'notes.md',
      '---\nname: notes\ndescription: Takes notes\nbad: [unclosed\n---\n'
    );
    gatewayFetchMock.mockImplementation((_server: unknown, url: string) => {
      if (url === '/skills/limits') throw new Error('limits unavailable');
      return Promise.resolve(
        new Response(
          JSON.stringify({
            requires_confirmation: true,
            preview_sha256: 'sha',
            slug: 'imported-skill',
            suggested_slug: 'imported-skill',
            title: 'imported-skill',
            description: 'Takes notes',
            source_kind: 'folder',
            files: [{ path: 'SKILL.md', size_bytes: 60 }],
            total_size_bytes: 60,
          })
        )
      );
    });

    await expect(
      importSkill(server, { source: { kind: 'md', filePath }, preview: true })
    ).rejects.toMatchObject({ name: 'SkillFileRefusedError' });
  });

  it('uploads a dropped .md from its text without opening any path', async () => {
    let sent: FormData | undefined;
    gatewayFetchMock.mockImplementation(
      (_server: unknown, url: string, init?: { formData?: FormData }) => {
        if (url === '/skills/limits') throw new Error('limits unavailable');
        sent = init?.formData;
        return Promise.resolve(
          new Response(
            JSON.stringify({
              requires_confirmation: true,
              preview_sha256: 'sha',
              slug: 'notes',
              suggested_slug: 'notes',
              title: 'Notes',
              description: 'Takes notes',
              source_kind: 'folder',
              files: [],
              total_size_bytes: 1,
            })
          )
        );
      }
    );
    const text = '---\nname: notes\ndescription: Takes notes\n---\n';

    await importSkill(server, {
      source: { kind: 'mdText', fileName: 'SKILL.md', text },
      preview: true,
    });

    expect(sent?.getAll('paths')).toEqual(['SKILL.md']);
    expect(await (sent!.get('files') as File).text()).toBe(text);

    await expect(
      importSkill(server, {
        source: { kind: 'mdText', fileName: 'notes.md', text: '# Just notes\n' },
        preview: true,
      })
    ).rejects.toMatchObject({ message: expect.stringMatching(/doesn't have a skill header/) });
    await expect(
      importSkill(server, {
        source: {
          kind: 'mdText',
          fileName: 'notes.md',
          text: '---\nname: 技能\ndescription: d\n---\n',
        },
        preview: true,
      })
    ).rejects.toMatchObject({
      message: expect.stringMatching(/needs at least one letter or number/),
    });

    const big =
      '---\nname: big\ndescription: Big\n---\n' + 'x'.repeat(DEFAULT_SKILL_LIMITS.maxSkillBytes);
    await expect(
      importSkill(server, {
        source: { kind: 'mdText', fileName: 'big.md', text: big },
        preview: true,
      })
    ).rejects.toMatchObject({
      name: 'SkillFileRefusedError',
      message: expect.stringMatching(/too big for a skill/),
    });
  });
});
