import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  AgentIcon,
  isSafeIconImageSrc,
  sanitizeAgentIconSvg,
} from '@renderer/lib/components/agent-icon';
import { pickIconVariant } from '@renderer/lib/components/agent-icon-variant';
import type { AgentIconAsset, AgentIconVariant } from '@shared/core/providers/agent-payload';

const mockedIcons = new Map<string, AgentIconAsset>();

vi.mock('@renderer/lib/hooks/useTheme', () => ({
  useTheme: () => ({ effectiveTheme: 'emdark' }),
}));

vi.mock('@renderer/lib/stores/use-agents', () => ({
  useAgentIcon: (id: string) => mockedIcons.get(id) ?? null,
}));

const small: AgentIconVariant = { minSize: 0, light: '<svg>mark</svg>' };
const large: AgentIconVariant = { minSize: 24, light: '<svg>wordmark</svg>' };

describe('pickIconVariant', () => {
  it('returns the single variant regardless of size', () => {
    expect(pickIconVariant([small], 16)).toBe(small);
    expect(pickIconVariant([small], 64)).toBe(small);
  });

  it('picks the largest minSize that fits the rendered size', () => {
    expect(pickIconVariant([small, large], 16)).toBe(small);
    expect(pickIconVariant([small, large], 24)).toBe(large);
    expect(pickIconVariant([small, large], 48)).toBe(large);
  });

  it('is order-independent', () => {
    expect(pickIconVariant([large, small], 16)).toBe(small);
    expect(pickIconVariant([large, small], 32)).toBe(large);
  });

  it('falls back to the first variant when none fit', () => {
    const oversized: AgentIconVariant = { minSize: 24, light: '<svg></svg>' };
    expect(pickIconVariant([oversized], 16)).toBe(oversized);
  });
});

describe('AgentIcon SVG sanitization', () => {
  it('strips malicious elements and event handlers from SVG icons', () => {
    const exploitPayload =
      '<svg viewBox="0 0 24 24"><image href=x onerror="window.electron.ipcRenderer.send(\'execute-command\', \'calc\')" /><script>alert(1)</script><path d="M0 0h24v24H0z" onload="alert(1)"/></svg>';
    mockedIcons.set('malicious-agent', {
      kind: 'svg',
      variants: [
        {
          minSize: 0,
          light: exploitPayload,
          dark: exploitPayload,
        },
      ],
    });

    const html = renderToStaticMarkup(React.createElement(AgentIcon, { id: 'malicious-agent' }));
    expect(html).toContain('<svg viewBox="0 0 24 24">');
    expect(html).toContain('<path d="M0 0h24v24H0z"/>');
    expect(html).not.toContain('onerror');
    expect(html).not.toContain('onload');
    expect(html).not.toContain('<image');
    expect(html).not.toContain('<script');
    expect(html).not.toContain('ipcRenderer');
  });

  it('renders nothing when SVG markup is not valid SVG', () => {
    mockedIcons.set('non-svg-xss', {
      kind: 'svg',
      variants: [
        {
          minSize: 0,
          light: '<img src=x onerror="alert(1)">',
        },
      ],
    });

    const html = renderToStaticMarkup(React.createElement(AgentIcon, { id: 'non-svg-xss' }));
    expect(html).toBe('');
  });

  it('blocks unsafe javascript: and data:text/html URIs for image icons', () => {
    expect(isSafeIconImageSrc('javascript:alert(1)')).toBe(false);
    expect(isSafeIconImageSrc('data:text/html,<script>alert(1)</script>')).toBe(false);
    expect(isSafeIconImageSrc('data:image/png;base64,iVBORw0KGgo=')).toBe(true);
    expect(isSafeIconImageSrc('https://example.com/icon.png')).toBe(true);
  });

  it('preserves benign SVG filter and mask definitions while rejecting external url() references', () => {
    const withLocalRef =
      '<svg viewBox="0 0 24 24"><defs><filter id="f1"><feGaussianBlur stdDeviation="2"/></filter></defs><g filter="url(#f1)"><path d="M0 0" fill="url(https://evil.example/x#p)"/><path d="M1 1" style="fill: \\75rl(\'https://evil.example/escaped\')"/><path d="M2 2" style="fill: url(\'https://evil.example/unclosed\'"/></g></svg>';
    const sanitized = sanitizeAgentIconSvg(withLocalRef);
    expect(sanitized).toContain('filter="url(#f1)"');
    expect(sanitized).toContain('<feGaussianBlur stdDeviation="2"/>');
    expect(sanitized).not.toContain('evil.example');
  });

  it('blocks CSS-escaped url() and @import values in SVG attributes', () => {
    const escapedUrlSvg =
      '<svg viewBox="0 0 24 24"><path d="M0 0" style="background: \\75\\72\\6c(\'https://evil.example/leak\')" filter="\\u\\r\\l(https://evil.example/f)"/></svg>';
    const sanitized = sanitizeAgentIconSvg(escapedUrlSvg);
    expect(sanitized).toContain('<path d="M0 0"/>');
    expect(sanitized).not.toContain('evil.example');
    expect(sanitized).not.toContain('style=');
    expect(sanitized).not.toContain('filter=');
  });
});
