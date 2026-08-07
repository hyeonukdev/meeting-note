// 부정 대조군 — 고친 것을 되돌린 사본을 만들어 하네스가 실제로 잡는지 본다.
//
// 왜 사본을 **생성**하나
// ────────────────────────────────────────────────────────────────────────────
// 6·7단계에서는 `web/` 트리를 통째로 복사해 손으로 고친 디렉터리(`neg`, `neg7`)를
// 스크래치에 두었다. 저장소에 넣으면 화면 코드가 두 벌이 되고, 원본이 바뀌는 순간
// 대조군이 조용히 낡는다. 그래서 **변조를 문자열 치환으로 기술**하고 실행 시점에
// 사본을 만든다. 치환 대상 문자열이 사라지면 아래에서 즉시 던지므로, 코드가 바뀌면
// 대조군도 함께 갱신할 수밖에 없다 — 낡은 채로 통과하는 경로가 없다.

import {
  cpSync,
  mkdtempSync,
  readFileSync,
  writeFileSync,
  rmSync,
  symlinkSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { dirname, resolve, join } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const WEB = resolve(here, '..');

/**
 * 변조 목록.
 *
 *   name    : 보고에 쓰는 이름
 *   harness : 이 변조를 잡아야 하는 하네스
 *   bundle  : 그 하네스가 읽는 번들 이름
 *   edits   : [파일, 찾을 문자열, 바꿀 문자열]
 */
export const MUTATIONS = [
  {
    // 6단계 1차 반려의 심장. 심사자가 3b(역순 경합)를 만들어 이 자물쇠가
    // load-bearing 임을 증명했다 — 구현자 시나리오 3은 이것을 지워도 통과했다.
    name: '이중 업로드 자물쇠 제거 (finalizedRef)',
    harness: 'stage6-harness.mjs',
    bundle: 'stage6',
    edits: [
      [
        'app/page.jsx',
        'if (finalizedRef.current.has(stopped.sessionId)) return;',
        '// (부정 대조군) 자물쇠 제거',
      ],
    ],
  },
  {
    // 6단계 1차 BLOCKER 그 자체: 자동 종료가 업로드로 이어지지 않는다.
    name: '자동 종료 → 업로드 배선 제거 (onAutoStop)',
    harness: 'stage6-harness.mjs',
    bundle: 'stage6',
    edits: [['app/page.jsx', 'autoStopRef.current?.(stopped);', '/* (부정 대조군) */']],
  },
  {
    // 7단계 이월을 되돌린다 — 복구 버튼이 녹음 중 잠긴다.
    name: '복구 버튼을 다시 busy 로 잠금',
    harness: 'stage6-harness.mjs',
    bundle: 'stage6',
    edits: [
      [
        'app/page.jsx',
        'disabled={uploading || recoverBusy === session.id}\n                    onClick={() => uploadRecovered(session)}',
        'disabled={busy || recoverBusy === session.id}\n                    onClick={() => uploadRecovered(session)}',
      ],
    ],
  },
  {
    // 8단계 이월 (5) 를 되돌린다 — 복구 업로드 중 녹음을 끝낼 수 없다.
    name: '녹음 종료 버튼을 다시 uploading 으로 잠금',
    harness: 'stage6-harness.mjs',
    bundle: 'stage6',
    edits: [
      [
        'app/page.jsx',
        "disabled={rec.state === REC_STOPPING}\n                  onClick={stopAndUpload}",
        "disabled={rec.state === REC_STOPPING || uploading}\n                  onClick={stopAndUpload}",
      ],
    ],
  },
  {
    // 7단계 인수기준: 오디오가 있으면 플레이어가 그려진다.
    name: '오디오 플레이어 제거',
    harness: 'stage7-harness.mjs',
    bundle: 'stage7',
    edits: [['app/meetings/[id]/page.jsx', '{detail.audio_available ? (', '{false ? (']],
  },
  {
    // 사람 수정 요약 보호: 409 를 확인 창으로 받아 force 로 재전송하는 경로.
    name: '409 확인 경로 제거',
    harness: 'stage7-harness.mjs',
    bundle: 'stage7',
    edits: [['app/meetings/[id]/page.jsx', 'if (err.status !== 409 ', 'if (err.status !== 40999 ']],
  },
  {
    // 빈 전사 DONE 을 정상 요약과 구별하는 배지.
    name: '빈 전사 배지 제거',
    harness: 'stage7-harness.mjs',
    bundle: 'stage7',
    edits: [["app/page.jsx", "{m.status === 'DONE' && m.chunk_total === 0 ? (", '{false ? (']],
  },
  {
    // 8단계 완료 기준 1 — 전사본의 `화자 N` 라벨.
    name: '화자 라벨 렌더링 제거',
    harness: 'stage8-harness.mjs',
    bundle: 'stage7',
    edits: [['app/meetings/[id]/page.jsx', '{seg.speaker ? (', '{false ? (']],
  },
  {
    // PRD 6.3 — DIARIZING 은 진행률을 낼 수 없다.
    name: 'DIARIZING 에 전사 진행률(100%)을 그대로 표시',
    harness: 'stage8-harness.mjs',
    bundle: 'stage7',
    edits: [
      [
        'app/meetings/[id]/page.jsx',
        "if (live.status === 'DIARIZING') return '';",
        '// (부정 대조군)',
      ],
    ],
  },
  {
    // 8단계 judge BLOCKER 를 되돌린다 — 설정으로 끔/실패를 다시 한 문구로 합친다.
    // 되돌리면 실패한 회의가 화면에서 "하지 않음"으로 단정된다. 분기가 없으면
    // `[2b]` 가 FAIL 하는 것을 보이기 위한 대조군이다.
    name: '설정으로 끔 / 실패 분기 제거 (다시 "하지 않음" 하나로)',
    harness: 'stage8-harness.mjs',
    bundle: 'stage7',
    edits: [
      [
        'app/meetings/[id]/page.jsx',
        "{detail.diarization_backend === 'none'\n                  ? '설정으로 끔'\n                  : detail.diarization_backend === 'failed'\n                    ? '실패 (라벨 없이 진행)'\n                    : `적용함 (${detail.diarization_backend})`}",
        "{detail.diarization_backend === 'none' || detail.diarization_backend === 'failed'\n                  ? '하지 않음'\n                  : detail.diarization_backend}",
      ],
    ],
  },
  {
    // 8단계 이월 (4) — D-0 문구가 실제 삭제 시각보다 앞선다.
    name: 'D-0 배지를 다시 "오디오 오늘 삭제"로',
    harness: 'stage8-harness.mjs',
    bundle: 'stage7',
    edits: [
      ["lib/api.js", "{ text: '오디오 삭제 예정', tone: 'soon' }", "{ text: '오디오 오늘 삭제', tone: 'soon' }"],
    ],
  },
];

const SKIP = new Set(['node_modules', '.next', 'build']);

/** 변조된 `web/` 사본을 만들고 그 경로를 돌려준다. */
export async function buildMutant(mutation) {
  const root = mkdtempSync(join(tmpdir(), 'mn-neg-'));
  cpSync(WEB, root, {
    recursive: true,
    filter: (src) => !SKIP.has(src.split('/').pop()),
  });
  // node_modules 는 복사하지 않고 원본을 가리킨다(수백 MB × 10회를 피한다).
  symlinkSync(resolve(WEB, 'node_modules'), resolve(root, 'node_modules'), 'dir');
  // 하네스 자신은 **원본을 그대로 쓴다** — 대조군에서 테스트까지 바뀌면 의미가 없다.
  for (const [file, find, replace] of mutation.edits) {
    const path = resolve(root, file);
    const before = readFileSync(path, 'utf8');
    if (!before.includes(find)) {
      rmSync(root, { recursive: true, force: true });
      throw new Error(
        `부정 대조군 '${mutation.name}': ${file} 에서 다음을 찾지 못했다 —\n  ${find}\n` +
          '코드가 바뀌었다면 이 변조도 함께 갱신해야 한다(대조군이 낡으면 조용히 통과한다).'
      );
    }
    writeFileSync(path, before.replace(find, replace), 'utf8');
  }
  return root;
}
