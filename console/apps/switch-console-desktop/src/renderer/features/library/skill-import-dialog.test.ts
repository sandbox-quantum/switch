import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { SkillImportDialog } from './skill-import-dialog';

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    workspaces: {
      getSkillLimits: vi.fn(),
      importSkill: vi.fn(),
      reimportSkill: vi.fn(),
      pickSkillFolder: vi.fn(),
      pickSkillZip: vi.fn(),
    },
  },
}));

describe('SkillImportDialog (Console)', () => {
  it('renders zip/folder import UI without GitHub input', () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const html = renderToStaticMarkup(
      React.createElement(
        QueryClientProvider,
        { client: qc },
        React.createElement(SkillImportDialog, { workspaceId: 'ws-1', onClose: vi.fn() })
      )
    );
    expect(html).not.toContain('GitHub link');
  });

  it('formats GatewayError refusals cleanly via failureText without raw status line or JSON', () => {
    const err = new RpcError({
      __switchConsoleRpcError: true,
      code: 'GatewayError',
      message:
        'Switch gateway returned 400: {"detail":{"error_code":"archive_too_large","message":"That zip is too big to upload."}}',
      data: {
        kind: 'http',
        status: 400,
        code: 'archive_too_large',
        detail: 'That zip is too big to upload.',
      },
    });
    const text = failureText(err, 'Could not read that skill.');
    expect(text).toContain('That zip is too big to upload.');
    expect(text).not.toContain('Switch gateway returned');
    expect(text).not.toContain('{"detail"');
  });
});
