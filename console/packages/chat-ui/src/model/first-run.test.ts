import { afterEach, describe, expect, it } from 'vitest';
import {
  clearPendingAccept,
  firstNameOf,
  greeting,
  licenseLines,
  pendingAcceptKey,
} from './first-run';

describe('firstNameOf', () => {
  it('is the first word of a name, capitalised, or null without one', () => {
    expect(firstNameOf('Ada Lovelace')).toBe('Ada');
    expect(firstNameOf('  grace  hopper')).toBe('Grace');
    expect(firstNameOf('')).toBeNull();
    expect(firstNameOf('   ')).toBeNull();
    expect(firstNameOf(null)).toBeNull();
    expect(firstNameOf(undefined)).toBeNull();
  });
});

describe('greeting', () => {
  it('greets the person by first name, or anyone without one', () => {
    expect(greeting('ada lovelace')).toBe(
      'Hi Ada! I’ll be your buddy assistant for anything Switch related.'
    );
    expect(greeting(null)).toBe(
      'Hi there! I’ll be your buddy assistant for anything Switch related.'
    );
  });
});

describe('licenseLines', () => {
  it('asks first for the license when signing up, and says when it changed', () => {
    expect(licenseLines('first')[0]).toMatch(/^First things first – the license/);
    expect(licenseLines('changed')[0]).toMatch(/has changed/);
  });
});

describe('clearPendingAccept', () => {
  afterEach(() => window.sessionStorage.clear());

  it("forgets only that person's pending press", () => {
    window.sessionStorage.setItem(pendingAcceptKey('u1'), 'v2');
    window.sessionStorage.setItem(pendingAcceptKey('u2'), 'v2');
    clearPendingAccept('u1');
    expect(window.sessionStorage.getItem(pendingAcceptKey('u1'))).toBeNull();
    expect(window.sessionStorage.getItem(pendingAcceptKey('u2'))).toBe('v2');
  });
});
