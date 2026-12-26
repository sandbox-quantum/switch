import type { ChatAttachment } from '@switch-console/switch-client/contracts/chats';
import { failureText } from '@switch-console/switch-client/model/failures';
import { Download, FileIcon, FileText, Loader2, X } from 'lucide-react';
import { useEffect, useState } from 'react';
import { type ChatHost, useChatHost } from '../host';
import { attachmentFilename } from '../model/attachment-filename';
import {
  imageTypeOf,
  type PreviewKind,
  previewKindOf,
  previewText,
} from '../model/attachment-preview';
import { Button } from '../primitives/button';
import { Dialog, DialogClose, DialogContent, DialogTitle } from '../primitives/dialog';
import { ChatMarkdown } from '../ui/chat-markdown';

/**
 * A room image's bytes, fetched through the chat's media route (which checks
 * membership and that the file belongs to the room) and kept for the session
 * as object URLs — dropped when the person loses the room or the server's
 * chats are reset. Only images are drawn from them; saving a file is the
 * host's (`ChatHost.saveAttachment`), which never renders it. A text preview
 * (`ChatFilePreview`) reads the bytes as text and never keeps them.
 */
const media = new Map<string, Promise<string>>();
const mediaKey = (serverId: string, roomId: string, uri: string) =>
  JSON.stringify([serverId, roomId, uri]);

/** Forgets the files of rooms the person lost, or of a server whose chats were reset. */
export function dropMedia(match: (serverId: string, roomId: string) => boolean): void {
  for (const [key, url] of media) {
    const [serverId, roomId] = JSON.parse(key) as [string, string];
    if (!match(serverId, roomId)) continue;
    media.delete(key);
    void url.then((value) => URL.revokeObjectURL(value)).catch(() => {});
  }
}
function decodeBase64(data: string): Uint8Array<ArrayBuffer> {
  return Uint8Array.from(atob(data), (char) => char.charCodeAt(0));
}

/** An image's object URL, typed as `imageType` (the attachment's own, or one from its extension). */
function mediaUrl(
  host: ChatHost,
  serverId: string,
  roomId: string,
  uri: string,
  imageType: string
): Promise<string> {
  const key = mediaKey(serverId, roomId, uri);
  let url = media.get(key);
  if (!url) {
    url = host.media(serverId, roomId, uri).then(({ data }) => {
      return URL.createObjectURL(new Blob([decodeBase64(data)], { type: imageType }));
    });
    url.catch(() => media.delete(key));
    media.set(key, url);
  }
  return url;
}

async function saveAttachment(
  host: ChatHost,
  serverId: string,
  roomId: string,
  attachment: ChatAttachment
): Promise<void> {
  try {
    await host.saveAttachment(serverId, roomId, attachment);
  } catch (caught) {
    host.toast({
      title: failureText(caught, 'Could not download the file.'),
      variant: 'destructive',
    });
  }
}

function DownloadButton({ filename, onClick }: { filename: string; onClick: () => void }) {
  return (
    <Button
      type="button"
      variant="secondary"
      size="icon-xs"
      aria-label={`Download ${filename}`}
      title={`Download ${filename}`}
      onClick={onClick}
    >
      <Download className="size-3" />
    </Button>
  );
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function ChatImage({
  serverId,
  roomId,
  attachment,
  imageType,
}: {
  serverId: string;
  roomId: string;
  attachment: ChatAttachment;
  imageType: string;
}) {
  const host = useChatHost();
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    let cancelled = false;
    mediaUrl(host, serverId, roomId, attachment.uri, imageType)
      .then((value) => !cancelled && setUrl(value))
      .catch(
        (caught: unknown) =>
          !cancelled && setError(failureText(caught, 'Could not load the image.'))
      );
    return () => {
      cancelled = true;
    };
  }, [host, serverId, roomId, attachment.uri, imageType]);
  if (error) return <p className="text-xs text-foreground-destructive">{error}</p>;
  if (!url)
    return (
      <span className="flex size-24 items-center justify-center rounded-lg bg-background-1">
        <Loader2 className="size-4 animate-spin text-foreground-muted" />
      </span>
    );
  const save = () => void saveAttachment(host, serverId, roomId, attachment);
  const name = attachmentFilename(attachment.filename);
  return (
    <span className="group/image relative inline-block max-w-full">
      <button
        type="button"
        aria-label={`Open ${name}`}
        onClick={() => setOpen(true)}
        className="block max-w-full cursor-zoom-in rounded-lg"
      >
        <img
          src={url}
          alt={name}
          className="max-h-72 max-w-full rounded-lg border border-border object-contain"
        />
      </button>
      <span className="absolute top-1 right-1 opacity-0 shadow-sm transition-opacity group-focus-within/image:opacity-100 group-hover/image:opacity-100">
        <DownloadButton filename={name} onClick={save} />
      </span>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent
          className="inset-0 h-full max-h-none w-full max-w-none translate-x-0 translate-y-0 gap-2 rounded-none bg-black/85 p-4 ring-0 sm:max-w-none"
          onClick={(event) => {
            // The popup fills the window, so its empty area stands in for the backdrop.
            if (!(event.target as Element).closest('img, button')) setOpen(false);
          }}
        >
          <div className="flex shrink-0 items-center gap-2">
            <DialogTitle className="min-w-0 flex-1 truncate text-sm font-medium text-white">
              {name}
            </DialogTitle>
            <DownloadButton filename={name} onClick={save} />
            <DialogClose
              render={
                <Button type="button" variant="secondary" size="icon-xs" aria-label="Close" />
              }
            >
              <X className="size-3" />
            </DialogClose>
          </div>
          <div className="flex min-h-0 flex-1 items-center justify-center">
            <img src={url} alt={name} className="max-h-full max-w-full object-contain" />
          </div>
        </DialogContent>
      </Dialog>
    </span>
  );
}

function ChatFileChip({
  serverId,
  roomId,
  attachment,
}: {
  serverId: string;
  roomId: string;
  attachment: ChatAttachment;
}) {
  const host = useChatHost();
  const [busy, setBusy] = useState(false);
  const download = async () => {
    setBusy(true);
    await saveAttachment(host, serverId, roomId, attachment);
    setBusy(false);
  };
  const name = attachmentFilename(attachment.filename);
  return (
    <button
      type="button"
      onClick={() => void download()}
      className="flex max-w-xs items-center gap-2 rounded-lg border border-border bg-background-1 px-3 py-2 text-left text-xs hover:bg-background-2"
      title={`Download ${name}`}
    >
      {busy ? (
        <Loader2 className="size-4 shrink-0 animate-spin" />
      ) : (
        <FileIcon className="size-4 shrink-0 text-foreground-muted" />
      )}
      <span className="min-w-0 truncate">{name}</span>
      <span className="shrink-0 text-foreground-muted">{formatSize(attachment.size)}</span>
    </button>
  );
}

type PreviewState =
  | { state: 'loading' }
  | { state: 'shown'; text: string }
  | { state: 'unreadable' }
  | { state: 'failed'; error: string };

/**
 * A text-like attachment read in place: Markdown through the chat's renderer,
 * which drops raw HTML, and anything else as plain text. The file is fetched
 * when the preview opens, and shown only when it is UTF-8 text within the
 * preview cap; otherwise it can still be downloaded.
 */
function ChatFilePreview({
  serverId,
  roomId,
  attachment,
  kind,
  open,
  onOpenChange,
  onDownload,
}: {
  serverId: string;
  roomId: string;
  attachment: ChatAttachment;
  kind: PreviewKind;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDownload: () => void;
}) {
  const host = useChatHost();
  const [preview, setPreview] = useState<PreviewState>({ state: 'loading' });
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setPreview({ state: 'loading' });
    host
      .media(serverId, roomId, attachment.uri)
      .then(({ data }) => {
        if (cancelled) return;
        const text = previewText(decodeBase64(data));
        setPreview(text === null ? { state: 'unreadable' } : { state: 'shown', text });
      })
      .catch(
        (caught: unknown) =>
          !cancelled &&
          setPreview({ state: 'failed', error: failureText(caught, 'Could not load the file.') })
      );
    return () => {
      cancelled = true;
    };
  }, [open, host, serverId, roomId, attachment.uri]);
  const name = attachmentFilename(attachment.filename);
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="h-[calc(100dvh-4rem)] gap-2 p-4 sm:max-w-3xl">
        <div className="flex shrink-0 items-center gap-2">
          <DialogTitle className="min-w-0 flex-1 truncate text-sm font-medium">{name}</DialogTitle>
          <DownloadButton filename={name} onClick={onDownload} />
          <DialogClose
            render={<Button type="button" variant="secondary" size="icon-xs" aria-label="Close" />}
          >
            <X className="size-3" />
          </DialogClose>
        </div>
        <div className="min-h-0 flex-1 overflow-auto rounded-lg border border-border bg-background-1 p-3">
          {preview.state === 'loading' && (
            <Loader2 aria-label="Loading" className="size-4 animate-spin text-foreground-muted" />
          )}
          {preview.state === 'failed' && (
            <p className="text-xs text-foreground-destructive">{preview.error}</p>
          )}
          {preview.state === 'unreadable' && (
            <p className="text-xs text-foreground-muted">
              This file is not text that can be shown here. Download it to open it.
            </p>
          )}
          {preview.state === 'shown' &&
            (kind === 'markdown' ? (
              <ChatMarkdown breaks={false}>{preview.text}</ChatMarkdown>
            ) : (
              <pre
                data-slot="attachment-text"
                className="font-mono text-xs break-words whitespace-pre-wrap text-foreground"
              >
                {preview.text}
              </pre>
            ))}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function ChatPreviewChip({
  serverId,
  roomId,
  attachment,
  kind,
}: {
  serverId: string;
  roomId: string;
  attachment: ChatAttachment;
  kind: PreviewKind;
}) {
  const host = useChatHost();
  const [open, setOpen] = useState(false);
  const save = () => void saveAttachment(host, serverId, roomId, attachment);
  const name = attachmentFilename(attachment.filename);
  return (
    <span className="flex max-w-xs items-center gap-1 rounded-lg border border-border bg-background-1 pr-2 text-xs">
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="flex min-w-0 flex-1 items-center gap-2 rounded-lg px-3 py-2 text-left hover:bg-background-2"
        title={`Preview ${name}`}
        aria-label={`Preview ${name}`}
      >
        <FileText className="size-4 shrink-0 text-foreground-muted" />
        <span className="min-w-0 truncate">{name}</span>
        <span className="shrink-0 text-foreground-muted">{formatSize(attachment.size)}</span>
      </button>
      <DownloadButton filename={name} onClick={save} />
      <ChatFilePreview
        serverId={serverId}
        roomId={roomId}
        attachment={attachment}
        kind={kind}
        open={open}
        onOpenChange={setOpen}
        onDownload={save}
      />
    </span>
  );
}

function ChatAttachmentItem({
  serverId,
  roomId,
  attachment,
}: {
  serverId: string;
  roomId: string;
  attachment: ChatAttachment;
}) {
  const imageType = imageTypeOf(attachment);
  if (imageType !== null)
    return (
      <ChatImage
        serverId={serverId}
        roomId={roomId}
        attachment={attachment}
        imageType={imageType}
      />
    );
  const kind = previewKindOf(attachment);
  if (kind !== null)
    return (
      <ChatPreviewChip serverId={serverId} roomId={roomId} attachment={attachment} kind={kind} />
    );
  return <ChatFileChip serverId={serverId} roomId={roomId} attachment={attachment} />;
}

export function ChatAttachments({
  serverId,
  roomId,
  attachments,
}: {
  serverId: string;
  roomId: string;
  attachments: ChatAttachment[];
}) {
  if (!attachments.length) return null;
  return (
    <div className="flex flex-wrap gap-2">
      {attachments.map((attachment) => (
        <ChatAttachmentItem
          key={attachment.uri}
          serverId={serverId}
          roomId={roomId}
          attachment={attachment}
        />
      ))}
    </div>
  );
}
