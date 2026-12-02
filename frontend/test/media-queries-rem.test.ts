import { describe, it, expect } from 'vitest';

// A2611-R15: Tailwind v4 breakpoints are rem (`sm` 40rem, `md` 48rem), and rem
// in a media query follows the browser's default font size. A hand-written px
// width query (`max-width: 767px`, `min-width: 768px`) diverges from the
// `sm:`/`md:` variants whenever that default isn't 16 px, and an approximate
// negation leaves a sub-pixel band. Width queries must be rem; negate with
// Level 3 `not all and (min-width: …rem)`.
// node:fs through an untyped dynamic import with local typings: a
// `/// <reference types="node" />` would put Node globals (process, Buffer) into
// the whole tsconfig.app.json program, src/ included, where they don't exist at
// runtime. import.meta.dirname keeps it independent of the working directory.
async function readSource(rel: string): Promise<string> {
  const fs = (await import('node:fs' as string)) as {
    readFileSync(path: string, encoding: 'utf8'): string;
  };
  const dir = (import.meta as unknown as { dirname: string }).dirname;
  return fs.readFileSync(`${dir}/${rel}`, 'utf8');
}

const sources: Record<string, string> = {
  ...(import.meta.glob('../src/**/*.{ts,tsx}', {
    query: '?raw',
    import: 'default',
    eager: true,
  }) as Record<string, string>),
  // Vitest runs with `css: false`, which turns CSS imports (even `?raw`) into
  // empty strings, so the stylesheet is read from disk.
  '../src/index.css': await readSource('../src/index.css'),
};

const PX_WIDTH_QUERY = /\((?:min|max)-width\s*:\s*[\d.]+px\s*\)/g;

describe('width media queries are rem, not px', () => {
  it('scans the stylesheet and the TS sources', () => {
    expect(sources['../src/index.css']).toContain('@media');
    expect(Object.keys(sources).some((p) => p.endsWith('/useIsMobile.ts'))).toBe(true);
  });

  it('no (min|max)-width: <n>px in src/', () => {
    const offenders: string[] = [];
    for (const [path, content] of Object.entries(sources)) {
      for (const m of content.matchAll(PX_WIDTH_QUERY)) offenders.push(`${path}: ${m[0]}`);
    }
    expect(offenders, `px width media queries:\n${offenders.join('\n')}`).toEqual([]);
  });
});
