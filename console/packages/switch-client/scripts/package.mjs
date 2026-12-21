// Writes the published package's manifest beside the build (`dist/package`),
// from this package.json: the public name, the version, and exports pointing
// at the built files rather than the sources the repo uses.
import { copyFileSync, readFileSync, writeFileSync } from 'node:fs';

const PUBLIC_NAME = '@sandboxaq/switch-client';
const source = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
if (typeof source.version !== 'string' || source.version === '') {
  throw new Error('package.json has no version to publish: set it before packaging.');
}

const built = (folder) => ({
  types: `./${folder}/*.d.mts`,
  default: `./${folder}/*.mjs`,
});

const manifest = {
  name: PUBLIC_NAME,
  version: source.version,
  description: source.description,
  license: source.license,
  author: source.author,
  repository: {
    type: 'git',
    url: 'git+https://github.com/sandbox-quantum/switch.git',
    directory: 'console/packages/switch-client',
  },
  type: 'module',
  sideEffects: false,
  exports: {
    './client/*': built('client'),
    './contracts/*': built('contracts'),
    './model/*': built('model'),
    './stores/*': built('stores'),
    './package.json': './package.json',
  },
  dependencies: source.dependencies,
};

const out = new URL('../dist/package/', import.meta.url);
writeFileSync(new URL('package.json', out), `${JSON.stringify(manifest, null, 2)}\n`);
copyFileSync(new URL('../README.md', import.meta.url), new URL('README.md', out));
console.log(`${PUBLIC_NAME}@${source.version} ready in dist/package`);
