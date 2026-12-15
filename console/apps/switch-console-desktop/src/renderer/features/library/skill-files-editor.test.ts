import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  type EditableCompanionFile,
  SkillFilesEditor,
  hasCompanionFileErrors,
  rowsFromFilesMap,
} from './skill-files-editor';

describe('SkillFilesEditor (Console)', () => {
  it('renders the rename input outside any <button> element', () => {
    const row: EditableCompanionFile = {
      id: 'row-new',
      path: '',
      content: '',
      isNew: true,
      removed: false,
    };
    const html = renderToStaticMarkup(
      React.createElement(SkillFilesEditor, {
        rows: [row],
        mainContent: '# Skill\n',
        onChange: vi.fn(),
      })
    );
    expect(html).not.toMatch(/<button\b[^>]*>(?:(?!<\/button>)[\s\S])*<input\b/);
  });

  it('allows runnable scripts (.sh/.py/.js/.ps1) and flags SKILL.md/x.md as invalid', () => {
    const [scriptRow] = rowsFromFilesMap({ 'scripts/run.sh': '#!/bin/sh\necho ok\n' });
    expect(hasCompanionFileErrors([scriptRow!], '# Skill\n')).toBe(false);

    const badRow: EditableCompanionFile = {
      id: 'row-bad',
      path: 'SKILL.md/x.md',
      content: 'bad',
      isNew: true,
      removed: false,
    };
    expect(hasCompanionFileErrors([badRow], '# Skill\n')).toBe(true);
    const html = renderToStaticMarkup(
      React.createElement(SkillFilesEditor, {
        rows: [badRow],
        mainContent: '# Skill\n',
        onChange: vi.fn(),
      })
    );
    expect(html).toContain('can&#x27;t also be a folder');
  });
});
