import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@switch-console/chat-ui/primitives/tooltip';
import DOMPurify from 'dompurify';
import { Expand } from 'lucide-react';
import React, { useMemo } from 'react';
import { cn } from '@renderer/utils/utils';

interface MermaidDiagramPreviewProps {
  svg: string;
  compact?: boolean;
  onExpand: () => void;
}

const DOMPURIFY_MERMAID_SVG_OPTIONS = {
  USE_PROFILES: { svg: true, svgFilters: true, html: true },
  ADD_TAGS: ['foreignobject', 'use'],
  ADD_ATTR: ['dominant-baseline', 'target', 'rel'],
  HTML_INTEGRATION_POINTS: { foreignobject: true },
  FORBID_TAGS: [
    'script',
    'iframe',
    'frame',
    'frameset',
    'object',
    'embed',
    'applet',
    'image',
    'feImage',
    'img',
    'animate',
    'animateColor',
    'animateMotion',
    'animateTransform',
    'set',
    'mpath',
    'discard',
    'audio',
    'video',
    'source',
    'track',
    'form',
    'input',
    'button',
    'select',
    'textarea',
    'option',
    'template',
    'noscript',
    'noembed',
    'noframes',
    'plaintext',
    'xmp',
    'base',
    'link',
    'meta',
  ],
};

const ALLOWED_MERMAID_TAGS = new Map(
  [
    'svg',
    'g',
    'path',
    'rect',
    'circle',
    'ellipse',
    'line',
    'polyline',
    'polygon',
    'text',
    'tspan',
    'textPath',
    'defs',
    'marker',
    'symbol',
    'use',
    'clipPath',
    'mask',
    'pattern',
    'linearGradient',
    'radialGradient',
    'stop',
    'filter',
    'feBlend',
    'feColorMatrix',
    'feComponentTransfer',
    'feComposite',
    'feConvolveMatrix',
    'feDiffuseLighting',
    'feDisplacementMap',
    'feDistantLight',
    'feDropShadow',
    'feFlood',
    'feFuncA',
    'feFuncB',
    'feFuncG',
    'feFuncR',
    'feGaussianBlur',
    'feMerge',
    'feMergeNode',
    'feMorphology',
    'feOffset',
    'fePointLight',
    'feSpecularLighting',
    'feSpotLight',
    'feTile',
    'feTurbulence',
    'title',
    'desc',
    'switch',
    'view',
    'a',
    'foreignObject',
    'div',
    'span',
    'p',
    'br',
    'hr',
    'b',
    'i',
    'strong',
    'em',
    'u',
    's',
    'sub',
    'sup',
    'small',
    'code',
    'pre',
    'ul',
    'ol',
    'li',
    'table',
    'thead',
    'tbody',
    'tr',
    'th',
    'td',
    'blockquote',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'xhtml:div',
    'xhtml:span',
    'xhtml:p',
    'xhtml:br',
  ].map((tag) => [tag.toLowerCase(), tag])
);

const ALLOWED_MERMAID_ATTRS = new Map(
  [
    'xmlns',
    'xmlns:xlink',
    'xml:space',
    'xml:lang',
    'xml:id',
    'xlink:title',
    'version',
    'viewBox',
    'width',
    'height',
    'x',
    'y',
    'x1',
    'y1',
    'x2',
    'y2',
    'cx',
    'cy',
    'r',
    'rx',
    'ry',
    'fx',
    'fy',
    'd',
    'points',
    'pathLength',
    'fill',
    'fill-opacity',
    'fill-rule',
    'stroke',
    'stroke-width',
    'stroke-linecap',
    'stroke-linejoin',
    'stroke-miterlimit',
    'stroke-dasharray',
    'stroke-dashoffset',
    'stroke-opacity',
    'opacity',
    'color',
    'color-interpolation',
    'color-interpolation-filters',
    'color-rendering',
    'image-rendering',
    'transform',
    'transform-origin',
    'gradientUnits',
    'gradientTransform',
    'spreadMethod',
    'offset',
    'stop-color',
    'stop-opacity',
    'clip-path',
    'clip-rule',
    'clipPathUnits',
    'mask',
    'mask-type',
    'maskUnits',
    'maskContentUnits',
    'patternUnits',
    'patternContentUnits',
    'patternTransform',
    'marker-start',
    'marker-mid',
    'marker-end',
    'markerWidth',
    'markerHeight',
    'markerUnits',
    'refX',
    'refY',
    'orient',
    'filter',
    'filterUnits',
    'primitiveUnits',
    'in',
    'in2',
    'result',
    'mode',
    'type',
    'values',
    'operator',
    'k1',
    'k2',
    'k3',
    'k4',
    'stdDeviation',
    'dx',
    'dy',
    'flood-color',
    'flood-opacity',
    'lighting-color',
    'surfaceScale',
    'diffuseConstant',
    'specularConstant',
    'specularExponent',
    'kernelMatrix',
    'divisor',
    'bias',
    'targetX',
    'targetY',
    'edgeMode',
    'preserveAlpha',
    'baseFrequency',
    'numOctaves',
    'seed',
    'stitchTiles',
    'scale',
    'xChannelSelector',
    'yChannelSelector',
    'slope',
    'intercept',
    'amplitude',
    'exponent',
    'tableValues',
    'azimuth',
    'elevation',
    'font-family',
    'font-size',
    'font-size-adjust',
    'font-stretch',
    'font-style',
    'font-variant',
    'font-weight',
    'text-anchor',
    'text-decoration',
    'text-rendering',
    'dominant-baseline',
    'alignment-baseline',
    'baseline-shift',
    'letter-spacing',
    'word-spacing',
    'writing-mode',
    'direction',
    'unicode-bidi',
    'textLength',
    'lengthAdjust',
    'startOffset',
    'paint-order',
    'pointer-events',
    'cursor',
    'id',
    'class',
    'style',
    'role',
    'tabindex',
    'target',
    'rel',
    'title',
    'lang',
    'dir',
    'colspan',
    'rowspan',
    'focusable',
    'preserveAspectRatio',
    'shape-rendering',
    'vector-effect',
    'overflow',
    'display',
    'visibility',
  ].map((attr) => [attr.toLowerCase(), attr])
);

const DANGEROUS_BLOCK_TAGS = new Set([
  'script',
  'iframe',
  'frame',
  'frameset',
  'object',
  'embed',
  'applet',
  'image',
  'feimage',
  'img',
  'animate',
  'animatecolor',
  'animatemotion',
  'animatetransform',
  'set',
  'mpath',
  'discard',
  'audio',
  'video',
  'source',
  'track',
  'form',
  'input',
  'button',
  'select',
  'textarea',
  'option',
  'template',
  'noscript',
  'noembed',
  'noframes',
  'plaintext',
  'xmp',
  'base',
  'link',
  'meta',
]);

const FRAGMENT_HREF_TAGS = new Set([
  'use',
  'lineargradient',
  'radialgradient',
  'pattern',
  'filter',
  'textpath',
]);

const VOID_HTML_TAGS = new Set(['br', 'hr', 'xhtml:br']);

function decodeNumericEntities(value: string): string {
  return value
    .replace(/&#x([0-9a-fA-F]+);?/g, (_, hex: string) => {
      const code = Number.parseInt(hex, 16);
      return Number.isFinite(code) && code >= 0 && code <= 0x10ffff
        ? String.fromCodePoint(code)
        : '';
    })
    .replace(/&#([0-9]+);?/g, (_, dec: string) => {
      const code = Number.parseInt(dec, 10);
      return Number.isFinite(code) && code >= 0 && code <= 0x10ffff
        ? String.fromCodePoint(code)
        : '';
    })
    .replace(/&colon;/gi, ':')
    .replace(/&tab;/gi, '\t')
    .replace(/&newline;/gi, '\n')
    .replace(/&quot;/gi, '"')
    .replace(/&apos;/gi, "'")
    .replace(/&bsol;/gi, '\\')
    .replace(/&sol;/gi, '/')
    .replace(/&lpar;/gi, '(')
    .replace(/&rpar;/gi, ')')
    .replace(/&commat;/gi, '@');
}

function decodeCssEscapes(value: string): string {
  return value.replace(
    /\\(?:([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?|(\r\n|[\r\n\f])|([\s\S]))/g,
    (_, hex: string | undefined, nl: string | undefined, ch: string | undefined) => {
      if (hex !== undefined) {
        const code = Number.parseInt(hex, 16);
        return Number.isFinite(code) &&
          code > 0 &&
          code <= 0x10ffff &&
          (code < 0xd800 || code > 0xdfff)
          ? String.fromCodePoint(code)
          : '';
      }
      if (nl !== undefined) {
        return '';
      }
      return ch ?? '';
    }
  );
}

function stripCssComments(value: string): string {
  let current = value;
  let next = current.replace(/\/\*[\s\S]*?(?:\*\/|$)/g, '');
  while (next !== current) {
    current = next;
    next = current.replace(/\/\*[\s\S]*?(?:\*\/|$)/g, '');
  }
  return next;
}

function stripQuotedCssComments(value: string): string {
  let current = value;
  const pattern = /("(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*')|\/\*[\s\S]*?(?:\*\/|$)/g;
  let next = current.replace(pattern, (_, quoted: string | undefined) => quoted ?? '');
  while (next !== current) {
    current = next;
    next = current.replace(pattern, (_, quoted: string | undefined) => quoted ?? '');
  }
  return next;
}

function isSafeCssOrAttrCandidate(candidate: string): boolean {
  const cssDecoded = decodeCssEscapes(candidate);
  const normalized = cssDecoded.replace(/[\u0000-\u0020\u007f]+/g, '').toLowerCase();
  if (
    normalized.includes('javascript:') ||
    normalized.includes('vbscript:') ||
    normalized.includes('data:') ||
    normalized.includes('expression(') ||
    normalized.includes('-moz-binding') ||
    normalized.includes('behavior:') ||
    normalized.includes('@import') ||
    normalized.includes('image-set(')
  ) {
    return false;
  }
  const normalizedUrlCount = normalized.split('url(').length - 1;
  if (normalizedUrlCount > 0) {
    const urlMatches = candidate.match(/url\s*\(([^)]*)\)/gi);
    if (!urlMatches || urlMatches.length !== normalizedUrlCount) {
      return false;
    }
    for (const match of urlMatches) {
      if (
        !/^url\(\s*(?:#[a-zA-Z0-9_.:-]+|'#[a-zA-Z0-9_.:-]+'|"#[a-zA-Z0-9_.:-]+")\s*\)$/i.test(
          match.trim()
        )
      ) {
        return false;
      }
    }
  }
  return true;
}

const NAMED_HTML_ENTITIES: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: '\u00a0',
};

// Serialized markup arrives entity-encoded; decoding in one pass before
// escapeHtml keeps the output identical however many times it is sanitized.
function decodeHtmlEntities(value: string): string {
  return value.replace(
    /&(?:#x([0-9a-fA-F]+)|#([0-9]+)|([a-zA-Z]+));/g,
    (entity, hex: string | undefined, dec: string | undefined, name: string | undefined) => {
      if (name !== undefined) return NAMED_HTML_ENTITIES[name] ?? entity;
      const code = Number.parseInt(hex ?? dec ?? '', hex !== undefined ? 16 : 10);
      return Number.isFinite(code) && code > 0 && code <= 0x10ffff
        ? String.fromCodePoint(code)
        : entity;
    }
  );
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function isSafeSvgAttrValue(rawValue: string): boolean {
  const decoded = decodeNumericEntities(rawValue);
  return (
    isSafeCssOrAttrCandidate(decoded) &&
    isSafeCssOrAttrCandidate(stripQuotedCssComments(decoded)) &&
    isSafeCssOrAttrCandidate(stripCssComments(decoded))
  );
}

function isSafeMermaidLinkHref(rawValue: string): boolean {
  const trimmed = decodeNumericEntities(rawValue)
    .replace(/[\u0000-\u0020]+/g, '')
    .trim();
  if (!trimmed) return false;
  if (/^#[a-zA-Z0-9_.:-]+$/.test(trimmed)) return true;
  return /^(?:https?:\/\/|mailto:)/i.test(trimmed);
}

function isSafeFragmentHref(rawValue: string): boolean {
  const trimmed = decodeNumericEntities(rawValue).trim();
  return /^#[a-zA-Z0-9_.:-]+$/.test(trimmed);
}

function isSafeSvgStyleContent(css: string): boolean {
  const withoutComments = stripCssComments(css);
  const decoded = decodeNumericEntities(withoutComments);
  if (decoded.includes('<') || decoded.includes('/*') || decoded.includes('*/')) return false;
  return isSafeSvgAttrValue(decoded);
}

function sanitizeWithDOMPurify(raw: string): string {
  if (typeof DOMPurify.sanitize === 'function') {
    return DOMPurify.sanitize(raw, DOMPURIFY_MERMAID_SVG_OPTIONS);
  }
  if (typeof window !== 'undefined' && window?.document && typeof DOMPurify === 'function') {
    const purify = (DOMPurify as unknown as (win: Window & typeof globalThis) => typeof DOMPurify)(
      window
    );
    if (typeof purify.sanitize === 'function') {
      return purify.sanitize(raw, DOMPURIFY_MERMAID_SVG_OPTIONS);
    }
  }
  return raw;
}

export function sanitizeMermaidSvg(raw: string): string {
  if (typeof raw !== 'string' || !raw.trim()) return '';
  const purified = sanitizeWithDOMPurify(raw)
    .replace(/\u0000/g, '')
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/<\?[\s\S]*?\?>/g, '')
    .replace(/<!DOCTYPE[\s\S]*?>/gi, '')
    .replace(/<!\[CDATA\[[\s\S]*?\]\]>/g, '')
    .replace(
      /<(script|iframe|frame|frameset|object|embed|applet|image|feimage|img|animate|animatecolor|animatemotion|animatetransform|set|mpath|discard|audio|video|source|track|form|input|button|select|textarea|option|template|noscript|noembed|noframes|plaintext|xmp|base|link|meta)\b[\s\S]*?<\/\1\s*>/gi,
      ''
    )
    .replace(
      /<(script|iframe|frame|frameset|object|embed|applet|image|feimage|img|animate|animatecolor|animatemotion|animatetransform|set|mpath|discard|audio|video|source|track|form|input|button|select|textarea|option|template|noscript|noembed|noframes|plaintext|xmp|base|link|meta)\b[^<>]*\/?>/gi,
      ''
    );

  const svgMatch = purified.match(/<svg\b[\s\S]*<\/svg\s*>|<svg\b[^<>]*\/>/i);
  if (!svgMatch) return '';

  const styleBlocks: string[] = [];
  const cleaned = svgMatch[0].replace(
    /<style\b[^>]*>([\s\S]*?)<\/style\s*>/gi,
    (_, cssContent: string) => {
      if (!isSafeSvgStyleContent(cssContent)) return '';
      const sanitizedCss = stripCssComments(cssContent);
      const index = styleBlocks.push(`<style>${sanitizedCss}</style>`) - 1;
      return `\u0000STYLE_${index}\u0000`;
    }
  );

  const out: string[] = [];
  let skipDepth = 0;
  let svgDepth = 0;
  let lastIndex = 0;
  const tagRegex = /<(\/?)([a-zA-Z][a-zA-Z0-9:-]*)((?:[^<>"']|"[^"]*"|'[^']*')*?)(\/?)>/g;
  let match: RegExpExecArray | null;

  while ((match = tagRegex.exec(cleaned)) !== null) {
    if (match.index > lastIndex) {
      const text = cleaned.slice(lastIndex, match.index);
      if (text.includes('<') || text.includes('>')) {
        return '';
      }
      if (skipDepth === 0 && svgDepth > 0) {
        out.push(escapeHtml(decodeHtmlEntities(text)));
      }
    }
    lastIndex = tagRegex.lastIndex;

    const [, closingSlash, rawTagName, rawAttrs, selfClosingSlash] = match;
    const lowerTag = rawTagName.toLowerCase();

    if (DANGEROUS_BLOCK_TAGS.has(lowerTag)) {
      if (!closingSlash && !selfClosingSlash) {
        skipDepth++;
      } else if (closingSlash && skipDepth > 0) {
        skipDepth--;
      }
      continue;
    }

    if (skipDepth > 0) continue;

    const canonicalTag = ALLOWED_MERMAID_TAGS.get(lowerTag);
    if (!canonicalTag) continue;

    if (svgDepth === 0 && (lowerTag !== 'svg' || closingSlash)) {
      continue;
    }

    if (VOID_HTML_TAGS.has(lowerTag)) {
      if (!closingSlash) {
        out.push(`<${canonicalTag}/>`);
      }
      continue;
    }

    if (closingSlash) {
      if (lowerTag === 'svg') {
        svgDepth--;
      }
      out.push(`</${canonicalTag}>`);
      if (svgDepth === 0) break;
      continue;
    }

    const attrs: string[] = [];
    const attrRegex = /([a-zA-Z_:][a-zA-Z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/g;
    let attrMatch: RegExpExecArray | null;
    while ((attrMatch = attrRegex.exec(rawAttrs)) !== null) {
      const rawAttrName = attrMatch[1];
      const attrVal = attrMatch[2] ?? attrMatch[3] ?? attrMatch[4] ?? '';
      const lowerAttr = rawAttrName.toLowerCase();
      if (lowerAttr.startsWith('on')) continue;

      if (lowerAttr === 'href' || lowerAttr === 'xlink:href') {
        if (lowerTag === 'a' && isSafeMermaidLinkHref(attrVal)) {
          attrs.push(` ${lowerAttr}="${escapeHtml(decodeHtmlEntities(attrVal.trim()))}"`);
        } else if (FRAGMENT_HREF_TAGS.has(lowerTag) && isSafeFragmentHref(attrVal)) {
          attrs.push(` ${lowerAttr}="${escapeHtml(decodeHtmlEntities(attrVal.trim()))}"`);
        }
        continue;
      }

      const canonicalAttr =
        ALLOWED_MERMAID_ATTRS.get(lowerAttr) ??
        (/^(?:data-[a-z0-9_.:-]+|aria-[a-z0-9_-]+)$/.test(lowerAttr) ? lowerAttr : undefined);
      if (!canonicalAttr) continue;
      if (!isSafeSvgAttrValue(attrVal)) continue;
      attrs.push(` ${canonicalAttr}="${escapeHtml(decodeHtmlEntities(attrVal))}"`);
    }

    const isSelfClosing = Boolean(selfClosingSlash);
    if (lowerTag === 'svg' && !isSelfClosing) {
      svgDepth++;
    }
    out.push(`<${canonicalTag}${attrs.join('')}${isSelfClosing ? '/>' : '>'}`);
    if (svgDepth === 0) break;
  }

  if (skipDepth !== 0 || svgDepth !== 0) return '';
  const result = out
    .join('')
    .replace(/\u0000STYLE_(\d+)\u0000/g, (_, idx: string) => styleBlocks[Number(idx)] ?? '')
    .trim();
  return /^<svg\b[\s\S]*(?:<\/svg>|\/>)$/.test(result) ? result : '';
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
