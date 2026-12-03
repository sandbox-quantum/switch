import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@switch-console/chat-ui/primitives/tooltip';
import createDOMPurify, {
  type Config as DOMPurifyConfig,
  type DOMPurify as DOMPurifyInstance,
  type WindowLike,
} from 'dompurify';
import { Expand } from 'lucide-react';
import React, { useMemo } from 'react';
import { cn } from '@renderer/utils/utils';

interface MermaidDiagramPreviewProps {
  svg: string;
  compact?: boolean;
  onExpand: () => void;
}

const SVG_SANITIZE_CONFIG: DOMPurifyConfig = {
  USE_PROFILES: { svg: true, svgFilters: true },
  FORBID_TAGS: ['foreignObject', 'script', 'iframe', 'object', 'embed'],
  ADD_FORBID_CONTENTS: ['foreignObject', 'script', 'iframe', 'object', 'embed'],
};

const purifyByWindow = new WeakMap<object, DOMPurifyInstance>();

function getDOMPurify(): DOMPurifyInstance | null {
  if (typeof window === 'undefined' || typeof window.document === 'undefined') {
    return null;
  }
  let instance = purifyByWindow.get(window);
  if (!instance) {
    instance = createDOMPurify(window as unknown as WindowLike);
    purifyByWindow.set(window, instance);
  }
  return instance.isSupported ? instance : null;
}

function fallbackSanitizeSvg(raw: string): string {
  const match = raw.match(/<svg\b[\s\S]*<\/svg>|<svg\b[^>]*\/>/i);
  if (!match) {
    return '';
  }
  return match[0]
    .replace(/<(script|foreignObject|iframe|object|embed)\b[\s\S]*?<\/\1>/gi, '')
    .replace(/<(script|foreignObject|iframe|object|embed|img|set|animate)\b[^>]*\/?>/gi, '')
    .replace(/\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '')
    .replace(
      /\s+(?:xlink:)?href\s*=\s*(?:"\s*(?:javascript|vbscript|data):[^"]*"|'\s*(?:javascript|vbscript|data):[^']*'|(?:\s*(?:javascript|vbscript|data):[^\s>]+))/gi,
      ''
    );
}

export function sanitizeMermaidSvg(svg: string): string {
  if (!svg || !/<svg[\s>]/i.test(svg)) {
    return '';
  }
  const purify = getDOMPurify();
  if (!purify) {
    return fallbackSanitizeSvg(svg);
  }
  return purify.sanitize(svg, SVG_SANITIZE_CONFIG);
}

export function MermaidDiagramPreview({ svg, compact, onExpand }: MermaidDiagramPreviewProps) {
  const sanitizedSvg = useMemo(() => sanitizeMermaidSvg(svg), [svg]);

  const expandFromInteraction = (event: React.SyntheticEvent) => {
    event.preventDefault();
    event.stopPropagation();
    onExpand();
  };

  const handlePreviewKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Enter' || event.key === ' ') {
      expandFromInteraction(event);
    }
  };

  return (
    <div className="group/mermaid relative overflow-x-auto rounded-md border border-border bg-background">
      <Tooltip>
        <TooltipTrigger
          render={
            <Button
              type="button"
              variant="secondary"
              size="icon-xs"
              aria-label="Expand Mermaid diagram"
              className="absolute top-1 right-1 z-10 opacity-0 shadow-sm ring-1 ring-border/80 transition-opacity group-hover/mermaid:opacity-100 focus-visible:opacity-100"
              onClick={expandFromInteraction}
            >
              <Expand className="size-3" />
            </Button>
          }
        />
        <TooltipContent side="left" align="end">
          Expand diagram
        </TooltipContent>
      </Tooltip>
      <div
        role="button"
        tabIndex={0}
        aria-label="Expand Mermaid diagram preview"
        className={cn(
          'min-w-fit cursor-zoom-in p-2 text-foreground [&_svg]:block [&_svg]:h-auto [&_svg]:max-w-full',
          compact && 'p-1.5'
        )}
        onClick={expandFromInteraction}
        onKeyDown={handlePreviewKeyDown}
        dangerouslySetInnerHTML={{ __html: sanitizedSvg }}
      />
    </div>
  );
}
