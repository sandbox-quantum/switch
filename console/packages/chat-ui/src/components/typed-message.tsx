import { useContext, useEffect, useState } from 'react';
import { ChatMarkdown } from '../ui/chat-markdown';
import { TypedEntranceSaid } from './chat-entrance';
import { type BubbleEntrance, TypedBubble } from './meet-buddy-intro';

/** The pause after a paragraph finishes typing before the next one starts. */
const PARAGRAPH_GAP_MS = 450;

/** A paragraph rises into place as it starts typing. */
const PARAGRAPH_ENTRANCE: BubbleEntrance = {
  from: { opacity: 0, scale: 1, y: 8 },
  transition: { duration: 0.3, ease: [0.22, 1, 0.36, 1] },
};

/** Laid out as `ChatMarkdown` lays out paragraphs, so the message does not move when it takes over. */
const PARAGRAPHS_CLASS =
  'space-y-4 whitespace-normal [&>*:first-child]:mt-0 [&>*:last-child]:mb-0 min-w-0 text-sm text-foreground';

/**
 * An agent's message said a paragraph at a time, as buddy talks during
 * onboarding: each one rises in and types itself out, then the next follows.
 * Typed as plain text, then drawn as Markdown once all of it is said, when it
 * tells `TypedEntranceSaid`.
 */
export function TypedMessage({ text }: { text: string }) {
  const said = useContext(TypedEntranceSaid);
  const paragraphs = text
    .split(/\n\s*\n/)
    .map((paragraph) => paragraph.trim())
    .filter((paragraph) => paragraph !== '');
  const [count, setCount] = useState(0);

  useEffect(() => {
    if (count >= paragraphs.length) said();
  }, [count, paragraphs.length, said]);

  const typed = (index: number) => {
    setTimeout(
      () => setCount((current) => (current === index ? index + 1 : current)),
      PARAGRAPH_GAP_MS
    );
  };

  if (count >= paragraphs.length) return <ChatMarkdown>{text}</ChatMarkdown>;
  return (
    <div className={PARAGRAPHS_CLASS}>
      {paragraphs.slice(0, count + 1).map((paragraph, index) => (
        <TypedBubble
          key={index}
          className="my-2 leading-relaxed"
          entrance={PARAGRAPH_ENTRANCE}
          layoutId={null}
          text={paragraph}
          state={index < count ? 'done' : 'typing'}
          animated
          onTyped={() => typed(index)}
        />
      ))}
    </div>
  );
}
