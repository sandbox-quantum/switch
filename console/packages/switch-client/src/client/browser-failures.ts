import type { ChatFailure, FailureReader } from '../model/failures';
import { GatewayRequestError } from './browser-gateway';

/** Reads as a finished sentence rather than a status line or a stack-ish blob. */
function isSentence(text: string): boolean {
  return (
    text.length >= 12 &&
    text.length <= 300 &&
    !text.includes('\n') &&
    /^[A-Z]/.test(text) &&
    /[.!?]$/.test(text)
  );
}

const API_CODES: Record<string, ChatFailure['kind']> = {
  NOT_A_MEMBER: 'not-a-member',
  // A chat that is gone and one the person may not see answer alike.
  ROOM_NOT_FOUND: 'not-found',
  REQUEST_REUSED: 'request-reused',
  MESSAGE_REFUSED: 'refused',
  NOT_A_MANAGER: 'not-a-manager',
  AGENT_OWNER: 'agent-owner',
  CARD_PRESSER_NOT_ALLOWED: 'not-a-presser',
};

/**
 * How the stores read the failures of `browserGateway` (`GatewayRequestError`),
 * for `configureFailures`: a signed-out session, Switch unreachable, a coded
 * refusal, and whether a failed request may still have landed.
 */
export function browserFailures(
  warn: (message: string, context: Record<string, unknown>) => void
): FailureReader {
  const reader: FailureReader = {
    describe: (error, fallback) => {
      if (error instanceof GatewayRequestError) {
        if (error.kind === 'unauthorized')
          return { headline: 'Your session expired. Sign in again, then retry.', detail: null };
        if (error.kind === 'network')
          return {
            headline: 'Could not reach Switch. Check that you are online.',
            detail: error.message,
          };
        if (error.apiCode !== null || isSentence(error.message))
          return { headline: error.message, detail: null };
        return { headline: fallback, detail: `HTTP ${error.status}: ${error.message}` };
      }
      const raw = (error instanceof Error ? error.message : String(error)).trim();
      return { headline: fallback, detail: raw || null };
    },
    chatFailure: (error) => {
      if (error instanceof GatewayRequestError) {
        if (error.apiCode !== null)
          return {
            kind: API_CODES[error.apiCode] ?? 'other',
            message: error.message,
            uncertain: false,
          };
        // No answer, or a server error: the request may have landed.
        const uncertain = error.kind === 'network' || error.status >= 500;
        return {
          kind: 'other',
          message: reader.describe(error, 'Switch did not answer.').headline,
          uncertain,
        };
      }
      // An answer that did not match the contract arrived after the server acted.
      return {
        kind: 'other',
        message: reader.describe(error, 'The request failed.').headline,
        uncertain: true,
      };
    },
    serverTooOld: (error) =>
      error instanceof GatewayRequestError && error.status === 404 && error.apiCode === null,
    warn,
  };
  return reader;
}
