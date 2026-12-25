import { defineConfig, type Plugin } from 'vite';
import react, { reactCompilerPreset } from '@vitejs/plugin-react';
import babel from '@rolldown/plugin-babel';
import tailwindcss from '@tailwindcss/vite';
import { visualizer } from 'rollup-plugin-visualizer';
import path from 'node:path';
import fs from 'node:fs';
import zlib from 'node:zlib';
import { execSync } from 'node:child_process';

function getFrontendBuild(): string {
  try {
    const sha = execSync('git rev-parse --short HEAD', { encoding: 'utf8' }).trim();
    const date = new Date().toISOString().slice(0, 10);
    return `${sha} · ${date}`;
  } catch {
    return 'unknown';
  }
}

function getAppVersion(): string {
  // Single source of truth: `pyproject.toml`. Cheap regex parse — pulling in
  // a TOML library just for one field would inflate the dev dep surface for
  // no real benefit.
  try {
    const toml = fs.readFileSync(path.resolve(import.meta.dirname, '..', 'pyproject.toml'), 'utf8');
    const m = toml.match(/^version\s*=\s*"([^"]+)"/m);
    return m ? m[1] : 'unknown';
  } catch {
    return 'unknown';
  }
}

// Vite build config for the readsbstats v2 SPA.
//
// - `base` differs between dev and prod: dev is root-mounted (Vite at :5173,
//   no nginx); prod is mounted under /stats/ behind nginx → uvicorn.
// - Code-splitting groups (see below) split the map stack (MapLibre GL +
//   react-map-gl), ECharts and the ACARS decoder out of the shell so pages that
//   don't use them (settings, watchlist, feeders) don't pay the bytes on first
//   paint. The `rsbs-bundle-budget` plugin enforces that at build time.
// - Sourcemaps are OFF — the repo is public and source maps embed absolute
//   developer paths. For one-off prod debugging, set `sourcemap: 'hidden'`
//   temporarily and don't commit the change.
// - `ANALYZE=1 npm run build` emits dist/stats.html for bundle inspection.
// - React Compiler: @vitejs/plugin-react@6 uses Oxc (no Babel). Wire the
//   compiler via `reactCompilerPreset` + `@rolldown/plugin-babel` — the
//   explicit opt-in path documented for v6+.
//
// Chunk table: chunk name -> npm packages (matched by `/node_modules/<pkg>/`
// substring on the resolved module id). It is turned into Rolldown
// `output.codeSplitting.groups` below.
//
// ORDER MATTERS — it is the group priority (first = highest). Rolldown's groups
// capture a matched module AND, recursively, its whole dependency subgraph
// (`includeDependenciesRecursively`, default true), regardless of whether those
// dependencies match the group's own test; a module already claimed by an
// earlier (higher-priority) group is skipped. Vite's legacy `manualChunks`
// callback is migrated by Rolldown into ONE such group with a `name()` function,
// so there is no priority between chunks at all: whichever matched module the
// walker meets first drags its unclaimed dependencies into its chunk. That is
// how `react`/`react-dom` (peer deps of react-map-gl) and Vite's
// `\0vite/preload-helper.js` (used by MapLibre's dynamic imports) ended up in
// `maps` although `vendor` listed them, making the entry statically import the
// ~300 KB-gz map stack. Hence: `vendor` first, the heavy lazy chunks after it.
// Refs: rolldown.rs/in-depth/manual-code-splitting ("Why does the group contain
// modules that don't satisfy the constraints?") and `CodeSplittingGroup.priority`
// / `includeDependenciesRecursively` in rolldown's OutputOptions.codeSplitting.
const _MANUAL_CHUNK_GROUPS: Record<string, readonly string[]> = {
  // Eager shared runtime — MUST stay first (highest priority) so the lazy
  // groups below cannot capture react/react-dom through their dependency walk.
  // react-router-dom v7 is a thin re-export of `react-router`, which holds the
  // actual router code — it must be listed too or the router lands in the
  // shell `index` chunk. `scheduler` is react-dom's runtime dep. The matcher
  // uses `/node_modules/<pkg>/` exactly, so `react` does not swallow
  // `react-dom`/`react-router` (each is listed on its own). Vite's
  // `\0vite/preload-helper.js` (the `__vitePreload` wrapper every lazy
  // `import()` goes through) is added to this group in `_CODE_SPLITTING_GROUPS`.
  vendor: ['react', 'react-dom', 'react-router', 'react-router-dom', 'scheduler'],
  maps: ['maplibre-gl', '@vis.gl/react-maplibre', 'react-map-gl'],
  // echarts v6 ships `core.js`/`charts.js`/`components.js`/`renderers.js` as
  // top-level *files* (not directories), so the old `echarts/core` +
  // trailing-slash matcher never matched and echarts silently fell
  // into the importing component chunk. Match the whole `echarts` package (its
  // internals live under `echarts/lib/`) plus its `zrender` renderer dep so the
  // chart stack groups into one deterministic `charts` chunk again.
  charts: ['echarts', 'zrender'],
  // Radix primitives are 25-30 KB gz total — isolate so settings/
  // history/feeders pages that don't open dialogs/dropdowns still
  // see them under modulepreload, but the shell stays lean.
  radix: [
    '@radix-ui/react-select',
    '@radix-ui/react-dialog',
    '@radix-ui/react-popover',
    '@radix-ui/react-toggle-group',
    '@radix-ui/react-dropdown-menu',
    '@radix-ui/react-tooltip',
  ],
  // ACARS message decoder — ~53 KB gz chunk (acars-decoder 1.9.7 + pako), 60 KB budget. Lazy-loaded
  // only on VDL2 surfaces (feed page + flight ACARS panel) via hooks/useAcarsDecoder
  // — keep it out of the shell. Budget in _CHUNK_BUDGETS_GZ_KB.
  'vdl2-decoder': ['@airframes/acars-decoder', 'pako'],
};

// Vite virtual module behind every `import()`; it must live with the eager
// shell code, never in a lazy chunk (importing it would then pull that chunk in).
const _PRELOAD_HELPER_ID = '\0vite/preload-helper.js';

const _CODE_SPLITTING_GROUPS = Object.entries(_MANUAL_CHUNK_GROUPS).map(
  ([name, packages], i, all) => ({
    name,
    test: (id: string) =>
      packages.some((pkg) => id.includes(`/node_modules/${pkg}/`)) ||
      (name === 'vendor' && id === _PRELOAD_HELPER_ID),
    priority: all.length - i, // earlier in the table = higher priority
  }),
);

// FE-3 — hard budget on the heavy lazy chunks (gzipped KB, i.e. what the Pi-4
// actually ships over the wire). `maps`, `charts` and `vdl2-decoder` are
// code-split behind page-level dynamic imports and must never load on first
// paint. The plugin fails the build on three regressions:
//   (a) an accidental eager import: the group keeps the package in its named
//       chunk either way, so the chunk does NOT shrink or vanish — the shell
//       just gains a static `import` (and a modulepreload) of it. Caught by
//       walking the static `imports` graph from the entry chunk(s) and failing
//       if any budgeted chunk is reachable (dynamic imports are the intended
//       lazy edges and are ignored). This also catches a grouping mistake like
//       the one described above (react captured by `maps`);
//   (b) a budgeted chunk vanishing altogether (the dependency was removed or
//       the grouping stopped matching it), and
//   (c) a dependency bump bloating the chunk past its ceiling.
// Ceilings sit ~15-20% above current size so routine patch bumps don't trip it
// but a structural regression does. Update deliberately when a dep grows for a
// real reason.
const _CHUNK_BUDGETS_GZ_KB: Record<string, number> = {
  maps: 340,
  charts: 230,
  'vdl2-decoder': 60, // ~53 KB gz (acars-decoder 1.9.7 + pako); ceiling ~15% above current. 1.10 would be ~68 KB: see dependabot ignore
};

function bundleBudget(): Plugin {
  return {
    name: 'rsbs-bundle-budget',
    generateBundle(_options, bundle) {
      const violations: string[] = [];
      const seen = new Set<string>();
      for (const file of Object.values(bundle)) {
        if (file.type !== 'chunk') continue;
        const budget = _CHUNK_BUDGETS_GZ_KB[file.name];
        if (budget === undefined) continue;
        seen.add(file.name);
        const gzKb = zlib.gzipSync(file.code).length / 1024;
        if (gzKb > budget) {
          violations.push(`  ${file.name}: ${gzKb.toFixed(1)} KB gz > budget ${budget} KB`);
        }
      }
      for (const name of Object.keys(_CHUNK_BUDGETS_GZ_KB)) {
        if (!seen.has(name)) {
          violations.push(
            `  ${name}: chunk missing — grouping broke or the dependency was removed`,
          );
        }
      }
      // (a) Reachability: walk STATIC imports from every entry chunk. Dynamic
      // imports (`dynamicImports`) are the intended lazy edges and are ignored.
      const byFile = new Map<string, { name: string; imports: string[] }>();
      const entries: string[] = [];
      for (const [fileName, file] of Object.entries(bundle)) {
        if (file.type !== 'chunk') continue;
        byFile.set(fileName, { name: file.name, imports: file.imports });
        if (file.isEntry) entries.push(fileName);
      }
      const via = new Map<string, string>(); // chunk -> the chunk that statically imports it
      const visited = new Set<string>();
      const stack = [...entries];
      while (stack.length > 0) {
        const cur = stack.pop() as string;
        if (visited.has(cur)) continue;
        visited.add(cur);
        const chunk = byFile.get(cur);
        if (!chunk) continue;
        if (_CHUNK_BUDGETS_GZ_KB[chunk.name] !== undefined) {
          const trail = [cur];
          for (let p = via.get(cur); p !== undefined; p = via.get(p)) trail.unshift(p);
          violations.push(
            `  ${chunk.name}: statically reachable from the entry chunk — an eager import is pulling it into first paint (${trail.join(' -> ')})`,
          );
        }
        for (const dep of chunk.imports) {
          if (!visited.has(dep) && !via.has(dep)) via.set(dep, cur);
          stack.push(dep);
        }
      }
      if (violations.length > 0) {
        this.error(`bundle-size budget exceeded:\n${violations.join('\n')}`);
      }
    },
  };
}

export default defineConfig(({ command }) => ({
  plugins: [
    react(),
    babel({ presets: [reactCompilerPreset()] }),
    tailwindcss(),
    command === 'build' ? bundleBudget() : null,
    process.env.ANALYZE
      ? visualizer({ filename: 'dist/stats.html', gzipSize: true, brotliSize: true })
      : null,
  ].filter(Boolean),
  // Production base = '/stats/' (nginx subpath). Dev base = '/' (root).
  // Was '/stats/v2/' during the v1 coexistence period; flipped to '/stats/'
  // at v2.0.0 cutover when the Jinja UI was deleted.
  base: command === 'build' ? '/stats/' : '/',
  define: {
    __FRONTEND_BUILD__: JSON.stringify(getFrontendBuild()),
    __APP_VERSION__: JSON.stringify(getAppVersion()),
  },
  resolve: {
    alias: { '@': path.resolve(import.meta.dirname, './src') },
  },
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
    sourcemap: false,
    // Bumped from 600 → 1500 (KB raw) at v2.4.0 — two lazy-loaded chunks
    // legitimately exceed the default: `charts` (ECharts core, 572 KB raw /
    // 192 KB gz, since v2.2.0) and `maps` (maplibre-gl + react-map-gl, ~1.2
    // MB raw / 327 KB gz). Both are gated behind page-specific dynamic
    // imports and never load on Stats/History/Settings/Watchlist/Feeders/
    // Gallery first paint. The warning's signal is gone for these two.
    chunkSizeWarningLimit: 1500,
    rolldownOptions: {
      output: {
        // Replaces `manualChunks` (deprecated in Rolldown, and without group
        // priority) — see the comment above `_MANUAL_CHUNK_GROUPS`.
        codeSplitting: { groups: _CODE_SPLITTING_GROUPS },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8080', changeOrigin: false },
    },
  },
}));
