// 프런트엔드 회귀 한 줄 진입점 — 번들 빌드 → 하네스 3개 → **부정 대조군**.
//
// 왜 이것이 저장소에 있나 (8단계 이월 — 6·7단계 spec)
// ────────────────────────────────────────────────────────────────────────────
// playwright/chromium 이 사고 대응으로 금지된 상태라 브라우저를 쓸 수 없다. 대신
// jsdom 위에 **실물 페이지 모듈**을 진짜 React 로 마운트하고, 스텁은 네트워크·브라우저
// API 경계에만 둔다. 6·7단계에서 이 방식으로 만든 회귀 자산이 80건을 넘겼는데 전부
// 스크래치에 있어 세션이 끝나면 사라졌다. 그래서 편입한다.
//
// 실행
// ────────────────────────────────────────────────────────────────────────────
//     ./web/tests/run.sh            # 호스트 node 가 낡아도 된다(node:20-alpine 컨테이너)
//     npm test                      # 이미 node 20 + node_modules 가 있다면
//
// 부정 대조군(`--no-negative` 로 끌 수 있다)
// ────────────────────────────────────────────────────────────────────────────
// 하네스가 **위양성이 아님**을 증명한다. `web/` 사본에 고친 내용을 되돌리는 변조를
// 넣고 같은 하네스를 돌려 **반드시 FAIL 하는지** 본다. 통과해 버리는 변조가 있으면
// 그 테스트는 아무것도 지키지 않고 있다는 뜻이므로 여기서 실패로 보고한다.

import { spawn } from 'node:child_process';
import { rmSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { buildBundle } from './build.mjs';
import { MUTATIONS, buildMutant } from './mutate.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const withNegative = !process.argv.includes('--no-negative');

function run(file, { cwd = here } = {}) {
  return new Promise((done) => {
    const child = spawn(process.execPath, [file], { cwd, stdio: ['ignore', 'pipe', 'pipe'] });
    let out = '';
    child.stdout.on('data', (d) => (out += d));
    child.stderr.on('data', (d) => (out += d));
    child.on('close', (code) => done({ code, out }));
  });
}

const countPass = (out) => (out.match(/^PASS /gm) || []).length;
const countFail = (out) => (out.match(/^FAIL /gm) || []).length;

// ── 1. 본 검증 ───────────────────────────────────────────────────────────────

await buildBundle('stage6');
await buildBundle('stage7');

const HARNESSES = ['stage6-harness.mjs', 'stage7-harness.mjs', 'stage8-harness.mjs'];

let pass = 0;
let fail = 0;
for (const name of HARNESSES) {
  const { code, out } = await run(resolve(here, name));
  process.stdout.write(out);
  pass += countPass(out);
  fail += countFail(out);
  if (code !== 0 && countFail(out) === 0) {
    console.log(`FAIL  ${name} 가 비정상 종료했다 (code=${code})`);
    fail += 1;
  }
}

console.log(`\n────────────────────────────────────────`);
console.log(`본 검증: ${pass} PASS / ${fail} FAIL`);

// ── 2. 부정 대조군 ───────────────────────────────────────────────────────────

let negFail = 0;
if (withNegative) {
  console.log(`\n부정 대조군 ${MUTATIONS.length}건 — 변조하면 반드시 FAIL 해야 한다`);
  for (const mutation of MUTATIONS) {
    const root = await buildMutant(mutation);
    await buildBundle(mutation.bundle, root, resolve(root, 'tests', 'build'));
    const { out } = await run(resolve(root, 'tests', mutation.harness), {
      cwd: resolve(root, 'tests'),
    });
    const failed = countFail(out);
    const passed = countPass(out);
    const ok = failed > 0;
    if (!ok) negFail += 1;
    console.log(
      `${ok ? 'PASS' : 'FAIL'}  [neg] ${mutation.name} — 변조본에서 ${failed}건 FAIL` +
        (ok ? '' : '  ← 이 테스트는 아무것도 지키지 않는다')
    );
    if (!ok) {
      // 하네스가 아예 돌지 못한 경우와 "변조해도 통과"를 구분할 수 있어야 한다.
      console.log(
        passed + failed === 0
          ? `      (하네스가 실행되지 못했다 — 아래 출력)\n${out.trim().split('\n').slice(-12).join('\n')}`
          : `      (${passed}건이 그대로 통과했다)`
      );
    }
    rmSync(root, { recursive: true, force: true });
  }
}

console.log(`\n────────────────────────────────────────`);
const total = fail + negFail;
console.log(
  total === 0
    ? `전부 통과 (본 검증 ${pass}건 · 부정 대조군 ${withNegative ? MUTATIONS.length : 0}건)`
    : `${total}건 실패`
);
process.exit(total === 0 ? 0 : 1);
