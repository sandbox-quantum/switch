import type { ChatAttachment } from '@switch-console/switch-client/contracts/chats';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import {
  imageTypeOf,
  PREVIEW_MAX_BYTES,
  previewKindOf,
  previewText,
} from '../model/attachment-preview';
import { withChatHost } from '../testing';
import { ChatAttachments } from './chat-attachments';

afterEach(cleanup);

function attachment(overrides: Partial<ChatAttachment>): ChatAttachment {
  return {
    uri: `mxc://s/${Math.random().toString(36).slice(2)}`,
    filename: 'file',
    mimetype: 'application/octet-stream',
    size: 10,
    ...overrides,
  } as ChatAttachment;
}

function base64(text: string | Uint8Array): string {
  const bytes = typeof text === 'string' ? new TextEncoder().encode(text) : text;
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function draw(item: ChatAttachment, body: string | Uint8Array = '') {
  const media = vi.fn(async () => ({ mimeType: item.mimetype, data: base64(body) }));
  const saveAttachment = vi.fn(async () => {});
  render(
    withChatHost(<ChatAttachments serverId="s" roomId="r" attachments={[item]} />, {
      media,
      saveAttachment,
    })
  );
  return { media, saveAttachment };
}

describe('which attachments web chat previews', () => {
  it.each([
    ['digest.md', 'text/markdown', 'markdown'],
    ['digest.md', 'application/octet-stream', 'markdown'],
    ['digest.md', 'text/plain', 'markdown'],
    ['notes.txt', 'text/plain; charset=utf-8', 'text'],
    ['data.csv', 'text/csv', 'text'],
    ['data.json', 'application/json', 'text'],
    ['data.json', '', 'text'],
    ['run.log', 'application/octet-stream', 'text'],
    ['page.html', 'text/html', null],
    ['page.md', 'text/html', null],
    ['demo.mp4', 'video/mp4', null],
    ['blob.bin', 'application/octet-stream', null],
  ])('%s sent as "%s" previews as %s', (filename, mimetype, kind) => {
    expect(previewKindOf({ filename, mimetype, size: 10 })).toBe(kind);
  });

  it('previews nothing over the cap', () => {
    const md = { filename: 'big.md', mimetype: 'text/markdown' };
    expect(previewKindOf({ ...md, size: PREVIEW_MAX_BYTES })).toBe('markdown');
    expect(previewKindOf({ ...md, size: PREVIEW_MAX_BYTES + 1 })).toBeNull();
  });

  it.each([
    ['chart.png', 'image/png', 'image/png'],
    ['chart.png', 'application/octet-stream', 'image/png'],
    ['photo.JPG', '', 'image/jpeg'],
    ['logo.svg', 'application/octet-stream', null],
    ['chart.png', 'text/plain', null],
    ['report.pdf', 'application/pdf', null],
  ])('%s sent as "%s" is drawn as image %s', (filename, mimetype, type) => {
    expect(imageTypeOf({ filename, mimetype })).toBe(type);
  });

  it('reads only UTF-8 text without NUL bytes', () => {
    expect(previewText(new TextEncoder().encode('héllo'))).toBe('héllo');
    expect(previewText(new Uint8Array([0xff, 0xfe, 0x00]))).toBeNull();
    expect(previewText(new Uint8Array([0x61, 0x00, 0x62]))).toBeNull();
    expect(previewText(new Uint8Array(PREVIEW_MAX_BYTES + 1).fill(0x61))).toBeNull();
  });
});

describe('ChatAttachments', () => {
  it('opens a Markdown digest as rendered Markdown, with a download button', async () => {
    const item = attachment({ filename: 'digest.md', mimetype: 'text/markdown' });
    const { media, saveAttachment } = draw(item, '# Weekly digest\n\n**Three** wins');
    expect(media).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole('button', { name: 'Preview digest.md' }));

    const heading = await screen.findByRole('heading', { name: 'Weekly digest' });
    expect(heading).toBeInTheDocument();
    expect(screen.getByText('Three').tagName).toBe('STRONG');
    expect(media).toHaveBeenCalledWith('s', 'r', item.uri);
    const dialog = screen.getByRole('dialog');
    const download = Array.from(dialog.querySelectorAll('button')).find(
      (button) => button.getAttribute('aria-label') === 'Download digest.md'
    );
    expect(download).toBeDefined();
    await userEvent.click(download!);
    expect(saveAttachment).toHaveBeenCalledWith('s', 'r', item);
  });

  it('never renders HTML in a Markdown file', async () => {
    const item = attachment({ filename: 'evil.md', mimetype: 'text/markdown' });
    draw(
      item,
      'Hi <img src=x onerror="alert(1)"> <script>alert(2)</script>\n\n<iframe src="https://example.com"></iframe>'
    );

    await userEvent.click(screen.getByRole('button', { name: 'Preview evil.md' }));

    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(dialog.textContent).toContain('Hi'));
    expect(dialog.querySelector('img, script, iframe')).toBeNull();
  });

  it('shows text, CSV and JSON as plain text', async () => {
    const body = '<b>not bold</b>\nname,score\n{"a": 1}';
    const item = attachment({ filename: 'data.csv', mimetype: 'text/csv' });
    draw(item, body);

    await userEvent.click(screen.getByRole('button', { name: 'Preview data.csv' }));

    const dialog = await screen.findByRole('dialog');
    await waitFor(() =>
      expect(dialog.querySelector('[data-slot="attachment-text"]')?.textContent).toBe(body)
    );
    expect(dialog.querySelector('b')).toBeNull();
  });

  it('offers only download for a file that is not UTF-8 text', async () => {
    const item = attachment({ filename: 'notes.txt', mimetype: 'text/plain' });
    draw(item, new Uint8Array([0xff, 0xfe, 0xfd]));

    await userEvent.click(screen.getByRole('button', { name: 'Preview notes.txt' }));

    expect(await screen.findByText(/not text that can be shown here/)).toBeInTheDocument();
    expect(screen.getByRole('dialog').querySelector('[data-slot="attachment-text"]')).toBeNull();
  });

  it('offers only download for a file over the cap', async () => {
    const item = attachment({
      filename: 'big.md',
      mimetype: 'text/markdown',
      size: PREVIEW_MAX_BYTES + 1,
    });
    const { media, saveAttachment } = draw(item);

    expect(screen.queryByRole('button', { name: 'Preview big.md' })).toBeNull();
    await userEvent.click(screen.getByTitle('Download big.md'));

    expect(saveAttachment).toHaveBeenCalledWith('s', 'r', item);
    expect(media).not.toHaveBeenCalled();
  });

  it('offers only download for a video', async () => {
    const item = attachment({ filename: 'demo.mp4', mimetype: 'video/mp4' });
    const { media } = draw(item);

    expect(screen.queryByRole('button', { name: /Preview/ })).toBeNull();
    expect(screen.getByTitle('Download demo.mp4')).toBeInTheDocument();
    expect(media).not.toHaveBeenCalled();
  });

  it('draws an image sent with a generic type as an image', async () => {
    const createObjectURL = vi.fn((_blob: Blob) => 'blob:chart');
    const original = URL.createObjectURL;
    URL.createObjectURL = createObjectURL;
    onTestFinished(() => {
      URL.createObjectURL = original;
    });
    const item = attachment({ filename: 'chart.png', mimetype: 'application/octet-stream' });
    draw(item, new Uint8Array([0x89, 0x50, 0x4e, 0x47]));

    const image = await screen.findByRole('img', { name: 'chart.png' });

    expect(image).toHaveAttribute('src', 'blob:chart');
    expect(createObjectURL.mock.calls[0]![0].type).toBe('image/png');
  });
});
