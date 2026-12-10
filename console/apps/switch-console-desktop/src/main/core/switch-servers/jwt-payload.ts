/**
 * The claims of a session cookie (a JWT), read without verifying it. Console
 * reads them only to decide when to renew a session and which workspace it has
 * selected; the server checks the signature on every call, so nothing read
 * here grants anything. Null for a token that is not a JWT, or whose payload is
 * not a JSON object.
 */
export function unverifiedJwtPayload(jwt: string): Record<string, unknown> | null {
  const parts = jwt.split('.');
  if (parts.length !== 3) return null;
  let payload: unknown;
  try {
    payload = JSON.parse(Buffer.from(parts[1]!, 'base64url').toString('utf8'));
  } catch {
    return null;
  }
  return typeof payload === 'object' && payload !== null && !Array.isArray(payload)
    ? (payload as Record<string, unknown>)
    : null;
}
