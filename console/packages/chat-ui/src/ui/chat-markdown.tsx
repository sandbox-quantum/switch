import { mermaid } from '@streamdown/mermaid';
import {
  type MentionPerson,
  type MentionTarget,
  mentionSegments,
  mentionTokens,
  personTargets,
} from '@switch-console/switch-client/model/mentions';
import type * as React from 'react';
import { useMemo } from 'react';
import {
  defaultComponents,
  defaultRehypePlugins,
  defaultRemarkPlugins,
  defaultUrlTransform,
  Streamdown,
  type Components,
  type ExtraProps,
  type PluginConfig,
  type UrlTransform,
} from 'streamdown';
import type { PluggableList } from 'unified';
import { MENTION_BADGE } from '../components/mention-mark';
import { useChatHost } from '../host';
import { cn } from '../model/cn';
import { CONSOLE_LINK_PREFIX, CONSOLE_LINK_SCHEME } from '../model/console-links';
import { contentLinkHandlers } from '../model/content-link';
import { PLATFORM_LOGO_PREFIX, platformOfLogoUrl } from '../model/platform-logo';
import { AskBeforeLoading, loadsFromElsewhere } from './ask-before-loading';
import { CodeBlock } from './code-block';

/**
 * Streamdown's defaults minus `rehype-raw`: chat text is written by agents and
 * other people, so HTML in it is dropped rather than parsed (`skipHtml` below
 * removes the raw nodes; without `rehype-raw` nothing would turn them into
 * elements anyway). Sanitize and harden stay.
 */
const REHYPE_PLUGINS: PluggableList = [
  withPersonMentions(withConsoleLinks(defaultRehypePlugins.sanitize)),
  defaultRehypePlugins.harden,
];

type MdastNode = {
  type: string;
  value?: string;
  children?: MdastNode[];
  data?: { hName?: string; hProperties?: Record<string, string> };
};

/**
 * Turns single newlines inside Markdown text nodes into hard `<br>` breaks so
 * chat messages match Slack, Mattermost, Teams, Telegram, Discord and WhatsApp.
 * Code blocks (`code`) and inline code (`inlineCode`) are leaf nodes with no
 * `text` children, so their whitespace stays untouched; blank-line paragraphs,
 * lists, tables and headings are already parsed into their own block nodes.
 */
function remarkSoftBreaks() {
  return (tree: MdastNode) => {
    visitSoftBreaks(tree);
  };
}

function visitSoftBreaks(node: MdastNode): void {
  const { children } = node;
  if (!children) return;
  for (let i = 0; i < children.length; i += 1) {
    const child = children[i];
    if (child.type === 'text' && typeof child.value === 'string' && /[\r\n]/.test(child.value)) {
      const parts = child.value.split(/\r?\n|\r/);
      const replacement: MdastNode[] = [];
      for (let j = 0; j < parts.length; j += 1) {
        if (parts[j].length > 0) replacement.push({ type: 'text', value: parts[j] });
        if (j < parts.length - 1) replacement.push({ type: 'break' });
      }
      children.splice(i, 1, ...replacement);
      i += replacement.length - 1;
    } else {
      visitSoftBreaks(child);
    }
  }
}

/**
 * Draws each whole `@name` of `people` in the text as a person's mention badge
 * (`<mark data-mention="person">`), as a person's own message draws it. Code
 * keeps its text as written: inline code and code blocks are leaf nodes with
 * no `text` children, so a name quoted there is never badged.
 */
function remarkPersonMentions(people: MentionPerson[]) {
  const targets = personTargets(people);
  return () => (tree: MdastNode) => {
    visitMentions(tree, targets);
  };
}

function visitMentions(node: MdastNode, targets: MentionTarget[]): void {
  const { children } = node;
  if (!children) return;
  for (let i = 0; i < children.length; i += 1) {
    const child = children[i];
    if (child.type === 'text' && typeof child.value === 'string') {
      const tokens = mentionTokens(child.value, targets);
      if (!tokens.length) continue;
      const replacement: MdastNode[] = mentionSegments(child.value, tokens).map((segment) =>
        segment.token
          ? {
              type: 'personMention',
              data: { hName: 'mark', hProperties: { dataMention: 'person' } },
              children: [{ type: 'text', value: segment.text }],
            }
          : { type: 'text', value: segment.text }
      );
      children.splice(i, 1, ...replacement);
      i += replacement.length - 1;
    } else {
      visitMentions(child, targets);
    }
  }
}

const REMARK_PLUGINS_STRICT: PluggableList = Object.values(defaultRemarkPlugins);
const REMARK_PLUGINS_BREAKS: PluggableList = [...REMARK_PLUGINS_STRICT, remarkSoftBreaks];

type SanitizeSchema = {
  protocols?: Record<string, string[]>;
  tagNames?: string[];
  attributes?: Record<string, unknown[]>;
};

/**
 * The sanitizer, letting links to Console pages keep their `href`, and
 * messaging-app logos their `src`: its schema allows web and mail addresses
 * only, and a `switchdash:` one would arrive stripped, as text marked blocked.
 */
function withConsoleLinks(sanitize: PluggableList[number]): PluggableList[number] {
  const [plugin, schema] = sanitize as [unknown, SanitizeSchema];
  return [
    plugin,
    {
      ...schema,
      protocols: {
        ...schema.protocols,
        href: [...(schema.protocols?.href ?? []), CONSOLE_LINK_SCHEME],
        src: [...(schema.protocols?.src ?? []), CONSOLE_LINK_SCHEME],
      },
    },
  ] as PluggableList[number];
}

/**
 * The sanitizer, letting the mention badges `remarkPersonMentions` makes keep
 * their element. Chat text can't make one itself: its HTML is dropped
 * (`skipHtml`), and no Markdown syntax writes a `mark`.
 */
function withPersonMentions(sanitize: PluggableList[number]): PluggableList[number] {
  const [plugin, schema] = sanitize as [unknown, SanitizeSchema];
  return [
    plugin,
    {
      ...schema,
      tagNames: [...(schema.tagNames ?? []), 'mark'],
      attributes: { ...schema.attributes, mark: [['dataMention', 'person']] },
    },
  ] as PluggableList[number];
}

/**
 * Links to Console pages and messaging-app logos pass; everything else gets
 * the usual unsafe-protocol filter.
 */
const urlTransform: UrlTransform = (url, key, node) =>
  (key === 'href' && url.startsWith(CONSOLE_LINK_PREFIX)) ||
  (key === 'src' && url.startsWith(PLATFORM_LOGO_PREFIX))
    ? url
    : defaultUrlTransform(url, key, node);

type WithChildren = { children?: React.ReactNode } & ExtraProps;

function ChatLink({ href, children }: React.ComponentProps<'a'> & ExtraProps) {
  const { openLink } = useChatHost();
  return (
    <a
      href={href}
      className="text-foreground underline decoration-foreground-passive underline-offset-2 hover:decoration-foreground"
      target="_blank"
      rel="noopener noreferrer"
      // Never let a link navigate the window, a middle-click included: the
      // host follows every link, whatever its scheme, and refuses those it
      // does not open.
      {...contentLinkHandlers(() => {
        if (typeof href === 'string') openLink(href);
      })}
    >
      {children}
    </a>
  );
}

function ChatCode({
  node: _node,
  children,
  className,
  ...props
}: React.ComponentProps<'code'> & ExtraProps) {
  if ('data-block' in props) {
    const language = /language-([\w+-]+)/.exec(className ?? '')?.[1];
    return <CodeBlock code={String(children).replace(/\n$/, '')} language={language} />;
  }
  return (
    <code className="rounded bg-background-2 px-1 py-0.5 font-mono text-[0.92em]">{children}</code>
  );
}

/**
 * What streamdown draws in place of an image whose address is still arriving:
 * a placeholder that fetches nothing.
 */
const INCOMPLETE_IMAGE = 'streamdown:incomplete-image';

/**
 * A messaging app where the message names one with its logo: the logo and the
 * app's name (the image's alt text) in bold, inline and on one line; an image
 * from another computer once the reader asks for it; any other image as usual.
 */
function ChatImage(props: React.ComponentProps<'img'> & ExtraProps) {
  const { hasBridgeIcon, BridgeIcon } = useChatHost();
  const platform = platformOfLogoUrl(props.src);
  if (platform === null) {
    const DefaultImage = defaultComponents.img;
    if (
      typeof props.src === 'string' &&
      props.src !== INCOMPLETE_IMAGE &&
      loadsFromElsewhere(props.src)
    )
      return (
        <AskBeforeLoading src={props.src} alt={props.alt ?? ''}>
          <DefaultImage {...props} referrerPolicy="no-referrer" />
        </AskBeforeLoading>
      );
    return <DefaultImage {...props} />;
  }
  return (
    <span className="inline-flex items-baseline gap-1 whitespace-nowrap">
      {hasBridgeIcon(platform) && (
        <span aria-hidden className="translate-y-[2px]">
          <BridgeIcon bridgeType={platform} size={14} />
        </span>
      )}
      <strong className="font-semibold">{props.alt}</strong>
    </span>
  );
}

const COMPONENTS: Components = {
  a: ChatLink,
  img: ChatImage,
  code: ChatCode,
  p: ({ children }: WithChildren) => <p className="my-2 leading-relaxed">{children}</p>,
  h1: ({ children }: WithChildren) => (
    <h1 className="mt-4 mb-2 text-base font-semibold first:mt-0">{children}</h1>
  ),
  h2: ({ children }: WithChildren) => (
    <h2 className="mt-4 mb-2 text-sm font-semibold first:mt-0">{children}</h2>
  ),
  h3: ({ children }: WithChildren) => (
    <h3 className="mt-3 mb-1 text-sm font-semibold first:mt-0">{children}</h3>
  ),
  h4: ({ children }: WithChildren) => (
    <h4 className="mt-3 mb-1 text-sm font-medium first:mt-0">{children}</h4>
  ),
  h5: ({ children }: WithChildren) => (
    <h5 className="mt-2 mb-1 text-xs font-medium first:mt-0">{children}</h5>
  ),
  h6: ({ children }: WithChildren) => (
    <h6 className="mt-2 mb-1 text-xs font-medium text-foreground-muted first:mt-0">{children}</h6>
  ),
  ul: ({ children }: WithChildren) => (
    <ul className="my-2 ml-5 list-disc space-y-1 marker:text-foreground-passive">{children}</ul>
  ),
  ol: ({ children }: WithChildren) => (
    <ol className="my-2 ml-5 list-decimal space-y-1 marker:text-foreground-passive">{children}</ol>
  ),
  li: ({ children }: WithChildren) => <li className="leading-relaxed">{children}</li>,
  blockquote: ({ children }: WithChildren) => (
    <blockquote className="my-2 border-l-2 border-border pl-3 text-foreground-muted">
      {children}
    </blockquote>
  ),
  table: ({ children }: WithChildren) => (
    <div className="my-2 overflow-x-auto rounded-md border border-border">
      <table className="w-full min-w-max border-collapse text-left text-xs">{children}</table>
    </div>
  ),
  thead: ({ children }: WithChildren) => (
    <thead className="border-b border-border bg-background-2">{children}</thead>
  ),
  th: ({ children }: WithChildren) => (
    <th className="border-r border-border px-2.5 py-1.5 font-semibold last:border-r-0">
      {children}
    </th>
  ),
  td: ({ children }: WithChildren) => (
    <td className="border-t border-r border-border px-2.5 py-1.5 align-top last:border-r-0">
      {children}
    </td>
  ),
  hr: (_props: ExtraProps) => <hr className="my-4 border-border" />,
  strong: ({ children }: WithChildren) => <strong className="font-semibold">{children}</strong>,
  // People are never tinted: their badge stays grey, as in a person's message.
  mark: ({ children }: WithChildren) => (
    <mark data-mention="person" className={cn(MENTION_BADGE, 'text-foreground')}>
      {children}
    </mark>
  ),
};

const NO_PEOPLE: MentionPerson[] = [];

/** Markdown for chat messages, tolerant of a reply that is still streaming in. */
export function ChatMarkdown({
  children,
  className,
  breaks = true,
  people = NO_PEOPLE,
}: {
  children: string;
  className?: string;
  /** Render single newlines as `<br>` line breaks (on for chat, off for documents). */
  breaks?: boolean;
  /** People the text mentions, each `@name` of theirs drawn as a mention badge. */
  people?: MentionPerson[];
}) {
  const plugins = useMemo<PluginConfig>(() => ({ mermaid }), []);
  const base = breaks ? REMARK_PLUGINS_BREAKS : REMARK_PLUGINS_STRICT;
  // Who the people are, not the array's identity: callers build it each render.
  const peopleKey = JSON.stringify(people.map((person) => [person.userId, person.name]));
  const remarkPlugins = useMemo<PluggableList>(() => {
    const named = (JSON.parse(peopleKey) as [string, string][]).map(([userId, name]) => ({
      userId,
      name,
    }));
    return named.length ? [...base, remarkPersonMentions(named)] : base;
  }, [base, peopleKey]);
  return (
    <Streamdown
      className={cn('min-w-0 text-sm text-foreground', className)}
      components={COMPONENTS}
      remarkPlugins={remarkPlugins}
      rehypePlugins={REHYPE_PLUGINS}
      urlTransform={urlTransform}
      skipHtml
      controls={false}
      linkSafety={{ enabled: false }}
      plugins={plugins}
    >
      {children}
    </Streamdown>
  );
}
