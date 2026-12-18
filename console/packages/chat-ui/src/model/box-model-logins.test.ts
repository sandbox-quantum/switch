import { describe, expect, it } from 'vitest';
import {
  boxLoginCardNote,
  boxLoginFailed,
  boxLoginInUse,
  boxLoginNote,
  boxLoginRemoval,
  boxLoginRemovalDescription,
  boxLoginTakeover,
  boxModelLoginNote,
  boxModelLogins,
  boxModelLoginsOffered,
  boxModelLoginSupport,
  boxModelProviders,
  fittingBoxLogins,
  modelLoginId,
  modelProviderOfLogin,
  ownLogins,
  reportedBoxLogin,
  unlistedModelsNote,
} from './box-model-logins';
import type { ModelProvider } from './model-key-login';
import { noProviderSupport, type ProviderSupport } from './provider-catalogue';
import { registeredSupport } from './registered-provider-support.testing';

function onCloud(id: string, modelProviders: ModelProvider[]): ProviderSupport {
  return {
    ...noProviderSupport(id),
    cloud: { login: 'gateway', browserSignIn: false, loginKinds: ['model-key'], modelProviders },
  };
}

const goose = onCloud('goose', ['anthropic', 'openai', 'amazon-bedrock']);
const qwen = onCloud('qwen', ['amazon-bedrock', 'anthropic']);
const claude = onCloud('claude', ['anthropic']);

const listed = [
  { provider: 'claude', revision: 3, updatedAt: '2026-12-01T10:00:00Z' },
  { provider: 'model:amazon-bedrock', revision: 2, updatedAt: '2026-12-02T10:00:00Z' },
  { provider: 'model:anthropic', revision: 1, updatedAt: null },
  { provider: 'model:mistral', revision: 1, updatedAt: null },
];

describe('box model logins', () => {
  it('are kept under model:<model provider>, apart from providers’ own logins', () => {
    expect(modelLoginId('amazon-bedrock')).toBe('model:amazon-bedrock');
    expect(modelProviderOfLogin('model:vertex')).toBe('vertex');
    expect(modelProviderOfLogin('model:mistral')).toBeNull();
    expect(modelProviderOfLogin('claude')).toBeNull();
    expect(boxModelLogins(listed)).toEqual([
      { modelProvider: 'anthropic', revision: 1, updatedAt: null },
      { modelProvider: 'amazon-bedrock', revision: 2, updatedAt: '2026-12-02T10:00:00Z' },
    ]);
    expect(ownLogins(listed)).toEqual(['claude']);
  });

  it('are offered only on a Switch Cloud box that takes them, with the flag on', () => {
    expect(boxModelLoginsOffered({ flag: true, cloud: true, takesModelLogins: true })).toBe(true);
    expect(boxModelLoginsOffered({ flag: false, cloud: true, takesModelLogins: true })).toBe(false);
    expect(boxModelLoginsOffered({ flag: true, cloud: false, takesModelLogins: true })).toBe(false);
    expect(boxModelLoginsOffered({ flag: true, cloud: true, takesModelLogins: false })).toBe(false);
    expect(boxModelLoginsOffered({ flag: true, cloud: true, takesModelLogins: null })).toBe(false);
  });

  it('are for the model providers some provider on the box can use, with a model and no endpoint', () => {
    expect(boxModelProviders([qwen, claude, noProviderSupport('kiro')])).toEqual([
      'anthropic',
      'amazon-bedrock',
    ]);
    expect(boxModelLoginSupport(['anthropic'])).toEqual({
      providers: ['anthropic'],
      model: 'required',
      baseUrl: false,
    });
  });

  it('fit a provider in the order of its Cloud model providers, unless it has its own login', () => {
    const logins = boxModelLogins(listed);
    expect(fittingBoxLogins(goose, logins, false)).toEqual(['anthropic', 'amazon-bedrock']);
    expect(fittingBoxLogins(qwen, logins, false)).toEqual(['amazon-bedrock', 'anthropic']);
    expect(fittingBoxLogins(goose, logins, true)).toEqual([]);
    expect(fittingBoxLogins(noProviderSupport('kiro'), logins, false)).toEqual([]);
    expect(boxLoginInUse(['anthropic', 'amazon-bedrock'])).toBe('anthropic');
    expect(boxLoginInUse(['anthropic', 'amazon-bedrock'], 'amazon-bedrock')).toBe('amazon-bedrock');
    expect(boxLoginInUse(['anthropic'], 'amazon-bedrock')).toBe('anthropic');
    expect(boxLoginInUse([])).toBeNull();
    expect(boxLoginNote('anthropic')).toBe("Uses the box's Anthropic login");
  });

  it('take over a provider whose own login is removed: the first that fits it, else none', () => {
    const logins = boxModelLogins(listed);
    expect(boxLoginTakeover(goose, logins)).toBe('anthropic');
    expect(boxLoginTakeover(qwen, logins)).toBe('amazon-bedrock');
    expect(boxLoginTakeover(claude, [])).toBeNull();
    expect(boxLoginTakeover(noProviderSupport('kiro'), logins)).toBeNull();
  });

  it('say on a model field that Switch lists no models, naming the box login a provider uses', () => {
    expect(unlistedModelsNote('Switch Cloud', 'amazon-bedrock')).toBe(
      "Enter a model ID; Switch Cloud doesn't list models for the box's Amazon Bedrock login."
    );
    expect(unlistedModelsNote('laptop', null)).toBe(
      "Enter a model alias or ID; Switch doesn't list laptop's models here, so it isn't checked."
    );
  });

  it('say on removal which providers it signs out, and which move to another', () => {
    const logins = boxModelLogins(listed);
    const candidates = [
      { id: 'claude', name: 'Claude Code', support: claude, ownLogin: false },
      { id: 'goose', name: 'Goose', support: goose, ownLogin: false },
      { id: 'qwen', name: 'Qwen Code', support: qwen, ownLogin: false },
      { id: 'pi', name: 'Pi', support: onCloud('pi', ['anthropic']), ownLogin: true },
    ];
    const removal = boxLoginRemoval('anthropic', candidates, logins);
    expect(removal).toEqual({
      signedOut: ['Claude Code'],
      moved: [{ name: 'Goose', to: 'amazon-bedrock' }],
    });
    expect(boxLoginRemovalDescription('anthropic', 'Switch Cloud', removal)).toBe(
      'This signs out Claude Code on Switch Cloud: their agents stop working until you give a login again. ' +
        "Goose moves to the box's Amazon Bedrock login. " +
        'This doesn’t delete the key at Anthropic; revoke it there if it may have leaked.'
    );
    const onlyLogin = boxModelLogins([
      { provider: 'model:anthropic', revision: 1, updatedAt: null },
    ]);
    expect(boxLoginRemoval('anthropic', candidates, onlyLogin).signedOut).toEqual([
      'Claude Code',
      'Goose',
      'Qwen Code',
    ]);
    expect(boxLoginRemovalDescription('xai', 'Switch Cloud', { signedOut: [], moved: [] })).toMatch(
      /^No provider on Switch Cloud uses it now\./
    );
  });

  it('follow the box login the box reported, past a refused first one', () => {
    const logins = boxModelLogins(listed);
    const fitting = fittingBoxLogins(goose, logins, false);
    // The Anthropic login was refused, so the box runs Goose on Bedrock.
    const onBedrock = { signedIn: true, boxModelLogin: 'amazon-bedrock' };
    expect(reportedBoxLogin(onBedrock)).toBe('amazon-bedrock');
    expect(boxLoginInUse(fitting, null, onBedrock)).toBe('amazon-bedrock');
    expect(boxLoginCardNote('amazon-bedrock', onBedrock)).toBe(
      "Uses the box's Amazon Bedrock login"
    );
    // The agent's own pick still wins.
    expect(boxLoginInUse(fitting, 'anthropic', onBedrock)).toBe('anthropic');
    // Signed in some other way: no box login.
    expect(boxLoginInUse(fitting, null, { signedIn: true })).toBeNull();
    // Not reported yet, or not signed in and naming none (a login just given): the first that fits.
    expect(reportedBoxLogin(undefined)).toBeUndefined();
    expect(boxLoginInUse(fitting, null, undefined)).toBe('anthropic');
    expect(boxLoginInUse(fitting, null, { signedIn: false, boxModelLogin: null })).toBe(
      'anthropic'
    );
    // A reported login no longer listed is out of date.
    expect(boxLoginInUse(['anthropic'], null, onBedrock)).toBe('anthropic');
    // A box login the box reported failing says so.
    const refused = { signedIn: false, boxModelLogin: 'anthropic' };
    expect(boxLoginInUse(fitting, null, refused)).toBe('anthropic');
    expect(boxLoginFailed('anthropic', refused)).toBe(true);
    expect(boxLoginFailed('anthropic', onBedrock)).toBe(false);
    expect(boxLoginCardNote('anthropic', refused)).toBe("The box's Anthropic login didn't work");
    expect(boxLoginCardNote(null, refused)).toBeNull();
  });

  it('count no provider not installed on the box as using its login', () => {
    const logins = boxModelLogins([{ provider: 'model:anthropic', revision: 1, updatedAt: null }]);
    const notInstalled = { signedIn: false, installed: false };
    const candidates = [
      { id: 'claude', name: 'Claude Code', support: claude, ownLogin: false },
      { id: 'goose', name: 'Goose', support: goose, ownLogin: false, report: notInstalled },
    ];
    expect(boxLoginRemoval('anthropic', candidates, logins)).toEqual({
      signedOut: ['Claude Code'],
      moved: [],
    });
    // A card says a provider uses the box's login only once it is installed and signed in there.
    expect(boxLoginCardNote('anthropic', notInstalled)).toBeNull();
    expect(boxLoginCardNote('anthropic', undefined)).toBeNull();
    expect(boxLoginCardNote('anthropic', { signedIn: false, installed: true })).toBeNull();
    expect(boxLoginCardNote('anthropic', { signedIn: true, installed: true })).toBe(
      "Uses the box's Anthropic login"
    );
  });

  it('name on removal the providers the box reported using it', () => {
    const logins = boxModelLogins(listed);
    const onBedrock = { signedIn: true, boxModelLogin: 'amazon-bedrock' };
    const candidates = [
      { id: 'claude', name: 'Claude Code', support: claude, ownLogin: false },
      { id: 'goose', name: 'Goose', support: goose, ownLogin: false, report: onBedrock },
      { id: 'qwen', name: 'Qwen Code', support: qwen, ownLogin: false, report: onBedrock },
      {
        id: 'cline',
        name: 'Cline',
        support: onCloud('cline', ['anthropic', 'amazon-bedrock']),
        ownLogin: false,
        report: { signedIn: false, boxModelLogin: 'anthropic' },
      },
    ];
    // Goose passed over the refused Anthropic login: removing Bedrock signs it out, never moves it back.
    const bedrock = boxLoginRemoval('amazon-bedrock', candidates, logins);
    expect(bedrock).toEqual({
      signedOut: ['Goose'],
      moved: [{ name: 'Qwen Code', to: 'anthropic' }],
    });
    expect(boxLoginRemovalDescription('amazon-bedrock', 'Switch Cloud', bedrock)).toMatch(
      /^This signs out Goose on Switch Cloud/
    );
    // Claude Code has not reported yet, so its first fitting login stands; Cline's failing one is still its.
    expect(boxLoginRemoval('anthropic', candidates, logins)).toEqual({
      signedOut: ['Claude Code'],
      moved: [{ name: 'Cline', to: 'amazon-bedrock' }],
    });
  });
});

describe('the box model login form’s note', () => {
  it('says Antigravity uses a box Vertex AI login only at global, where it uses one', () => {
    const antigravity = registeredSupport('antigravity');
    expect(boxModelLoginNote([goose, antigravity])).toBe(
      "Antigravity on Switch Cloud runs on Vertex AI at location global only, where Google serves its Gemini models. It doesn't use a Vertex AI login in any other region."
    );
    const notOnVertex = { ...antigravity, cloud: { ...antigravity.cloud!, modelProviders: [] } };
    expect(boxModelLoginNote([goose, notOnVertex])).toBeNull();
    expect(boxModelLoginNote([onCloud('claude', ['vertex'])])).toBeNull();
  });
});
