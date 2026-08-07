// 하네스용 번들 빌드 (esbuild).
//
// Next.js 빌드를 흉내 내는 것이 목적이 아니다. **실물 페이지 모듈을 jsdom 에서 실행
// 가능한 ESM 한 덩어리로 묶는 것**만 한다. 브라우저(playwright/chromium)는 쓰지 않는다
// — 2026-08-06 하드 다운 대응으로 금지되어 있고, 그 제약 아래서 증명 범위를 넓히려고
// 만든 것이 이 하네스다.
//
// 스텁은 **Next 런타임 두 개뿐**이다(`next/link`, `next/navigation`). `lib/api.js`,
// `lib/recorder.js`, 두 페이지는 전부 실물이라 번들을 grep 하면 확인된다.

import * as esbuild from 'esbuild';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { mkdirSync } from 'node:fs';

const here = dirname(fileURLToPath(import.meta.url));
const at = (p) => resolve(here, p);

/**
 * @param {string} name  'stage6' | 'stage7'
 * @param {string} root  번들 대상 소스 트리(부정 대조군은 변조된 사본을 넘긴다)
 * @param {string} outDir
 */
export async function buildBundle(name, root = resolve(here, '..'), outDir = at('build')) {
  mkdirSync(outDir, { recursive: true });
  const outfile = resolve(outDir, `${name}.mjs`);
  await esbuild.build({
    entryPoints: [resolve(root, 'tests', `entry-${name}.jsx`)],
    bundle: true,
    format: 'esm',
    platform: 'neutral',
    outfile,
    jsx: 'automatic',
    // react 는 하네스 프로세스가 이미 들고 있다. 번들에 두 벌이 들어가면
    // `createRoot` 와 컴포넌트가 서로 다른 react 를 보게 되어 훅이 깨진다.
    external: ['react', 'react/jsx-runtime', 'react-dom'],
    alias: {
      'next/link': at('stub-next-link.jsx'),
      'next/navigation': at('stub-next-navigation.jsx'),
    },
    // NEXT_PUBLIC_* 는 실제 빌드에서도 이렇게 **상수로 박힌다**(web/Dockerfile 의
    // build arg). 런타임 environment 로는 클라이언트 번들에 닿지 않는다.
    define: {
      'process.env.NEXT_PUBLIC_MAX_RECORD_MINUTES': '"60"',
      'process.env.NEXT_PUBLIC_MAX_EXTENSIONS': '"1"',
      'process.env.NEXT_PUBLIC_WARN_BEFORE_MINUTES': '"5"',
      'process.env.NEXT_PUBLIC_API_BASE': '"/api"',
    },
    logLevel: 'warning',
  });
  return outfile;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  await buildBundle('stage6');
  await buildBundle('stage7');
  console.log('bundle ok');
}
