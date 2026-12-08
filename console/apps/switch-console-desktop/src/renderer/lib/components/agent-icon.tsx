import DOMPurify from 'dompurify';
import { cn } from '@renderer/utils/utils';
import { useTheme } from '../hooks/useTheme';
import { useAgentIcon } from '../stores/use-agents';
import { pickIconVariant } from './agent-icon-variant';

interface AgentIconProps {
  id: string;
  /** Icon size in pixels. Default: 16. */
  size?: number;
  /** Applied to the outer wrapper span — use for positioning, rounding, overflow, etc. */
  className?: string;
  grayscale?: boolean;
}

const DOMPURIFY_SVG_OPTIONS = {
  USE_PROFILES: { svg: true, svgFilters: true },
  FORBID_TAGS: [
    'script',
    'style',
    'iframe',
    'object',
    'embed',
    'foreignObject',
    'a',
    'image',
    'feImage',
    'use',
    'animate',
    'set',
    'animateMotion',
    'animateTransform',
  ],
  FORBID_ATTR: ['href', 'xlink:href'],
};

const ALLOWED_SVG_TAGS = new Map(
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
    'defs',
    'linearGradient',
    'radialGradient',
    'stop',
    'clipPath',
    'mask',
    'pattern',
    'symbol',
    'title',
    'desc',
    'filter',
    'feBlend',
    'feColorMatrix',
    'feComponentTransfer',
    'feComposite',
    'feConvolveMatrix',
    'feDiffuseLighting',
    'feDisplacementMap',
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
  ].map((tag) => [tag.toLowerCase(), tag])
);

const ALLOWED_SVG_ATTRS = new Map(
  [
    'xmlns',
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
    'transform',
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
    'maskUnits',
    'maskContentUnits',
    'patternUnits',
    'patternContentUnits',
    'patternTransform',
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
    'id',
    'class',
    'style',
    'role',
    'aria-hidden',
    'aria-label',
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
  'style',
  'foreignobject',
  'iframe',
  'object',
  'embed',
  'noscript',
  'textarea',
  'template',
  'audio',
  'video',
]);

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

function isSafeSvgAttrValue(rawValue: string): boolean {
  const decoded = decodeNumericEntities(rawValue);
  return (
    isSafeCssOrAttrCandidate(decoded) &&
    isSafeCssOrAttrCandidate(stripQuotedCssComments(decoded)) &&
    isSafeCssOrAttrCandidate(stripCssComments(decoded))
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

function sanitizeWithDOMPurify(raw: string): string {
  if (typeof DOMPurify.sanitize === 'function') {
    return DOMPurify.sanitize(raw, DOMPURIFY_SVG_OPTIONS);
  }
  if (typeof window !== 'undefined' && window?.document && typeof DOMPurify === 'function') {
    const purify = (DOMPurify as unknown as (win: Window & typeof globalThis) => typeof DOMPurify)(
      window
    );
    if (typeof purify.sanitize === 'function') {
      return purify.sanitize(raw, DOMPURIFY_SVG_OPTIONS);
    }
  }
  return raw;
}

export function sanitizeAgentIconSvg(raw: string): string {
  if (typeof raw !== 'string') return '';
  const purified = sanitizeWithDOMPurify(raw)
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/<\?[\s\S]*?\?>/g, '')
    .replace(/<!DOCTYPE[\s\S]*?>/gi, '')
    .replace(/<!\[CDATA\[[\s\S]*?\]\]>/g, '')
    .replace(
      /<(script|style|foreignobject|iframe|object|embed|noscript|textarea|template|audio|video)\b[\s\S]*?<\/\1\s*>/gi,
      ''
    );

  const svgMatch = purified.match(/<svg\b[\s\S]*<\/svg\s*>/i);
  if (!svgMatch) return '';
  const cleaned = svgMatch[0];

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
        out.push(escapeHtml(text));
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

    const canonicalTag = ALLOWED_SVG_TAGS.get(lowerTag);
    if (!canonicalTag) continue;

    if (svgDepth === 0 && (lowerTag !== 'svg' || closingSlash)) {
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
      const canonicalAttr = ALLOWED_SVG_ATTRS.get(lowerAttr);
      if (!canonicalAttr) continue;
      if (!isSafeSvgAttrValue(attrVal)) continue;
      attrs.push(` ${canonicalAttr}="${escapeHtml(attrVal)}"`);
    }

    const isSelfClosing = Boolean(selfClosingSlash);
    if (lowerTag === 'svg' && !isSelfClosing) {
      svgDepth++;
    }
    out.push(`<${canonicalTag}${attrs.join('')}${isSelfClosing ? '/>' : '>'}`);
    if (svgDepth === 0) break;
  }

  if (skipDepth !== 0 || svgDepth !== 0) return '';
  const result = out.join('').trim();
  return /^<svg\b[\s\S]*(?:<\/svg>|\/>)$/.test(result) ? result : '';
}

export function isSafeIconImageSrc(src: string): boolean {
  if (typeof src !== 'string') return false;
  const normalized = decodeNumericEntities(src)
    .replace(/[\u0000-\u0020]+/g, '')
    .toLowerCase();
  if (!normalized) return false;
  if (
    normalized.startsWith('javascript:') ||
    normalized.startsWith('vbscript:') ||
    normalized.startsWith('file:')
  ) {
    return false;
  }
  if (normalized.startsWith('data:')) {
    return /^data:image\//i.test(normalized);
  }
  return true;
}

export function AgentIcon({ id, size = 16, className, grayscale }: AgentIconProps) {
  const { effectiveTheme } = useTheme();
  const mode = effectiveTheme === 'emdark' ? 'dark' : 'light';
  const icon = useAgentIcon(id);

  if (!icon) return null;

  const variant = pickIconVariant(icon.variants, size);
  if (!variant) return null;

  const shouldInvert = mode === 'dark' && icon.invertInDark;
  const content = mode === 'dark' && variant.dark ? variant.dark : variant.light;

  const wrapperClass = cn(
    'inline-flex shrink-0 items-center justify-center',
    grayscale && 'grayscale',
    shouldInvert && 'invert',
    className
  );

  if (icon.kind === 'image') {
    if (!isSafeIconImageSrc(content)) return null;
    return (
      <span className={wrapperClass} style={{ width: size, height: size }}>
        <img src={content} alt={icon.alt ?? id} width={size} height={size} />
      </span>
    );
  }

  const sanitizedSvg = sanitizeAgentIconSvg(content);
  if (!sanitizedSvg) return null;

  return (
    <span
      className={wrapperClass}
      style={{ width: size, height: size }}
      dangerouslySetInnerHTML={{ __html: sanitizedSvg }}
    />
  );
}
