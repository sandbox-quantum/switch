import createDOMPurify, {
  type Config as DOMPurifyConfig,
  type DOMPurify as DOMPurifyInstance,
  type WindowLike,
} from 'dompurify';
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

const FORBIDDEN_SVG_TAGS = [
  'foreignObject',
  'script',
  'iframe',
  'object',
  'embed',
  'image',
  'img',
  'audio',
  'video',
  'canvas',
  'a',
  'use',
  'animate',
  'set',
  'animateTransform',
  'animateMotion',
  'feImage',
  'style',
];

const SVG_SANITIZE_CONFIG: DOMPurifyConfig = {
  USE_PROFILES: { svg: true, svgFilters: true },
  FORBID_TAGS: FORBIDDEN_SVG_TAGS,
  ADD_FORBID_CONTENTS: ['foreignObject', 'script', 'iframe', 'object', 'embed', 'style'],
  FORBID_ATTR: ['href', 'xlink:href'],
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
  const trimmed = raw.trim();
  const match = trimmed.match(/^<svg\b[\s\S]*<\/svg>$|^<svg\b[^>]*\/>$/i);
  if (!match) {
    return '';
  }
  return match[0]
    .replace(/<(script|foreignObject|iframe|object|embed|style|a)\b[\s\S]*?<\/\1>/gi, '')
    .replace(
      /<\/?(script|foreignObject|iframe|object|embed|image|img|audio|video|canvas|a|use|animate|set|animateTransform|animateMotion|feImage|style)\b[^>]*\/?>/gi,
      ''
    )
    .replace(/\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '')
    .replace(/\s+(?:xlink:)?href\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '');
}

export function sanitizeAgentSvg(svg: string): string {
  if (!svg) {
    return '';
  }
  const trimmed = svg.trim();
  if (!/^<svg[\s>]/i.test(trimmed)) {
    return '';
  }
  const purify = getDOMPurify();
  const sanitized = purify
    ? purify.sanitize(trimmed, SVG_SANITIZE_CONFIG).trim()
    : fallbackSanitizeSvg(trimmed).trim();
  if (!/^<svg[\s>]/i.test(sanitized)) {
    return '';
  }
  return sanitized;
}

function isSafeImageSrc(src: string): boolean {
  const trimmed = src.trim();
  if (
    !trimmed ||
    trimmed.startsWith('<') ||
    /^(javascript|vbscript):/i.test(trimmed) ||
    (/^data:/i.test(trimmed) && !/^data:image\//i.test(trimmed))
  ) {
    return false;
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
    if (!isSafeImageSrc(content)) return null;
    return (
      <span className={wrapperClass} style={{ width: size, height: size }}>
        <img src={content.trim()} alt={icon.alt ?? id} width={size} height={size} />
      </span>
    );
  }

  const sanitizedSvg = sanitizeAgentSvg(content);
  if (!sanitizedSvg) return null;

  return (
    <span
      className={wrapperClass}
      style={{ width: size, height: size }}
      // eslint-disable-next-line react/no-danger
      dangerouslySetInnerHTML={{ __html: sanitizedSvg }}
    />
  );
}
