import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { withChatHost } from '../testing';
import { ChatMarkdown } from '../ui/chat-markdown';

function render(markdown: string, props?: { breaks?: boolean }): string {
  return renderToStaticMarkup(withChatHost(<ChatMarkdown {...props}>{markdown}</ChatMarkdown>));
}

describe('ChatMarkdown', () => {
  it('renders markdown', () => {
    const html = render('Hello **world**');
    expect(html).toContain('<strong');
    expect(html).toContain('world');
  });

  it('shows raw HTML from the message as text instead of rendering it', () => {
    const html = render('before <img src="x" onerror="alert(1)"> <script>alert(2)</script> after');
    expect(html).not.toContain('<img');
    expect(html).not.toContain('<script');
    expect(html).toContain('&lt;script&gt;');
  });

  it('does not render a block of raw HTML either', () => {
    const html = render(
      'text\n\n<div onclick="alert(1)"><iframe src="https://example.com"></iframe></div>\n\nmore'
    );
    expect(html).not.toContain('<iframe');
    expect(html).not.toContain('<div onclick');
  });

  it('does not render a javascript: link as a live href', () => {
    const html = render('[click](javascript:alert(1))');
    expect(html).not.toContain('href="javascript:');
  });

  it('renders a fenced block through the chat code block', () => {
    const html = render('```ts\nconst a = 1;\n```');
    expect(html).toContain('data-slot="code-block"');
    expect(html).toContain('ts');
  });

  it('renders single line breaks as line breaks by default', () => {
    const html = render('Old silent pond\nA frog jumps into the pond\nSplash! Silence again.');
    expect(html.match(/<br\s*\/?>/g)).toHaveLength(2);
    expect(html).toContain('Old silent pond');
    expect(html).toContain('A frog jumps into the pond');
    expect(html).toContain('Splash! Silence again.');
  });

  it('renders single line breaks between inline formatted runs', () => {
    const html = render('**First line**\n**Second line**');
    expect(html).toMatch(
      /<strong[^>]*>First line<\/strong><br\s*\/?>\s*<strong[^>]*>Second line<\/strong>/
    );
  });

  it.each([
    [
      'list item',
      '- First line\n  second line',
      /<li[\s>][\s\S]*First line<br\s*\/?>\s*second line[\s\S]*<\/li>/,
    ],
    [
      'blockquote',
      '> First line\n> second line',
      /<blockquote[\s>][\s\S]*First line<br\s*\/?>\s*second line[\s\S]*<\/blockquote>/,
    ],
    [
      'link text',
      '[First line\nsecond line](https://example.com)',
      /<a[\s>][\s\S]*First line<br\s*\/?>\s*second line[\s\S]*<\/a>/,
    ],
  ])('renders a single line break inside a %s', (_label, markdown, pattern) => {
    expect(render(markdown)).toMatch(pattern);
  });

  it('keeps exact whitespace inside a fenced code block without inserting <br>', () => {
    const snippet = 'const a = 1;\n  const b = 2;\n\nconst c = 3;';
    const html = render(`\`\`\`ts\n${snippet}\n\`\`\``);
    expect(html).toContain('data-slot="code-block"');
    expect(html).not.toContain('<br');
    const code = html.match(/<code[^>]*>([\s\S]*?)<\/code>/)?.[1]?.replace(/<[^>]+>/g, '');
    expect(code).toBe(snippet);
  });

  it('keeps blank-line paragraphs, lists, tables and headings unchanged', () => {
    const html = render(
      '# Heading\n\nFirst paragraph.\n\nSecond paragraph.\n\n- one\n- two\n\n| A | B |\n| - | - |\n| 1 | 2 |'
    );
    expect(html).toContain('<h1');
    expect(html.match(/<p[\s>]/g)).toHaveLength(2);
    expect(html.match(/<li[\s>]/g)).toHaveLength(2);
    expect(html).toContain('<table');
    expect(html).not.toContain('<br');
  });

  it('joins single-newline lines when breaks is false', () => {
    const html = render('Wrapped line one\nwrapped line two', { breaks: false });
    expect(html).not.toContain('<br');
    expect(html).toContain('Wrapped line one');
    expect(html).toContain('wrapped line two');
  });
});
