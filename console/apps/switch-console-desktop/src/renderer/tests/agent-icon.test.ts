import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { AgentIcon } from '@renderer/lib/components/agent-icon';

vi.mock('@renderer/lib/hooks/useTheme', () => ({
  useTheme: () => ({ effectiveTheme: 'emdark' }),
}));

vi.mock('@renderer/lib/stores/use-agents', () => ({
  useAgentIcon: (id: string) => {
    if (id === 'grok') {
      return {
        kind: 'svg',
        invertInDark: true,
        variants: [
          { minSize: 0, light: '<svg viewBox="0 0 20 20"><path d="M0 0h20v20H0z"/></svg>' },
        ],
      };
    }
    if (id === 'opencode') {
      return {
        kind: 'svg',
        variants: [
          {
            minSize: 0,
            light: '<svg viewBox="0 0 24 24"><path fill="#211E1E" d="M0 0"/></svg>',
            dark: '<svg viewBox="0 0 24 24"><path fill="#F1ECEC" d="M0 0"/></svg>',
          },
        ],
      };
    }
    if (id === 'claude') {
      return {
        kind: 'svg',
        variants: [{ minSize: 0, light: '<svg viewBox="0 0 24 24"><title>Claude</title></svg>' }],
      };
    }
    if (id === 'image-agent') {
      return {
        kind: 'image',
        alt: 'Image Agent',
        variants: [{ minSize: 0, light: 'https://example.com/icon.png' }],
      };
    }
    if (id === 'malicious-agent') {
      return {
        kind: 'svg',
        variants: [
          {
            minSize: 0,
            light:
              '<svg onload="alert(document.domain)"><image href="x" onerror="alert(\'XSS\')" /></svg>',
            dark: '<svg onload="alert(document.domain)"><image href="x" onerror="alert(\'XSS\')" /></svg>',
          },
        ],
      };
    }
    if (id === 'js-agent') {
      return {
        kind: 'image',
        variants: [{ minSize: 0, light: 'javascript:alert(1)' }],
      };
    }
    return null;
  },
}));

describe('AgentIcon', () => {
  it('renders nothing for an unknown agent id', () => {
    const html = renderToStaticMarkup(React.createElement(AgentIcon, { id: 'unknown-agent-xyz' }));
    expect(html).toBe('');
  });

  it('renders grok in dark mode with invert filter applied as img src', () => {
    const html = renderToStaticMarkup(React.createElement(AgentIcon, { id: 'grok', size: 16 }));
    expect(html).not.toBe('');
    expect(html).toContain('invert');
    expect(html).toContain('<img');
    expect(html).toContain('data:image/svg+xml');
    expect(html).not.toContain('dangerouslySetInnerHTML');
  });

  it('renders opencode in dark mode using the explicit white-fill SVG', () => {
    const html = renderToStaticMarkup(React.createElement(AgentIcon, { id: 'opencode', size: 16 }));
    expect(html).not.toBe('');
    expect(html).not.toContain('invert');
    expect(html).toContain('data:image/svg+xml');
  });

  it('applies grayscale class when grayscale prop is true', () => {
    const html = renderToStaticMarkup(
      React.createElement(AgentIcon, { id: 'claude', size: 16, grayscale: true })
    );
    expect(html).toContain('grayscale');
  });

  it('passes className to the wrapper span', () => {
    const html = renderToStaticMarkup(
      React.createElement(AgentIcon, { id: 'claude', size: 16, className: 'rounded-sm' })
    );
    expect(html).toContain('rounded-sm');
  });

  it('renders image kind agents using img element with direct src', () => {
    const html = renderToStaticMarkup(
      React.createElement(AgentIcon, { id: 'image-agent', size: 16 })
    );
    expect(html).toContain('<img');
    expect(html).toContain('src="https://example.com/icon.png"');
    expect(html).toContain('alt="Image Agent"');
  });

  it('safely encodes malicious SVG payload in data URI and does not insert raw markup into DOM', () => {
    const html = renderToStaticMarkup(
      React.createElement(AgentIcon, { id: 'malicious-agent', size: 16 })
    );
    expect(html).toContain('<img');
    expect(html).toContain('src="data:image/svg+xml;charset=utf-8,');
    expect(html).not.toContain('<svg');
    expect(html).not.toContain('<image');
  });

  it('rejects javascript: URLs', () => {
    const html = renderToStaticMarkup(React.createElement(AgentIcon, { id: 'js-agent', size: 16 }));
    expect(html).toBe('');
  });
});
