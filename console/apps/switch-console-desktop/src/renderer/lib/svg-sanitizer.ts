export function decodeNumericEntities(value: string): string {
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

export function stripCssComments(value: string): string {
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

export function isSafeSvgAttrValue(rawValue: string): boolean {
  const decoded = decodeNumericEntities(rawValue);
  return (
    isSafeCssOrAttrCandidate(decoded) &&
    isSafeCssOrAttrCandidate(stripQuotedCssComments(decoded)) &&
    isSafeCssOrAttrCandidate(stripCssComments(decoded))
  );
}
