import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { AgentIcon } from '@renderer/lib/components/agent-icon';

vi.mock('@renderer/lib/hooks/useTheme', () => ({
  useTheme: () => ({ effectiveTheme: 'emdark' }),
}));

vi.mock('@renderer/lib/stores/use-agents', () => ({
  useAgentIcon: (id: string) => {
    if (id === 'mono') {
      return {
        kind: 'svg',
        variants: [
          {
            minSize: 0,
            light: '<svg viewBox="0 0 20 20"><path fill="currentColor" d="M0 0"/></svg>',
          },
        ],
      };
    }
    if (id === 'inverted') {
      return {
        kind: 'svg',
        invertInDark: true,
        variants: [{ minSize: 0, light: '<svg viewBox="0 0 20 20"><path d="M0 0"/></svg>' }],
      };
    }
    if (id === 'image') {
      return {
        kind: 'image',
        alt: 'Image Agent',
        variants: [{ minSize: 0, light: 'data:image/png;base64,AAAA' }],
      };
    }
    return null;
  },
}));

const render = (props: React.ComponentProps<typeof AgentIcon>) =>
  renderToStaticMarkup(React.createElement(AgentIcon, props));

describe('AgentIcon', () => {
  it('renders svg icons inline so currentColor follows the theme', () => {
    const html = render({ id: 'mono' });
    expect(html).toContain('<svg');
    expect(html).toContain('fill="currentColor"');
    expect(html).not.toContain('<img');
  });

  it('inverts in dark mode when the icon asks for it', () => {
    expect(render({ id: 'inverted' })).toContain('invert');
    expect(render({ id: 'mono' })).not.toContain('invert');
  });

  it('renders image icons as an img with their alt text', () => {
    const html = render({ id: 'image', size: 16 });
    expect(html).toContain('<img src="data:image/png;base64,AAAA"');
    expect(html).toContain('alt="Image Agent"');
  });

  it('applies grayscale and className to the wrapper', () => {
    const html = render({ id: 'mono', grayscale: true, className: 'rounded-sm' });
    expect(html).toContain('grayscale');
    expect(html).toContain('rounded-sm');
  });

  it('renders nothing for an unknown agent', () => {
    expect(render({ id: 'unknown' })).toBe('');
  });
});
