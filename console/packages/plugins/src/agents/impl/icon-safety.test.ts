import { describe, expect, it } from 'vitest';
import { pluginRegistry } from '../registry';

// AgentIcon renders `svg` icons inline so `currentColor` follows the theme.
// That is only safe while every icon is static artwork shipped with the app.
const UNSAFE_SVG: ReadonlyArray<[string, RegExp]> = [
  ['a <script> element', /<script\b/i],
  ['an event handler attribute', /\son[a-z]+\s*=/i],
  ['a javascript: URL', /javascript:/i],
  ['a <foreignObject> element', /<foreignObject\b/i],
  ['an embedded document', /<(iframe|embed|object)\b/i],
  ['a reference outside the icon', /\b(?:xlink:)?href\s*=\s*["'](?!#)/i],
  ['an external url()', /url\(\s*["']?(?!#)/i],
];

const variantsOf = () =>
  pluginRegistry
    .getAll()
    .flatMap((plugin) =>
      plugin.assets.icon.variants.flatMap((variant) =>
        [variant.light, variant.dark]
          .filter((art): art is string => art !== undefined)
          .map((art) => ({ id: plugin.metadata.id, kind: plugin.assets.icon.kind, art }))
      )
    );

describe('plugin icons', () => {
  it('finds the registered icons', () => {
    expect(variantsOf().length).toBeGreaterThan(0);
  });

  it('svg icons are a single static <svg> element', () => {
    for (const { id, kind, art } of variantsOf()) {
      if (kind !== 'svg') continue;
      expect(art.trim(), `${id} icon must start with <svg`).toMatch(/^<svg[\s>]/);
      expect(art.trim(), `${id} icon must end with </svg>`).toMatch(/<\/svg>$/);
      for (const [what, pattern] of UNSAFE_SVG) {
        expect(art, `${id} icon contains ${what}`).not.toMatch(pattern);
      }
    }
  });

  it('image icons are data:image URIs', () => {
    for (const { id, kind, art } of variantsOf()) {
      if (kind !== 'image') continue;
      expect(art, `${id} image icon must be a data:image URI`).toMatch(/^data:image\//);
    }
  });
});
