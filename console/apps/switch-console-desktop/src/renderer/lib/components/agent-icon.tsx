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

function toImageSrc(content: string, kind: string): string | null {
  const trimmed = content.trim();
  if (
    !trimmed ||
    /^(javascript|vbscript):/i.test(trimmed) ||
    /^data:text\/(html|javascript)/i.test(trimmed)
  ) {
    return null;
  }
  if (kind === 'image' || /^(data:image\/|https?:\/\/|blob:|\/)/i.test(trimmed)) {
    return trimmed;
  }
  let svg = trimmed;
  if (!/<svg[^>]*\sxmlns=/i.test(svg)) {
    svg = svg.replace(/<svg(?=[\s>])/i, '<svg xmlns="http://www.w3.org/2000/svg"');
  }
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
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
  if (typeof content !== 'string' || !content) return null;

  const src = toImageSrc(content, icon.kind);
  if (!src) return null;

  const wrapperClass = cn(
    'inline-flex shrink-0 items-center justify-center',
    grayscale && 'grayscale',
    shouldInvert && 'invert',
    className
  );

  return (
    <span className={wrapperClass} style={{ width: size, height: size }}>
      <img src={src} alt={icon.alt ?? id} width={size} height={size} />
    </span>
  );
}
