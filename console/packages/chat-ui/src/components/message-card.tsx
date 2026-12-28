import type {
  ChatCardAnswer,
  UIButton,
  UISpec,
} from '@switch-console/switch-client/contracts/ui-spec';
import type { CardPress } from '@switch-console/switch-client/stores/chat-timeline-store';
import { ExternalLink } from 'lucide-react';
import { type ReactNode, useEffect } from 'react';
import { useChatHost } from '../host';
import { cn } from '../model/cn';
import { Button } from '../primitives/button';
import { Spinner } from '../primitives/spinner';
import { AskBeforeLoading } from '../ui/ask-before-loading';
import { CardChart } from '../ui/card-chart';
import { ChatMarkdown } from '../ui/chat-markdown';

/**
 * The card an agent attached to its message, drawn under the body from its
 * spec (`ui-spec.ts`). Text is markdown as a body is; images wait until the
 * reader asks for them, as a body's do. A Button press goes to the agent as
 * the reader's message (`onPress`); once a press answered the card its Buttons
 * go and a line says who pressed what, as on a messaging app. A press refused
 * because the card names who may press that button is said in a toast, and
 * the card stays open for them. A LinkButton opens its address.
 */

/** The refusals already toasted, so a card drawn again does not say it twice. */
const toasted = new WeakSet<CardPress>();

type Draw = {
  spec: UISpec;
  answered: boolean;
  press: CardPress | null;
  disabled: boolean;
  onPress: (button: UIButton) => void;
  openLink: (href: string) => void;
};

const ALIGN = { left: 'text-left', center: 'text-center', right: 'text-right' } as const;

const BUTTON_VARIANT = {
  primary: 'default',
  danger: 'destructive',
  default: 'outline',
} as const;

function CardImage({ url, alt, className }: { url: string; alt: string; className?: string }) {
  return (
    <AskBeforeLoading src={url} alt={alt}>
      <img
        src={url}
        alt={alt}
        referrerPolicy="no-referrer"
        className={cn(
          'max-h-72 max-w-full rounded-md border border-border object-contain',
          className
        )}
      />
    </AskBeforeLoading>
  );
}

function Markdown({ children, className }: { children: string; className?: string }) {
  return (
    <ChatMarkdown className={cn('[&_p:first-child]:mt-0 [&_p:last-child]:mb-0', className)}>
      {children}
    </ChatMarkdown>
  );
}

function Element({ id, draw }: { id: string; draw: Draw }): ReactNode {
  const element = draw.spec.elements[id];
  if (!element) return null;
  const children = element.children.map((child) => <Element key={child} id={child} draw={draw} />);
  switch (element.type) {
    case 'Card':
      return (
        <>
          {element.props.title && (
            <div className="text-sm font-semibold text-foreground">{element.props.title}</div>
          )}
          {element.props.subtitle && (
            <Markdown className="text-xs text-foreground-muted">{element.props.subtitle}</Markdown>
          )}
          {element.props.imageUrl && (
            <CardImage url={element.props.imageUrl} alt={element.props.title ?? 'Card image'} />
          )}
          {children}
        </>
      );
    case 'Section':
      return <div className="flex flex-col gap-3">{children}</div>;
    case 'Text':
      return (
        <Markdown
          className={cn(
            element.props.style === 'bold' && 'font-semibold',
            element.props.style === 'muted' && 'text-foreground-muted'
          )}
        >
          {element.props.content}
        </Markdown>
      );
    case 'Fields':
      return <dl className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2">{children}</dl>;
    case 'Field':
      return (
        <div className="min-w-0">
          <dt className="text-xs text-foreground-muted">{element.props.label}</dt>
          <dd>
            <Markdown>{element.props.value}</Markdown>
          </dd>
        </div>
      );
    case 'Table': {
      const { headers, rows, align, caption } = element.props;
      const alignOf = (column: number) => ALIGN[align?.[column] ?? 'left'];
      return (
        <div className="flex flex-col gap-1">
          <div className="overflow-x-auto rounded-md border border-border">
            <table className="w-full min-w-max border-collapse text-xs">
              <thead className="border-b border-border bg-background-2">
                <tr>
                  {headers.map((header, column) => (
                    <th
                      key={column}
                      className={cn(
                        'border-r border-border px-2.5 py-1.5 font-semibold last:border-r-0',
                        alignOf(column)
                      )}
                    >
                      {header}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, index) => (
                  <tr key={index}>
                    {row.map((cell, column) => (
                      <td
                        key={column}
                        className={cn(
                          'border-t border-r border-border px-2.5 py-1.5 align-top last:border-r-0',
                          alignOf(column)
                        )}
                      >
                        {cell}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {caption && <Markdown className="text-xs text-foreground-muted">{caption}</Markdown>}
        </div>
      );
    }
    case 'Chart':
      return <CardChart title={element.props.title} chart={element.props.chart} />;
    case 'Divider':
      return <hr className="border-border" />;
    case 'Image':
      return <CardImage url={element.props.url} alt={element.props.alt} />;
    case 'Actions': {
      const shown = element.children.filter(
        (child) => !(draw.answered && draw.spec.elements[child]?.type === 'Button')
      );
      if (!shown.length) return null;
      const refused =
        draw.press?.state === 'failed' && draw.press.failure !== 'not-a-presser'
          ? draw.press
          : null;
      return (
        <div className="flex flex-col gap-1.5">
          <div className="flex flex-wrap gap-2">
            {shown.map((child) => (
              <Element key={child} id={child} draw={draw} />
            ))}
          </div>
          {refused &&
            element.children.some((child) => {
              const each = draw.spec.elements[child];
              return each?.type === 'Button' && each.props.id === refused.buttonId;
            }) && (
              <p role="alert" className="text-xs text-foreground-destructive">
                {refused.error ?? 'Your answer was not sent.'}
              </p>
            )}
        </div>
      );
    }
    case 'Button': {
      const button = element.props;
      const pressing = draw.press?.state === 'pressing';
      return (
        <Button
          type="button"
          size="sm"
          variant={BUTTON_VARIANT[button.style ?? 'default']}
          disabled={draw.disabled || pressing}
          onClick={() => draw.onPress(button)}
        >
          {pressing && draw.press?.buttonId === button.id && <Spinner size="sm" />}
          {button.label}
        </Button>
      );
    }
    case 'LinkButton':
      return (
        <Button
          type="button"
          size="sm"
          variant="outline"
          title={element.props.url}
          onClick={() => draw.openLink(element.props.url)}
        >
          {element.props.label}
          <ExternalLink />
        </Button>
      );
  }
}

export function MessageCard({
  spec,
  answer,
  press,
  disabled,
  onPress,
}: {
  spec: UISpec;
  /** Who answered the card, once a press has; its Buttons are then gone. */
  answer: ChatCardAnswer | null;
  /** This reader's press waiting for the room, or refused. */
  press: CardPress | null;
  disabled: boolean;
  onPress: (button: UIButton) => void;
}) {
  const { openLink, toast } = useChatHost();
  const draw: Draw = { spec, answered: answer !== null, press, disabled, onPress, openLink };
  useEffect(() => {
    if (press?.state !== 'failed' || press.failure !== 'not-a-presser' || toasted.has(press))
      return;
    toasted.add(press);
    // One sentence as the title: a host may draw the title and description on one line.
    toast({ title: press.error ?? 'You can’t answer this card.', variant: 'destructive' });
  }, [press, toast]);
  return (
    <div
      data-testid="message-card"
      className="flex max-w-xl min-w-0 flex-col gap-3 rounded-xl border border-border bg-background px-4 py-3 text-sm"
    >
      <Element id={spec.root} draw={draw} />
      {answer && (
        <p className="text-xs text-foreground-muted">
          ✅ {answer.by} pressed <span className="font-medium text-foreground">{answer.label}</span>
        </p>
      )}
    </div>
  );
}
