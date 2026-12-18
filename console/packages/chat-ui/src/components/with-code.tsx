/** `text`, with what is between backticks shown as code: how a login hint names a command or file. */
export function WithCode({ text }: { text: string }) {
  return (
    <>
      {text.split('`').map((part, index) =>
        index % 2 === 1 ? (
          <code key={index} className="rounded bg-background-tertiary px-1">
            {part}
          </code>
        ) : (
          part
        )
      )}
    </>
  );
}
