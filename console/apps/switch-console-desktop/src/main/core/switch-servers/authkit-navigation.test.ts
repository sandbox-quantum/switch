import { describe, expect, it } from 'vitest';
import { AuthKitNavigationPolicy, directProviderFor } from './authkit-navigation';

const SERVER = 'https://switch.example.com';
const START = `${SERVER}/gateway/auth/oidc/login?state=s`;
const HANDOFF = 'http://127.0.0.1:51234/switch-sign-in';
const AUTHORIZE = 'https://api.workos.example/user_management/authorize?client_id=c';
const AUTHKIT = 'https://auth.example.org/?client_id=c';

function policy(): AuthKitNavigationPolicy {
  return new AuthKitNavigationPolicy([SERVER], START, HANDOFF);
}

/** A window that has reached AuthKit's page, the way the server sends it there. */
function onAuthKitPage(): AuthKitNavigationPolicy {
  const reached = policy();
  expect(reached.decide(AUTHORIZE, 'redirect')).toEqual({ kind: 'allow' });
  expect(reached.decide(AUTHKIT, 'redirect')).toEqual({ kind: 'allow' });
  return reached;
}

describe('directProviderFor', () => {
  it.each([
    ['accounts.google.com', 'GoogleOAuth'],
    ['github.com', 'GitHubOAuth'],
    ['GitHub.com', 'GitHubOAuth'],
    ['login.microsoftonline.com', 'MicrosoftOAuth'],
    ['login.live.com', 'MicrosoftOAuth'],
    ['appleid.apple.com', 'AppleOAuth'],
    ['sso.customer.example', null],
    ['google.com.example', null],
  ])('names %s as %s', (host, provider) => {
    expect(directProviderFor(host)).toBe(provider);
  });
});

describe('AuthKitNavigationPolicy', () => {
  it('follows the server to WorkOS and on to AuthKit, then back to the server and this computer', () => {
    const reached = onAuthKitPage();
    expect(reached.decide('https://auth.example.org/sign-up', 'navigate')).toEqual({
      kind: 'allow',
    });
    expect(reached.decide('https://auth.example.org/email-verification', 'navigate')).toEqual({
      kind: 'allow',
    });
    expect(
      reached.decide('https://api.workos.example/user_management/callback?x=1', 'navigate')
    ).toEqual({ kind: 'allow' });
    expect(
      reached.decide(`${SERVER}/gateway/auth/oidc/callback?code=c&state=s`, 'redirect')
    ).toEqual({ kind: 'allow' });
    expect(reached.decide(`${HANDOFF}?code=c&state=s`, 'redirect')).toEqual({ kind: 'allow' });
  });

  it('follows WorkOS through an environment’s own authentication domain to AuthKit on its own', () => {
    const reached = policy();
    const custom = 'https://auth.switch.example/user_management/authorize?client_id=c';
    expect(reached.decide(AUTHORIZE, 'redirect')).toEqual({ kind: 'allow' });
    expect(reached.decide(custom, 'redirect')).toEqual({ kind: 'allow' });
    expect(reached.decide('https://accounts.switch.example/bootstrap?x=1', 'redirect')).toEqual({
      kind: 'allow',
    });
    expect(reached.decide('https://accounts.switch.example/?x=1', 'redirect')).toEqual({
      kind: 'allow',
    });
    expect(reached.decide('https://accounts.switch.example/sign-up', 'navigate')).toEqual({
      kind: 'allow',
    });
    // A provider picked on the page starts from the environment's own domain.
    expect(
      reached.decide(
        'https://auth.switch.example/user_management/authorize?provider=GoogleOAuth',
        'navigate'
      )
    ).toEqual({ kind: 'allow' });
    expect(
      reached.decide('https://accounts.google.com/o/oauth2/v2/auth?client_id=x', 'redirect')
    ).toMatchObject({ kind: 'browser', handOff: { provider: 'GoogleOAuth' } });
    // Once AuthKit's page is known, no redirect adds another WorkOS host.
    expect(
      onAuthKitPage().decide('https://evil.example/user_management/authorize', 'redirect')
    ).toMatchObject({ kind: 'browser' });
  });

  it.each([
    ['https://accounts.google.com/o/oauth2/v2/auth?client_id=x', 'GoogleOAuth'],
    ['https://github.com/login/oauth/authorize?client_id=x', 'GitHubOAuth'],
    ['https://login.microsoftonline.com/common/oauth2/v2.0/authorize', 'MicrosoftOAuth'],
    ['https://appleid.apple.com/auth/authorize', 'AppleOAuth'],
  ])('sends %s to the browser, straight to %s', (url, provider) => {
    const reached = onAuthKitPage();
    expect(reached.decide(url, 'redirect')).toEqual({
      kind: 'browser',
      handOff: { provider, loginHint: null, host: new URL(url).hostname },
    });
    // Picked with a link on the page rather than through WorkOS, the same.
    expect(onAuthKitPage().decide(url, 'navigate')).toMatchObject({
      kind: 'browser',
      handOff: { provider },
    });
  });

  it('sends an organization’s own sign-in to the browser, from the address typed', () => {
    const reached = onAuthKitPage();
    expect(
      reached.decide(
        'https://sso.customer.example/saml/login?login_hint=ada%40customer.example',
        'redirect'
      )
    ).toEqual({
      kind: 'browser',
      handOff: { provider: null, loginHint: 'ada@customer.example', host: 'sso.customer.example' },
    });
  });

  it('takes no hint that is not an address', () => {
    expect(
      onAuthKitPage().decide('https://sso.customer.example/?login_hint=not+an+address', 'redirect')
    ).toMatchObject({ kind: 'browser', handOff: { provider: null, loginHint: null } });
  });

  it('takes an identity provider WorkOS sends to straight away for one, not for AuthKit', () => {
    const reached = policy();
    reached.decide(AUTHORIZE, 'redirect');
    expect(reached.decide('https://accounts.google.com/o/oauth2/auth', 'redirect')).toMatchObject({
      kind: 'browser',
      handOff: { provider: 'GoogleOAuth' },
    });
  });

  it('learns AuthKit’s domain once: a later host WorkOS sends to is an identity provider', () => {
    const reached = onAuthKitPage();
    expect(reached.decide('https://api.workos.example/sso/authorize', 'navigate')).toEqual({
      kind: 'allow',
    });
    expect(reached.decide('https://customer.okta.example/sso', 'redirect')).toMatchObject({
      kind: 'browser',
      handOff: { provider: null, host: 'customer.okta.example' },
    });
  });

  it('learns WorkOS only from the server’s own redirect', () => {
    // A link on a page, rather than the server sending it there.
    expect(policy().decide(AUTHORIZE, 'navigate')).toMatchObject({ kind: 'browser' });
    // Nor a host the server did not send to, posing as it.
    const reached = onAuthKitPage();
    expect(
      reached.decide('https://other.example/user_management/authorize', 'redirect')
    ).toMatchObject({ kind: 'browser' });
  });

  it('learns AuthKit only from WorkOS’s redirect', () => {
    const reached = policy();
    expect(reached.decide(AUTHKIT, 'redirect')).toMatchObject({ kind: 'browser' });
  });

  it('learns neither over plain http', () => {
    const reached = policy();
    expect(
      reached.decide('http://api.workos.example/user_management/authorize', 'redirect')
    ).toMatchObject({ kind: 'browser' });
  });

  it('follows the server to the host its sign-in returns to', () => {
    const reached = policy();
    const hop = 'https://switch-gateway.example.com/gateway/auth/oidc/login?on_callback_host=1';
    expect(reached.decide(hop, 'redirect')).toEqual({ kind: 'allow' });
    expect(reached.decide(AUTHORIZE, 'redirect')).toEqual({ kind: 'allow' });
    expect(reached.decide(AUTHKIT, 'redirect')).toEqual({ kind: 'allow' });
    expect(
      reached.decide('https://switch-gateway.example.com/gateway/auth/oidc/callback', 'redirect')
    ).toEqual({ kind: 'allow' });
  });

  it('counts the page it opens on as the server’s', () => {
    const reached = new AuthKitNavigationPolicy(
      [],
      'https://switch-gateway.example.com/gateway/auth/oidc/login',
      HANDOFF
    );
    expect(reached.decide(AUTHORIZE, 'redirect')).toEqual({ kind: 'allow' });
  });

  it.each(['javascript:alert(1)', 'switchdash://open', 'file:///etc/passwd', 'not a url'])(
    'refuses %s without starting anything',
    (url) => {
      expect(onAuthKitPage().decide(url, 'navigate')).toEqual({ kind: 'block' });
    }
  );

  it('hands back only to the address it was given on this computer', () => {
    expect(
      onAuthKitPage().decide('http://127.0.0.1:51234/elsewhere?code=c', 'redirect')
    ).toMatchObject({ kind: 'browser' });
  });

  describe('a page asking for a new window', () => {
    it('starts an identity provider’s sign-in again in the browser', () => {
      expect(onAuthKitPage().windowOpen('https://github.com/login/oauth/authorize')).toEqual({
        kind: 'browser',
        handOff: { provider: 'GitHubOAuth', loginHint: null, host: 'github.com' },
      });
    });

    it('opens any other web link in the browser, as a link', () => {
      expect(onAuthKitPage().windowOpen('https://workos.example/legal/terms')).toEqual({
        kind: 'link',
      });
    });

    it('refuses anything that is not a web page', () => {
      expect(onAuthKitPage().windowOpen('file:///etc/passwd')).toEqual({ kind: 'block' });
    });
  });
});
