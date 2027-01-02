import { describe, expect, it } from 'vitest';
import {
  readZuliprc,
  sameZulipOrg,
  ZULIPRC_MAX_LENGTH,
  zulipBotNameRefusal,
  zulipOrgAddress,
  zulipSiteUrl,
} from './zuliprc';

/** Not a real key: 32 characters, the shape Zulip gives one. */
const KEY = 'NotARealKey0123456789abcdefABCDE';

/** What a bot's card offers to download. */
const DOWNLOADED = `[api]
email=switch-bot@zulip.example.com
key=${KEY}
site=https://zulip.example.com
`;

function reason(text: string): string {
  const read = readZuliprc(text, 'bot');
  if (read.kind !== 'refused') throw new Error('expected a refusal');
  return read.reason;
}

describe('readZuliprc', () => {
  it("reads the bot's email, key and site from the zuliprc Zulip gives", () => {
    expect(readZuliprc(DOWNLOADED, 'bot')).toEqual({
      kind: 'read',
      zuliprc: {
        email: 'switch-bot@zulip.example.com',
        key: KEY,
        site: 'https://zulip.example.com',
      },
    });
  });

  it('reads it the way Python reads an INI file', () => {
    // A byte-order mark, Windows line ends, comments, `name: value`, a name
    // in capitals and the indentation a paste from a web page brings along.
    const text = `\uFEFF# made for Switch\r\n  [api]\r\n; the bot\r\n  EMAIL : switch-bot@zulip.example.com\r\n  key=${KEY}\r\n`;

    expect(readZuliprc(text, 'bot')).toEqual({
      kind: 'read',
      zuliprc: { email: 'switch-bot@zulip.example.com', key: KEY, site: null },
    });
  });

  it('reads only [api], and only its email, key and site', () => {
    const text = `[other]
email=someone@zulip.example.com
insecure=true
[api]
email=switch-bot@zulip.example.com
key=${KEY}
site=zulip.example.com
color=blue
`;

    expect(readZuliprc(text, 'bot')).toEqual({
      kind: 'read',
      zuliprc: {
        email: 'switch-bot@zulip.example.com',
        key: KEY,
        site: 'https://zulip.example.com',
      },
    });
  });

  it.each(['insecure', 'cert_bundle', 'client_cert', 'client_cert_key'])(
    'refuses a zuliprc that sets %s, saying why',
    (name) => {
      expect(reason(`${DOWNLOADED}${name}=whatever\n`)).toBe(
        `This zuliprc sets ${name}, which Switch does not support: it always checks the server's certificate and sends none of its own. Use the zuliprc from the bot's card as Zulip gives it.`
      );
    }
  );

  it('names every certificate setting it refuses', () => {
    expect(reason(`${DOWNLOADED}insecure=false\nclient_cert=a\nclient_cert_key=b\n`)).toContain(
      'sets insecure, client_cert and client_cert_key,'
    );
  });

  it.each([
    ['no [api] section', `[other]\nemail=a@b\nkey=${KEY}\n`, /no \[api\] section/],
    ['no email', `[api]\nkey=${KEY}\n`, /no email for the bot/],
    ['an empty email', `[api]\nemail=\nkey=${KEY}\n`, /no email for the bot/],
    ['an email that is not one', `[api]\nemail=switch-bot\nkey=${KEY}\n`, /isn't an email/],
    ['no key', '[api]\nemail=switch-bot@zulip.example.com\n', /no key for the bot/],
    ['a key with a space', '[api]\nemail=a@b\nkey=Not A Key\n', /has a space/],
    ['a setting given twice', `[api]\nemail=a@b\nkey=${KEY}\nkey=${KEY}\n`, /gives key twice/],
    ['a setting before any section', `email=a@b\n[api]\nkey=${KEY}\n`, /line 1 is not a setting/],
    ['a line that is not a setting', `[api]\nemail=a@b\n${KEY}\n`, /line 3 is not a setting/],
    ['text that is not a zuliprc', 'just some words', /line 1 is not a setting/],
    ['nothing at all', '', /no \[api\] section/],
  ])('refuses %s', (_, text, said) => {
    expect(reason(text)).toMatch(said);
  });

  it('refuses text far longer than a zuliprc before reading it', () => {
    expect(reason(`${DOWNLOADED}#${'x'.repeat(ZULIPRC_MAX_LENGTH)}`)).toMatch(/too long/);
  });

  it('never repeats the key or the text it refuses', () => {
    const refusals = [
      `${DOWNLOADED}insecure=true\n`,
      `[api]\nemail=a@b\nkey=${KEY}\nkey=${KEY}x\n`,
      `[api]\nemail=a@b\n${KEY}\n`,
      `${KEY}\n`,
      `[api]\nemail=nope\nkey=${KEY}\n`,
      `[api]\nemail=a@b\nkey=${KEY}\nsite=https://zulip.example.com/${KEY}\n`,
    ];

    for (const text of refusals) expect(reason(text)).not.toContain(KEY);
  });

  it("names a person's account, and where its zuliprc comes from, in a person's zuliprc", () => {
    const read = (text: string) => readZuliprc(text, 'account');

    expect(read(`[api]\nkey=${KEY}\n`)).toEqual({
      kind: 'refused',
      reason: 'This zuliprc has no email for the account.',
    });
    expect(read('[api]\nemail=ada@zulip.example.com\n')).toEqual({
      kind: 'refused',
      reason: 'This zuliprc has no key for the account.',
    });
    expect(read(`[other]\nemail=a@b\nkey=${KEY}\n`)).toEqual({
      kind: 'refused',
      reason: "This isn't a zuliprc: it has no [api] section. Use the one from Account & privacy.",
    });
    expect(read(`${DOWNLOADED}insecure=true\n`)).toMatchObject({
      reason: expect.stringMatching(/Use the zuliprc from Account & privacy as Zulip gives it\.$/),
    });
    expect(read(`${DOWNLOADED}#${'x'.repeat(ZULIPRC_MAX_LENGTH)}`)).toMatchObject({
      reason: expect.stringMatching(/Use the account's own\.$/),
    });
  });

  it("refuses a site with a path, with the site's own sentence", () => {
    expect(reason(DOWNLOADED.replace('site=https://zulip.example.com', '$&/chat'))).toBe(
      "The site in this zuliprc must be the organization's address alone, like https://zulip.example.com, with nothing after it."
    );
  });
});

describe('zulipSiteUrl', () => {
  const site = (raw: string) => zulipSiteUrl(raw, 'The site');

  it.each([
    ['zulip.example.com', 'https://zulip.example.com'],
    ['https://zulip.example.com/', 'https://zulip.example.com'],
    ['https://zulip.example.com/api', 'https://zulip.example.com'],
    ['https://zulip.example.com/api/', 'https://zulip.example.com'],
    ['  https://Zulip.Example.COM:443  ', 'https://zulip.example.com'],
    ['zulip.example.com:8443', 'https://zulip.example.com:8443'],
    ['http://localhost:9991', 'http://localhost:9991'],
  ])('reads %s as %s', (raw, url) => {
    expect(site(raw)).toEqual({ kind: 'address', url });
  });

  it.each([
    ['', 'The site is empty.'],
    ['https://', "The site isn't a web address."],
    ['ftp://zulip.example.com', 'The site must start with https://.'],
    ['https://bot:secret@zulip.example.com', 'The site must not carry a user name or password.'],
  ])('refuses %j', (raw, said) => {
    expect(site(raw)).toEqual({ kind: 'refused', reason: said });
  });

  it.each([
    'https://zulip.example.com/chat',
    'https://zulip.example.com/api/v1',
    'https://zulip.example.com/?realm=x',
    'https://zulip.example.com/#narrow',
  ])('refuses anything after the address, as in %s', (raw) => {
    expect(site(raw)).toMatchObject({ kind: 'refused', reason: expect.stringMatching(/alone/) });
  });
});

describe('zulipOrgAddress', () => {
  it("takes the organization's address from Zulip's address bar", () => {
    expect(zulipOrgAddress('https://zulip.example.com/#narrow/channel/12-general')).toEqual({
      kind: 'address',
      url: 'https://zulip.example.com',
    });
  });

  it('says it is the address that is wrong', () => {
    expect(zulipOrgAddress('https://zulip.example.com/login/')).toEqual({
      kind: 'refused',
      reason:
        "That address must be the organization's address alone, like https://zulip.example.com, with nothing after it.",
    });
  });
});

describe('sameZulipOrg', () => {
  it('compares origins', () => {
    expect(sameZulipOrg('https://zulip.example.com', 'https://ZULIP.example.com:443')).toBe(true);
    expect(sameZulipOrg('https://zulip.example.com', 'https://other.example.com')).toBe(false);
    expect(sameZulipOrg('https://zulip.example.com', 'http://zulip.example.com')).toBe(false);
    expect(sameZulipOrg('not an address', 'https://zulip.example.com')).toBe(false);
  });
});

// The server's own refusals (`name_refusal` in the Zulip bridge's config), word for word, so
// the form never passes a name the server then refuses, or holds back one it takes.
describe('zulipBotNameRefusal', () => {
  it.each([
    ['Switch', null],
    ['  Switch  ', null],
    ['Zürich helper 🤖', null],
    ['Switch|12a', null],
    ['x'.repeat(100), null],
    ['   ', "Give the bot a name: it's the name people tag to reach your agents."],
    ['x'.repeat(101), "The bot's name can be at most 100 characters."],
    ['🤖'.repeat(100), null],
    ['Switch @ work', "Zulip doesn't allow @ in a name."],
    ['"Switch" @ *work*', 'Zulip doesn\'t allow " * @ in a name.'],
    ['Switch\u0007', "The bot's name has a character Zulip doesn't allow in a name."],
    ['Switch\ufdd0', "The bot's name has a character Zulip doesn't allow in a name."],
    ['Switch|12', "Zulip doesn't allow a name that ends in | and a number."],
    ['Switch|١٢', "Zulip doesn't allow a name that ends in | and a number."],
  ])('%j', (name, refusal) => {
    expect(zulipBotNameRefusal(name)).toBe(refusal);
  });
});
