import { FileUp } from 'lucide-react';
import { type DragEvent, useRef, useState } from 'react';
import { ZULIPRC_MAX_LENGTH } from '../model/zuliprc';
import { Button } from '../primitives/button';
import { Field, FieldLabel } from '../primitives/field';
import { Textarea } from '../primitives/textarea';

/** A zuliprc file's text, or why it could not be read. */
export type ZuliprcFileText = { kind: 'text'; text: string } | { kind: 'refused'; reason: string };

/** The text of a zuliprc file given to a {@link ZuliprcBox}, refused where it is too big to be one. */
export async function zuliprcFileText(file: File): Promise<ZuliprcFileText> {
  if (file.size > ZULIPRC_MAX_LENGTH) {
    return { kind: 'refused', reason: 'That file is too big to be a zuliprc.' };
  }
  try {
    return { kind: 'text', text: await file.text() };
  } catch {
    return { kind: 'refused', reason: 'Could not read that file. Paste its text instead.' };
  }
}

/**
 * Where a zuliprc is given: pasted, dropped, or chosen as a file. The box
 * itself stays empty, so what is pasted is handed on at once and never shown.
 */
export function ZuliprcBox({
  id,
  label,
  takeText,
  takeFile,
}: {
  id: string;
  label: string;
  takeText: (text: string) => void;
  takeFile: (file: File) => void;
}) {
  const [dragging, setDragging] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);

  const drop = (e: DragEvent<HTMLTextAreaElement>) => {
    // Left alone, a file dropped on the page opens in place of the app.
    e.preventDefault();
    setDragging(false);
    const file = e.dataTransfer.files[0];
    if (file) takeFile(file);
    else takeText(e.dataTransfer.getData('text/plain'));
  };

  return (
    <>
      <Field>
        <FieldLabel htmlFor={id} className="sr-only">
          {label}
        </FieldLabel>
        <Textarea
          id={id}
          className={dragging ? 'border-border-primary' : undefined}
          placeholder="Paste the zuliprc, or drop the file here"
          spellCheck={false}
          autoComplete="off"
          // Always empty: what is pasted is read at once and never kept or shown.
          value=""
          onChange={(e) => takeText(e.target.value)}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={drop}
        />
      </Field>
      <input
        ref={fileInput}
        type="file"
        className="hidden"
        aria-label={`${label} file`}
        onChange={(e) => {
          const file = e.target.files?.[0];
          // Cleared, so choosing the same file again reads it again.
          e.target.value = '';
          if (file) takeFile(file);
        }}
      />
      <Button size="sm" variant="outline" onClick={() => fileInput.current?.click()}>
        <FileUp className="size-3.5" />
        Choose the file
      </Button>
    </>
  );
}
