import { describe, expect, it } from 'vitest';
import {
  changesDataNote,
  iconFileProblem,
  linkValid,
  linksPayload,
  nameFromHost,
  serverHost,
} from './custom-connectors';

describe('serverHost', () => {
  it('takes an https address only', () => {
    expect(serverHost(' https://mcp.acme.com/mcp ')).toBe('mcp.acme.com');
    expect(serverHost('http://mcp.acme.com/mcp')).toBeNull();
    expect(serverHost('mcp.acme.com')).toBeNull();
    expect(serverHost('https://localhost/mcp')).toBeNull();
  });
});

describe('nameFromHost', () => {
  it('names the server after its domain', () => {
    expect(nameFromHost('mcp.acme.com')).toBe('Acme');
    expect(nameFromHost('linear.app')).toBe('Linear');
  });
});

describe('links', () => {
  it('takes an https address or nothing', () => {
    expect(linkValid('')).toBe(true);
    expect(linkValid('https://docs.example.com')).toBe(true);
    expect(linkValid('http://docs.example.com')).toBe(false);
    expect(linkValid('docs.example.com')).toBe(false);
  });

  it('sends only the links that are set, or none', () => {
    expect(
      linksPayload({ documentation: ' https://docs.example.com ', support: '', privacy: '' })
    ).toEqual({ documentation: 'https://docs.example.com' });
    expect(linksPayload({ documentation: '', support: ' ', privacy: '' })).toBeNull();
  });
});

describe('iconFileProblem', () => {
  it('takes a small raster image only', () => {
    expect(iconFileProblem({ type: 'image/png', size: 64 * 1024 })).toBeNull();
    expect(iconFileProblem({ type: 'image/svg+xml', size: 100 })).toMatch(
      /PNG, JPEG, WebP, ICO or GIF/
    );
    expect(iconFileProblem({ type: 'image/png', size: 64 * 1024 + 1 })).toBe(
      'That image is 65 KB. Use one of 64 KB or less.'
    );
  });
});

describe('changesDataNote', () => {
  it('counts the tools that change data, and says nothing for none', () => {
    const tool = (changes_data: boolean) => ({ name: 't', description: '', changes_data });
    expect(changesDataNote([tool(false)])).toBeNull();
    expect(changesDataNote([tool(true), tool(false)])).toBe('1 tool changes data.');
    expect(changesDataNote([tool(true), tool(true)])).toBe('2 tools change data.');
  });
});
