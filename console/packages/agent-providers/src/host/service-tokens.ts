import type { Redactions } from './redaction';
import {
  endsServiceUse,
  type IssuedServiceToken,
  type issueServiceToken,
  type readServiceGrants,
  type ServiceEndpoint,
  type ServiceRefusal,
  type ServiceTokenAnswer,
  type WithheldPermission,
} from './service-access';
import { redactServiceToken } from './service-credential';

/** A token is asked for again this long before it must be (`useUntil`). */
export const REFRESH_BEFORE_MS = 5 * 60_000;
/** After a rejected token is replaced, another rejection is not acted on for this long. */
export const REJECTION_WINDOW_MS = 60_000;
/**
 * After a token made without a permission is replaced on the service saying
 * it cannot do something, another such report is not acted on for this long:
 * as long as Switch keeps what an installation accepted.
 */
export const INSUFFICIENT_WINDOW_MS = 5 * 60_000;
/** Left on a cached token for it to be handed out while Switch cannot issue another. */
const STILL_USABLE_MS = 60_000;
/** A cached token's grant is read again at most this often, when the token is asked for. */
export const GRANT_CHECK_MS = 30_000;

/**
 * The service tokens of one agent's sessions on this machine: one per
 * service, shared by the sessions, asked for on first use and again five
 * minutes before Switch said to stop using it (`useUntil`: its expiry, or an
 * hour after it was issued if that is sooner). Every token, and each secret
 * field of a key, is added to `redactions` as it arrives.
 *
 * A session's helper reports a token the service refused (Git erasing it,
 * `gh` told 401): it is a token Switch revoked when the grant changed, and is
 * dropped so the next ask gets one under the grant as it is now, or Switch's
 * refusal. Only one such report a minute per service is acted on, so a token
 * the service keeps refusing does not turn into a token issued per command.
 *
 * A token can be made without a permission its grant asks for, where the
 * App or its installation does not have it yet (`withheld`). When a helper
 * reports the service said such a token cannot do something (`gh` told
 * "Resource not accessible by integration"), Switch is asked for another, and
 * it replaces the token only if it was made with different permissions:
 * otherwise, or if Switch can't issue one, the token that works is kept, so
 * the helper hands out the same one and says nothing. Only one such report
 * every five minutes per service is acted on; a token made with everything its
 * grant asks for is kept, since another would be no different.
 *
 * A widened grant revokes nothing, so its cached token would keep the old
 * reach until it expired. When a cached token is asked for, the agent's grants
 * are read again if they were not in the last half minute, and the token is
 * dropped once its grant has moved on or gone: the next one carries the grant
 * as it is now, or Switch's refusal.
 */
export class AgentServiceTokens {
  private readonly cached = new Map<string, IssuedServiceToken>();
  private readonly issuing = new Map<string, Promise<IssuedServiceToken | ServiceRefusal>>();
  private readonly replacedAt = new Map<string, number>();
  private readonly reissuedAt = new Map<string, number>();
  private readonly checkedAt = new Map<string, number>();
  private checking: Promise<Map<string, number | undefined>> | null = null;

  constructor(
    private readonly deps: {
      endpoint: ServiceEndpoint;
      redactions: Redactions;
      now: () => number;
      issue: typeof issueServiceToken;
      readGrants: typeof readServiceGrants;
    }
  ) {}

  async answer(
    service: string,
    rejected: string | null,
    insufficient: string | null
  ): Promise<ServiceTokenAnswer> {
    const now = this.deps.now();
    let cached = this.cached.get(service);
    const reissued = this.reissuedAt.get(service);
    if (
      insufficient !== null &&
      cached?.token === insufficient &&
      cached.withheld.length > 0 &&
      (reissued === undefined || now - reissued >= INSUFFICIENT_WINDOW_MS)
    ) {
      this.reissuedAt.set(service, now);
      return this.reissue(service, cached);
    }
    if (rejected !== null && cached?.token === rejected) {
      const replaced = this.replacedAt.get(service);
      if (replaced !== undefined && now - replaced < REJECTION_WINDOW_MS)
        return {
          kind: 'refused',
          code: 'token_rejected',
          message: `${service} refused this agent's token again within a minute of Switch issuing it, so no other is asked for until ${new Date(replaced + REJECTION_WINDOW_MS).toISOString()}. If it keeps happening, check the agent's ${service} grant in Switch.`,
          final: false,
        };
      this.replacedAt.set(service, now);
      this.cached.delete(service);
      cached = undefined;
    }
    if (cached && cached.useUntil - now > REFRESH_BEFORE_MS) {
      if (await this.grantStands(service, cached, now)) return tokenAnswer(cached);
      if (this.cached.get(service) === cached) this.cached.delete(service);
      cached = undefined;
    }

    let outcome: IssuedServiceToken | ServiceRefusal;
    try {
      outcome = await this.issue(service);
    } catch (error) {
      outcome = {
        code: 'unreachable',
        message: error instanceof Error ? error.message : String(error),
        retryable: true,
      };
    }
    if ('token' in outcome) return tokenAnswer(outcome);
    const final = endsServiceUse(outcome.code);
    if (final) this.cached.delete(service);
    else if (cached && cached.useUntil - this.deps.now() > STILL_USABLE_MS) {
      console.warn(
        `Switch could not renew this agent's ${service} token (${outcome.message}); handing out the current one, which is used until ${new Date(cached.useUntil).toISOString()}.`
      );
      return tokenAnswer(cached);
    }
    return { kind: 'refused', code: outcome.code, message: outcome.message, final };
  }

  /**
   * Another token in place of `current`, which the service said cannot do
   * something: the new one where it was made with different permissions or
   * under another grant, or `current` was rejected meanwhile; otherwise
   * `current`, which still works (while keeping the new one cached if
   * `current` needs renewing anyway).
   */
  private async reissue(service: string, current: IssuedServiceToken): Promise<ServiceTokenAnswer> {
    const replacedBefore = this.replacedAt.get(service);
    let outcome: IssuedServiceToken | ServiceRefusal;
    try {
      outcome = await this.issue(service);
    } catch (error) {
      outcome = {
        code: 'unreachable',
        message: error instanceof Error ? error.message : String(error),
        retryable: true,
      };
    }
    const currentStillCached = this.replacedAt.get(service) === replacedBefore;
    if ('token' in outcome) {
      if (
        !currentStillCached ||
        !sameWithheld(outcome.withheld, current.withheld) ||
        outcome.grantRevision !== current.grantRevision
      )
        return tokenAnswer(outcome);
      if (
        this.cached.get(service) === outcome &&
        current.useUntil - this.deps.now() > REFRESH_BEFORE_MS
      )
        this.cached.set(service, current);
      return tokenAnswer(current);
    }
    const final = endsServiceUse(outcome.code);
    if (final) this.cached.delete(service);
    else if (
      currentStillCached &&
      this.cached.get(service) === current &&
      current.useUntil - this.deps.now() > STILL_USABLE_MS
    ) {
      console.warn(
        `Switch could not issue another ${service} token (${outcome.message}); handing out the current one, which is used until ${new Date(current.useUntil).toISOString()}.`
      );
      return tokenAnswer(current);
    }
    return { kind: 'refused', code: outcome.code, message: outcome.message, final };
  }

  /**
   * Whether `token`'s grant is the one it was issued under, read from Switch
   * at most every `GRANT_CHECK_MS` per service. While the grants cannot be
   * read the token stands, with a warning, as it would until it expired.
   */
  private async grantStands(
    service: string,
    token: IssuedServiceToken,
    now: number
  ): Promise<boolean> {
    if (token.grantRevision === null) return true;
    const checked = this.checkedAt.get(service);
    if (checked !== undefined && now - checked < GRANT_CHECK_MS) return true;
    let revisions: Map<string, number | undefined>;
    try {
      revisions = await this.readRevisions();
    } catch (error) {
      console.warn(
        `Switch could not confirm this agent's ${service} grant (${error instanceof Error ? error.message : String(error)}); handing out the current token, which expires at ${new Date(token.expiresAt).toISOString()}.`
      );
      return true;
    }
    this.checkedAt.set(service, this.deps.now());
    return revisions.get(service) === token.grantRevision;
  }

  /** One read of the grants at a time; services asking meanwhile share it. */
  private readRevisions(): Promise<Map<string, number | undefined>> {
    this.checking ??= this.deps
      .readGrants(this.deps.endpoint)
      .then((grants) => new Map(grants.map((grant) => [grant.service, grant.revision])))
      .finally(() => {
        this.checking = null;
      });
    return this.checking;
  }

  /** One request to Switch per service at a time; sessions asking meanwhile share it. */
  private issue(service: string): Promise<IssuedServiceToken | ServiceRefusal> {
    const running = this.issuing.get(service);
    if (running) return running;
    const request = this.deps
      .issue(this.deps.endpoint, service)
      .then((outcome) => {
        if ('token' in outcome) {
          redactServiceToken(this.deps.redactions, outcome.token);
          this.cached.set(service, outcome);
          this.checkedAt.set(service, this.deps.now());
        }
        return outcome;
      })
      .finally(() => this.issuing.delete(service));
    this.issuing.set(service, request);
    return request;
  }
}

function sameWithheld(a: WithheldPermission[], b: WithheldPermission[]): boolean {
  const key = (list: WithheldPermission[]) =>
    JSON.stringify(
      list
        .map((entry) => [entry.permission, entry.given])
        .sort((x, y) => String(x[0]).localeCompare(String(y[0])))
    );
  return key(a) === key(b);
}

function tokenAnswer(token: IssuedServiceToken): ServiceTokenAnswer {
  return {
    kind: 'token',
    token: token.token,
    expiresAt: new Date(token.expiresAt).toISOString(),
    missing: token.missingRepositories,
  };
}
