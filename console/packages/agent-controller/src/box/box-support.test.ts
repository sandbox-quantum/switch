import { PROVIDER_RUNTIMES } from '@switch-console/agent-providers';
import {
  BROWSER_SIGN_IN_PROVIDERS,
  KEPT_LOGIN_FILES,
} from '@switch-console/plugins/browser-sign-in';
import { describe, expect, it } from 'vitest';

/**
 * What a runtime says Switch can do for a provider (`browserSignIn`, `box`),
 * held to the code that does it, which lives beside the controller rather
 * than in the runtime.
 */
describe("each runtime's sign-ins", () => {
  it('a browser sign-in is offered where browser-sign-in.ts can run it, and only there', () => {
    expect(
      PROVIDER_RUNTIMES.filter((runtime) => runtime.browserSignIn !== null)
        .map((runtime) => runtime.id)
        .sort()
    ).toEqual([...BROWSER_SIGN_IN_PROVIDERS].sort());
  });

  it('a box keeps a login where KEPT_LOGIN_FILES names its files, and only there', () => {
    expect(
      PROVIDER_RUNTIMES.filter((runtime) => runtime.box?.login === 'kept')
        .map((runtime) => runtime.id)
        .sort()
    ).toEqual(Object.keys(KEPT_LOGIN_FILES).sort());
  });
});
