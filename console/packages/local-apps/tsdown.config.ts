import { defineConfig } from 'tsdown';

export default defineConfig({
  entry: { index: 'src/index.ts' },
  format: ['esm'],
  dts: true,
  deps: {
    neverBundle: ['ws', '@sandboxaq/switch-agent-runtime', '@switch-console/agent-providers'],
  },
  sourcemap: true,
  clean: true,
});
