import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import IntegrationRow from '@renderer/features/settings/components/IntegrationRow';

vi.mock('@renderer/lib/hooks/useTheme', () => ({
  useTheme: () => ({ effectiveTheme: 'emdark' }),
}));

describe('IntegrationRow', () => {
  it('safely encodes malicious SVG in data URI and does not insert raw markup into DOM', () => {
    const maliciousSvg =
      '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(document.domain)"><image href="x" onerror="alert(1)"/><script>alert(\'XSS\')</script></svg>';
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'Malicious Service',
        status: 'disconnected',
        logoSrc: maliciousSvg,
      })
    );

    expect(html).toContain('<img');
    expect(html).toContain('src="data:image/svg+xml;charset=utf-8,');
    expect(html).not.toContain('<svg');
    expect(html).not.toContain('<script');
    expect(html).not.toContain('dangerouslySetInnerHTML');
  });

  it('safely renders SVG markup missing xmlns by adding xmlns to data URI', () => {
    const rawSvg = '<svg viewBox="0 0 20 20"><path d="M0 0h20v20H0z"/></svg>';
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'Test Service',
        status: 'connected',
        logoSrc: rawSvg,
      })
    );

    expect(html).toContain('<img');
    expect(html).toContain('src="data:image/svg+xml;charset=utf-8,');
    expect(html).toContain(encodeURIComponent('xmlns="http://www.w3.org/2000/svg"'));
    expect(html).not.toContain('<svg');
  });

  it('renders standard image URLs directly in img element', () => {
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'Standard Image Service',
        status: 'connected',
        logoSrc: 'https://example.com/logo.png',
      })
    );

    expect(html).toContain('<img');
    expect(html).toContain('src="https://example.com/logo.png"');
    expect(html).not.toContain('dangerouslySetInnerHTML');
  });

  it('rejects javascript: and vbscript: URLs', () => {
    const fallbackIcon = React.createElement('span', { 'data-testid': 'fallback-icon' }, 'Icon');
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'JS Exploit Service',
        status: 'disconnected',
        logoSrc: 'javascript:alert(1)',
        icon: fallbackIcon,
      })
    );

    expect(html).not.toContain('javascript:');
    expect(html).not.toContain('<img');
    expect(html).toContain('data-testid="fallback-icon"');
  });

  it('rejects data:text/html payloads', () => {
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'Data HTML Exploit',
        status: 'disconnected',
        logoSrc: 'data:text/html,<script>alert(1)</script>',
      })
    );

    expect(html).not.toContain('data:text/html');
    expect(html).not.toContain('<script');
    expect(html).not.toContain('<img');
  });

  it('rejects arbitrary non-SVG HTML markup in logoSrc', () => {
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'HTML Tag Exploit',
        status: 'disconnected',
        logoSrc: '<img src=x onerror="alert(1)">',
      })
    );

    expect(html).not.toContain('onerror');
    expect(html).not.toContain('<img');
  });

  it('applies invert class in dark mode when invertInDark is true and no dark logo provided', () => {
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'Invert Service',
        status: 'connected',
        logoSrc: 'https://example.com/logo.png',
        invertInDark: true,
      })
    );

    expect(html).toContain('invert');
  });

  it('uses logoSrcDark in dark mode without applying invert', () => {
    const html = renderToStaticMarkup(
      React.createElement(IntegrationRow, {
        name: 'Themed Service',
        status: 'connected',
        logoSrc: 'https://example.com/light.png',
        logoSrcDark: 'https://example.com/dark.png',
        invertInDark: true,
      })
    );

    expect(html).toContain('src="https://example.com/dark.png"');
    expect(html).not.toContain('src="https://example.com/light.png"');
    expect(html).not.toContain('invert');
  });
});
