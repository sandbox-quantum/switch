import { describe, expect, it } from 'vitest';
import {
  formatSkillApiError,
  isAllowedSkillFileName,
  validateCompanionFilePath,
} from './skill-files';

describe('skill-files shared rules', () => {
  it('allows runnable scripts (.sh/.py/.js/.ps1) and refuses binaries/HTML', () => {
    for (const ok of ['run.sh', 'check.py', 'build.js', 'setup.ps1', 'notes.md', 'LICENSE']) {
      expect(isAllowedSkillFileName(ok)).toBe(true);
    }
    for (const bad of ['logo.png', 'page.html', 'icon.svg', 'app.exe']) {
      expect(isAllowedSkillFileName(bad)).toBe(false);
    }
  });

  it('refuses SKILL.md/x.md and Unicode NFC/NFD + casefold collisions', () => {
    expect(validateCompanionFilePath('SKILL.md/x.md', [])).toMatch(/can't also be a folder/i);
    expect(validateCompanionFilePath('skill.md/nested/a.md', [])).toMatch(
      /can't also be a folder/i
    );

    const nfc = 'café.md'.normalize('NFC');
    const nfd = 'café.md'.normalize('NFD');
    expect(nfc).not.toBe(nfd);
    expect(validateCompanionFilePath(nfd, [nfc])).toMatch(/already a file/i);
    expect(validateCompanionFilePath('STRASSE.md', ['straße.md'])).toMatch(/already a file/i);
  });

  it('unwraps gateway status lines and JSON detail envelopes in formatSkillApiError', () => {
    const rawGateway = new Error(
      'Switch gateway returned 400: {"detail":{"error_code":"archive_too_large","message":"That zip is too big to upload."}}'
    );
    expect(formatSkillApiError(rawGateway)).toBe('That zip is too big to upload.');

    const rawStringDetail = new Error(
      'Switch gateway returned 409: {"detail":"You already have a skill named \'foo\'"}'
    );
    expect(formatSkillApiError(rawStringDetail)).toBe("You already have a skill named 'foo'");

    const rawPydantic = new Error(
      'Switch gateway returned 422: {"detail":[{"msg":"Value error, skill name is reserved"}]}'
    );
    expect(formatSkillApiError(rawPydantic)).toBe('skill name is reserved');

    const rpcLike = {
      message: 'Switch gateway returned 400: {"detail":"ignored"}',
      data: { detail: 'Clean RPC detail.' },
    };
    expect(formatSkillApiError(rpcLike)).toBe('Clean RPC detail.');
  });
});
