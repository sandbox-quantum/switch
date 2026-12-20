import { defineConfig } from 'tsdown';

// The published package: every client, contract, model and store module built
// on its own, under the same paths the repo imports them by
// (`client/rooms-client` and so on). The repo itself uses the sources.
export default defineConfig({
  entry: ['src/{client,contracts,model,stores}/*.ts', '!src/**/*.test.ts'],
  outDir: 'dist/package',
  unbundle: true,
  format: ['esm'],
  dts: true,
  sourcemap: true,
  clean: true,
});
