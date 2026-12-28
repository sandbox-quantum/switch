import type { ChatAttachment } from '@switch-console/switch-client/contracts/chats';

/** The largest file web chat previews; anything bigger is download only. */
export const PREVIEW_MAX_BYTES = 256 * 1024;

/** Types a sender gives when it does not know the real one. */
const GENERIC_TYPES = new Set([
  '',
  'application/octet-stream',
  'binary/octet-stream',
  'application/binary',
  'application/unknown',
]);

/** Raster images by extension. No SVG: it is drawn only when the sender says so. */
const IMAGE_BY_EXTENSION: Record<string, string> = {
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
};

const MARKDOWN_TYPES = new Set(['text/markdown', 'text/x-markdown']);
const MARKDOWN_EXTENSIONS = new Set(['.md', '.markdown']);
const TEXT_TYPES = new Set([
  'text/plain',
  'text/csv',
  'text/tab-separated-values',
  'application/json',
]);
const TEXT_EXTENSIONS = new Set(['.txt', '.log', '.csv', '.tsv', '.json']);

export type PreviewKind = 'markdown' | 'text';

function bareType(mimetype: string): string {
  return mimetype.split(';', 1)[0]!.trim().toLowerCase();
}

function extensionOf(filename: string): string {
  const base = filename.split(/[/\\]/).pop() ?? '';
  const dot = base.lastIndexOf('.');
  return dot > 0 ? base.slice(dot).toLowerCase() : '';
}

/**
 * The image type to draw an attachment as, or null when it is not an image:
 * its own `image/` type, or for a file sent with a generic type, a raster
 * image extension.
 */
export function imageTypeOf(
  attachment: Pick<ChatAttachment, 'mimetype' | 'filename'>
): string | null {
  const type = bareType(attachment.mimetype);
  if (type.startsWith('image/')) return type;
  if (!GENERIC_TYPES.has(type)) return null;
  return IMAGE_BY_EXTENSION[extensionOf(attachment.filename)] ?? null;
}

/**
 * How web chat previews an attachment, or null when it offers download only:
 * Markdown, or plain text (text, CSV, TSV, JSON), by type, or by extension
 * when the type is generic. A file over {@link PREVIEW_MAX_BYTES} is never
 * previewed.
 */
export function previewKindOf(
  attachment: Pick<ChatAttachment, 'mimetype' | 'filename' | 'size'>
): PreviewKind | null {
  if (attachment.size > PREVIEW_MAX_BYTES) return null;
  const type = bareType(attachment.mimetype);
  const extension = extensionOf(attachment.filename);
  if (MARKDOWN_TYPES.has(type)) return 'markdown';
  if ((type === 'text/plain' || GENERIC_TYPES.has(type)) && MARKDOWN_EXTENSIONS.has(extension))
    return 'markdown';
  if (TEXT_TYPES.has(type)) return 'text';
  if (GENERIC_TYPES.has(type) && TEXT_EXTENSIONS.has(extension)) return 'text';
  return null;
}

/**
 * The text of a file's bytes, or null when it cannot be previewed: over
 * {@link PREVIEW_MAX_BYTES}, not valid UTF-8, or holding a NUL byte.
 */
export function previewText(bytes: Uint8Array): string | null {
  if (bytes.byteLength > PREVIEW_MAX_BYTES) return null;
  let text: string;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
  return text.includes('\u0000') ? null : text;
}
