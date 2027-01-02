import { describe, expect, it } from 'vitest';
import { kiroAccountName, kiroSignInOptions, KIRO_SIGN_IN_DRAFT } from './kiro-sign-in';

describe('the account a Kiro sign-in is started with', () => {
  it('sends no choice for a Builder ID, so an older controller signs in as before', () => {
    expect(kiroSignInOptions(KIRO_SIGN_IN_DRAFT)).toEqual({ options: {} });
    expect(kiroAccountName('builder-id')).toBe('AWS Builder ID');
  });

  it('sends Google or GitHub as the social provider', () => {
    for (const via of ['google', 'github'] as const)
      expect(kiroSignInOptions({ ...KIRO_SIGN_IN_DRAFT, via })).toEqual({
        options: { kiro: { via } },
      });
    expect(kiroAccountName('github')).toBe('GitHub');
  });

  it("sends Identity Center's start URL and region, and says what is missing or wrong", () => {
    const idc = (startUrl: string, region: string) =>
      kiroSignInOptions({ via: 'identity-center', startUrl, region });
    expect(idc(' https://my-org.awsapps.com/start ', ' eu-west-1 ')).toEqual({
      options: {
        kiro: {
          via: 'identity-center',
          start_url: 'https://my-org.awsapps.com/start',
          region: 'eu-west-1',
        },
      },
    });
    expect(idc('', 'eu-west-1')).toEqual({
      problem: "Enter your organization's Identity Center start URL.",
    });
    expect(idc('my-org', 'eu-west-1')).toEqual({ problem: 'The start URL is not a web address.' });
    expect(idc('http://my-org.awsapps.com/start', 'eu-west-1')).toEqual({
      problem: 'The start URL must start with https://.',
    });
    expect(idc('https://my-org.awsapps.com/start', '')).toMatchObject({
      problem: expect.stringContaining('region'),
    });
    expect(idc('https://my-org.awsapps.com/start', 'Ireland')).toEqual({
      problem: "Ireland is not an AWS region's name.",
    });
    expect(kiroAccountName('identity-center')).toBe('IAM Identity Center');
  });
});
