import { JSDOM } from 'jsdom';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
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
    if (id === 'xss-svg') {
      return {
        kind: 'svg',
        variants: [
          {
            minSize: 0,
            light: [
              '<svg viewBox="0 0 20 20" onload="alert(1)">',
              '<image href="x" onerror="alert(origin)"/>',
              '<foreignObject><img src="x" onerror="alert(origin)"/></foreignObject>',
              '<script>alert(1)</script>',
              '<a href="javascript:alert(1)"><path d="M0 0" onclick="alert(1)"/></a>',
              '<circle cx="10" cy="10" r="5" onclick="alert(1)"/>',
              '</svg>',
            ].join(''),
          },
        ],
      };
    }
    if (id === 'xss-html-in-svg') {
      return {
        kind: 'svg',
        variants: [
          {
            minSize: 0,
            light: '<svg><image href="x" onerror="alert(origin)"/></svg>',
            dark: '<img src="x" onerror="alert(origin)"/>',
          },
        ],
      };
    }
    if (id === 'xss-image-js') {
      return {
        kind: 'image',
        alt: 'Malicious Image',
        variants: [{ minSize: 0, light: 'javascript:alert(1)' }],
      };
    }
    if (id === 'xss-image-data-html') {
      return {
        kind: 'image',
        alt: 'Malicious Data URI',
        variants: [{ minSize: 0, light: 'data:text/html,<script>alert(1)</script>' }],
      };
    }
    return null;
  },
}));

const render = (props: React.ComponentProps<typeof AgentIcon>) =>
  renderToStaticMarkup(React.createElement(AgentIcon, props));

describe('AgentIcon', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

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

  it('sanitizes dangerous SVG elements, attributes, and event handlers', () => {
    const fallbackHtml = render({ id: 'xss-svg' });
    expect(fallbackHtml).toContain('<svg');
    expect(fallbackHtml).toContain('<circle');
    expect(fallbackHtml).not.toContain('<script');
    expect(fallbackHtml).not.toContain('<foreignObject');
    expect(fallbackHtml).not.toContain('<image');
    expect(fallbackHtml).not.toContain('<img');
    expect(fallbackHtml).not.toContain('onload');
    expect(fallbackHtml).not.toContain('onerror');
    expect(fallbackHtml).not.toContain('onclick');
    expect(fallbackHtml).not.toContain('javascript:');

    const dom = new JSDOM('<!doctype html><html><body></body></html>');
    vi.stubGlobal('window', dom.window);
    vi.stubGlobal('document', dom.window.document);

    const domPurifyHtml = render({ id: 'xss-svg' });
    expect(domPurifyHtml).toContain('<svg');
    expect(domPurifyHtml).toContain('<circle');
    expect(domPurifyHtml).not.toContain('<script');
    expect(domPurifyHtml).not.toContain('<foreignObject');
    expect(domPurifyHtml).not.toContain('<image');
    expect(domPurifyHtml).not.toContain('<img');
    expect(domPurifyHtml).not.toContain('onload');
    expect(domPurifyHtml).not.toContain('onerror');
    expect(domPurifyHtml).not.toContain('onclick');
    expect(domPurifyHtml).not.toContain('javascript:');

    dom.window.close();
  });

  it('rejects non-SVG HTML markup when kind is svg', () => {
    expect(render({ id: 'xss-html-in-svg' })).toBe('');

    const dom = new JSDOM('<!doctype html><html><body></body></html>');
    vi.stubGlobal('window', dom.window);
    vi.stubGlobal('document', dom.window.document);

    expect(render({ id: 'xss-html-in-svg' })).toBe('');
    dom.window.close();
  });

  it('rejects unsafe image src schemes when kind is image', () => {
    expect(render({ id: 'xss-image-js' })).toBe('');
    expect(render({ id: 'xss-image-data-html' })).toBe('');
  });
});
