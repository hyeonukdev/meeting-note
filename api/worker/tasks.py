"""Celery 엔트리포인트 — `celery -A worker.tasks worker -B` 가 이 모듈을 찾는다.

상태 전이 (PRD 6.2) — 8단계에서 `DIARIZING` 이 붙어 완성되었다:

    QUEUED → NORMALIZING → TRANSCRIBING n% → DIARIZING → TRANSCRIBED
             → SUMMARIZING k/m → DONE
                  ↘ FAILED (error 기록, 이전 단계 산출물 보존)

`TRANSCRIBED` 는 종단 상태가 아니라 **PRD D11 의 재시도 분기점**이다 — 전사(45~80분)와
요약(3~5분)의 비용 차가 20배 이상이라 한 트랜잭션으로 묶는 것은 설계 결함이다. 그래서
전사가 끝나는 즉시 커밋하고, 요약이 실패해도 전사는 살아 있게 한다. 그 분기점을 쓰는
것이 7단계의 `resummarize` 태스크다(이 파일 맨 아래 — PRD 14장이 배정한 자리).

**전사 커밋은 화자분리보다 먼저 한다.** 상태만 `DIARIZING` 으로 두고 세그먼트·전문을
먼저 커밋하므로, 화자분리 도중 워커가 죽어도 45~80분짜리 전사는 남는다(좌초 레코드는
`cleanup.reclaim_stranded` 가 8시간 뒤 FAILED 로 회수하고, 사용자는 "요약만 재시도"로
3~5분에 끝낼 수 있다). 화면에 보이는 순서는 PRD 6.2 그대로 `TRANSCRIBING → DIARIZING
→ TRANSCRIBED` 다.

**자동 재시도를 하지 않는다** (PRD D11). celery `retry` 를 쓰지 않고 실패 이유를
`error` 에 남긴다. 같은 오디오는 같은 이유로 다시 실패하며 CPU/GPU 만 태운다. 재시도는
사람이 상세 화면의 두 버튼("요약만 재시도"/"전체 재처리")으로 지시한다.

일일 정리(beat)는 `worker/cleanup.py` 에 있고, 이 모듈이 그것을 import 해 등록한다 —
celery 는 `-A worker.tasks` 로 이 파일만 찾기 때문이다.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from celery.signals import worker_ready
from sqlalchemy import delete, select

from app.celery_app import PROCESS_MEETING_TASK, RESUMMARIZE_TASK, celery_app
from app.config import AUDIO_DIR, LLM_MODEL, WHISPER_MODEL
from app.db import SessionLocal, init_db
from app.models import (
    STATUS_DIARIZING,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_NORMALIZING,
    STATUS_SUMMARIZING,
    STATUS_TRANSCRIBED,
    STATUS_TRANSCRIBING,
    ActionItem,
    Meeting,
    Summary,
    Transcript,
    auto_title,
)
from worker.audio import AudioError, check_duration_limit, normalized_wav, probe_duration_sec
from worker.diarize import (
    BACKEND_FAILED,
    BACKEND_NONE,
    apply_speaker_labels,
    diarize,
    estimate_eta_sec,
    resolve_backend,
)

# beat 태스크 등록 (PRD 5.2). celery 는 `-A worker.tasks` 로 이 모듈만 import 하므로,
# 여기서 끌어오지 않으면 `worker.cleanup.daily_cleanup` 이 워커에 등록되지 않고
# beat 가 보낸 메시지가 `NotRegistered` 로 버려진다. `cleanup` 은 이 모듈을 import
# 하지 않으므로(app.celery_app 만 본다) 순환이 생기지 않는다.
from worker import cleanup  # noqa: F401
from worker.summarize import SummarizeError, SummaryResult, chunk, refine

# 액션아이템 중복 판정에 쓰는 정규화. **요약 쪽과 같은 함수를 쓴다** — 두 곳이 다른
# 정규화를 쓰면 "요약 안에서는 중복이 아닌데 저장에서는 중복"인 항목이 생긴다.
from worker.summarize import _norm_key as norm_key
from worker.tagging import (
    TagMaster,
    apply_tags,
    build_initial_prompt,
    classify,
    load_master,
    meeting_type_value,
)
from worker.transcribe import TranscriptResult, transcribe

log = logging.getLogger(__name__)

# celery CLI 가 인식하는 이름으로 노출한다.
app = celery_app

# ETA = 남은 오디오 길이 × 계수 (PRD 6.3). **상수만 쓴다.**
# 실측 누적 학습은 9단계였고 2026-08-07 사용자 결정으로 잘라냈다(Phase 2). `proc_sec`
# 은 계속 기록하지만 그것을 되먹이는 코드는 만들지 않는다.
# 화자분리 계수(0.25)는 `worker/diarize.py::DIARIZE_ETA_FACTOR` 에 있다 — 그 값을 쓰는
# 곳이 그 모듈이고, 두 계수를 한 파일에 모으면 어느 쪽이 어디에 쓰이는지 흐려진다.
TRANSCRIBE_ETA_FACTOR = 1.0

# 이미 전사까지 끝난 레코드에 태스크가 다시 도착했을 때 전사를 건너뛸 상태.
# `task_acks_late=True`(PRD 6.4) 이므로 워커가 크래시하면 같은 메시지가 다시 배달될 수
# 있다. 45~80분짜리 전사를 중복 수행하지 않기 위한 방어다. **건너뛰는 것은 전사뿐이고,
# 요약은 이어서 수행한다** — 요약 도중 크래시했을 때 `TRANSCRIBED`/`SUMMARIZING` 에
# 영구히 머무르면 사용자는 진행 막대만 보게 된다. 요약은 3~5분이라 중복 비용이 작다.
# 재처리(7단계)는 상태를 되돌린 뒤 큐잉하므로 이 가드에 걸리지 않는다.
#
# `DIARIZING` 도 포함한다(8단계). 그 상태에서 전사본은 이미 커밋되어 있으므로 다시
# 배달된 메시지가 전사를 되풀이할 이유가 없다. 대가는 **화자 라벨이 없는 채로 요약까지
# 진행된다**는 것인데, 라벨은 보조 정보이고(PRD 17장) 요약 프롬프트에 들어가지도
# 않으므로 45~80분 CPU 를 다시 태우는 쪽이 훨씬 나쁘다.
_TRANSCRIBE_DONE_STATUSES = (STATUS_DIARIZING, STATUS_TRANSCRIBED, STATUS_SUMMARIZING)

# error 컬럼에 남길 메시지 상한. 트레이스백 전체가 UI 로 흘러나가지 않게 자른다.
_ERROR_MAX_CHARS = 1000

# 전사 결과가 비어 있을 때 요약 자리에 남기는 문장. `error` 가 아니라 `summary_md` 다 —
# 처리는 정상적으로 끝났고, 녹음에 말소리가 없었다는 것이 결과다.
EMPTY_TRANSCRIPT_SUMMARY = (
    "전사된 발화가 없어 요약할 내용이 없습니다. "
    "녹음에 말소리가 담겼는지, 마이크 입력이 정상이었는지 확인해 주세요."
)


@worker_ready.connect
def _ensure_schema(**_kwargs) -> None:
    """워커도 기동 시 테이블·시드를 보장한다 (idempotent — `app/db.py::init_db`).

    예전에는 `init_db()` 가 api 에만 있었다. `pg-data` 볼륨을 새로 만든 직후 worker 가
    api 보다 먼저 첫 태스크를 집으면 `UndefinedTable` 로 죽는다 — compose 의 두 서비스는
    db 만 기다릴 뿐 서로를 기다리지 않는다. `depends_on: api` 대신 여기서 보장하는 이유는
    **api 가 죽어도 워커는 독립적으로 정상이어야 하기 때문**이다(호스트 포트는 늘리지
    않는다). 둘이 동시에 create_all 을 돌려 경합하면 한쪽만 실패하고, 그 실패는 다음
    태스크에 영향이 없으므로 로그만 남긴다.
    """
    try:
        init_db()
        log.info("worker: db ready")
    except Exception:
        log.exception("worker: init_db 실패 — api 가 이미 만들었을 수 있다(계속 진행)")


# ── 상태 전이 헬퍼 ───────────────────────────────────────────────────────────


def _fail(session, meeting_id: int, message: str) -> None:
    """FAILED + error 기록 (PRD 6.2·D11).

    **이전 단계 산출물을 지우지 않는다.** 원본 오디오와 (있다면) 전사 레코드는 그대로
    남긴다 — 재처리·요약만 재시도(7단계)가 그것을 재사용한다. 세션이 깨진 트랜잭션에
    있을 수 있으므로 rollback 후 레코드를 다시 읽는다.
    """
    log.error("meeting_id=%s FAILED — %s", meeting_id, message)
    try:
        session.rollback()
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            return
        meeting.status = STATUS_FAILED
        meeting.error = message[:_ERROR_MAX_CHARS]
        meeting.eta_sec = None  # 실패한 작업의 남은 시간은 의미가 없다
        session.commit()
    except Exception:  # DB 자체가 죽은 경우 — 로그가 유일한 기록이다
        log.exception("FAILED 기록마저 실패했다 meeting_id=%s", meeting_id)
        session.rollback()


def _store_transcript(
    session,
    meeting: Meeting,
    result: TranscriptResult,
    proc_sec: int,
    *,
    status: str = STATUS_TRANSCRIBED,
    eta_sec: int | None = None,
) -> None:
    """전사 결과를 즉시 커밋한다 (PRD D11).

    `transcripts` 는 회의 1건당 1행(UNIQUE)이므로 재처리 시 새 행을 만들지 않고 덮는다.

    Args:
        status: 보통 `TRANSCRIBED`. 화자분리를 할 회의는 `DIARIZING` 으로 커밋한다 —
            **전사 산출물을 화자분리보다 먼저 남기기 위해서**다(모듈 최상단 주석).
        eta_sec: `DIARIZING` 은 진행률을 낼 수 없어 예상 소요시간만 보여 준다(PRD 6.3).
    """
    row = session.scalar(select(Transcript).where(Transcript.meeting_id == meeting.id))
    if row is None:
        row = Transcript(meeting_id=meeting.id)
        session.add(row)
    row.full_text = result.full_text
    # [{start, end, text}] — `speaker` 는 화자분리가 끝난 뒤 `_diarize_meeting` 이 덧붙인다.
    row.segments = result.segments

    meeting.status = status
    meeting.progress_pct = 100
    meeting.eta_sec = eta_sec
    meeting.proc_sec = proc_sec  # 오디오길이:처리시간 실측 기록 (학습은 Phase 2)
    meeting.error = None
    session.commit()


def _diarize_meeting(session, meeting: Meeting, wav, segments: list[dict]) -> str:
    """DIARIZING — 세그먼트에 `화자 N` 을 붙인다 (PRD 6.2·D8 · 8단계).

    **실패해도 예외를 내보내지 않는다** (PRD 6.2 "실패 시 경고만 남기고 통과").
    `diarize()` 자체가 예외를 삼키지만, DB 갱신에서 터질 수도 있으므로 여기서 한 겹 더
    막는다 — 화자 라벨 하나 때문에 방금 커밋한 전사와 이어질 요약을 잃지 않는다.

    🛑 **`full_text` 를 건드리지 않는다.** 요약(`worker/summarize.py`)이 읽는 것은
       `full_text` 뿐이므로, 라벨을 `segments[].speaker` 에만 넣는 한 화자 정보는
       요약 프롬프트에 도달할 수 없다(PRD D8·17장 — 부정확한 라벨이 만드는
       "A가 결정했다"류 사실 오류가 잘못된 회의록보다 나쁘다).

    Returns:
        실제로 적용된 백엔드. `meetings.diarization_backend` 에 그대로 들어간다.
        `speechbrain`(라벨 붙임) | `failed`(시도했으나 실패 — 라벨 없이 통과).
        **`none` 은 여기서 나오지 않는다** — 이 함수는 화자분리를 켠 회의에서만 불리고,
        끈 회의는 호출자가 `none` 을 직접 기록한다. 실패를 `none` 으로 적으면 화면이
        "화자분리를 하지 않음"으로 단정한다(`worker/diarize.py` BACKEND_FAILED 주석).
    """
    try:
        result = diarize(wav, segments)

        if result.applied:
            row = session.scalar(
                select(Transcript).where(Transcript.meeting_id == meeting.id)
            )
            if row is not None:
                # 새 리스트를 대입한다 — 제자리 수정은 JSONB 변경 감지가 놓친다.
                row.segments = apply_speaker_labels(row.segments or segments, result.labels)

        meeting.diarization_backend = result.backend
        session.commit()

        if result.warning:
            log.warning("DIARIZING 경고 meeting_id=%s — %s", meeting.id, result.warning)
        log.info(
            "DIARIZING 종료 meeting_id=%s backend=%s 화자=%d명 라벨=%s %.1f초",
            meeting.id,
            result.backend,
            result.speakers,
            "적용" if result.applied else "없음",
            result.elapsed_sec,
        )
        return result.backend
    except Exception:
        log.exception(
            "화자분리 단계에서 예외 — 경고만 남기고 통과한다 meeting_id=%s", meeting.id
        )
        session.rollback()
        try:
            meeting.diarization_backend = BACKEND_FAILED
            session.commit()
        except Exception:
            session.rollback()
        return BACKEND_FAILED


def _summarize_meeting(
    session, meeting: Meeting, full_text: str, master: TagMaster
) -> SummaryResult:
    """TRANSCRIBED → SUMMARIZING k/m → (호출자가 DONE) (PRD 6.2·9장).

    청킹은 여기서 먼저 한다 — `chunk_total` 을 알아야 `청크 k/m` 진행률을 낼 수 있고,
    청크 20개 초과(PRD 9.1 안전장치)는 LLM 을 한 번도 부르지 않고 걸러야 한다.

    진행률은 **청크가 끝날 때마다** 커밋한다. 요약 진행률의 단위가 `청크 k/m` 이므로
    (PRD 6.3) 전사처럼 5초 스로틀을 걸 이유가 없다 — 청크당 수십 초~수 분이라 커밋
    빈도가 이미 그 수준이다.
    """
    chunks = chunk(full_text)  # 청크 20개 초과면 SummarizeError → 호출자가 FAILED
    total = len(chunks)

    if total == 0:
        # **전사본이 비었다 (무음 녹음·전부 VAD 제거).**
        #
        #   예전에는 `refine([])` 가 SummarizeError 를 던져 FAILED 로 끝났다. 그런데
        #   여기까지 오는 데 이미 45~80분의 CPU 전사를 썼고, 그 결과가 "빈 문자열"인
        #   것은 오류가 아니라 사실이다. FAILED 로 떨구면 사용자가 할 수 있는 일은
        #   같은 파일을 다시 올려 45~80분을 처음부터 다시 돌리는 것뿐이다(재요약
        #   버튼은 7단계). 요약할 것이 없다는 사실을 요약 자리에 적고 정상 종료한다.
        #   **LLM 을 한 번도 부르지 않는다.**
        log.warning(
            "meeting_id=%s 전사 내용이 비어 있다 — 요약을 건너뛰고 DONE 으로 끝낸다",
            meeting.id,
        )
        meeting.status = STATUS_SUMMARIZING
        meeting.chunk_done = 0
        meeting.chunk_total = 0
        meeting.eta_sec = None
        meeting.error = None
        session.commit()
        return SummaryResult(summary_md=EMPTY_TRANSCRIPT_SUMMARY, chunk_total=0)

    meeting.status = STATUS_SUMMARIZING
    meeting.progress_pct = 0
    meeting.chunk_done = 0
    meeting.chunk_total = total
    meeting.eta_sec = None  # 첫 청크가 끝나야 청크당 소요시간을 알 수 있다
    meeting.llm_model = LLM_MODEL
    meeting.error = None
    session.commit()
    log.info(
        "SUMMARIZING meeting_id=%s chunks=%d chars=%d model=%s",
        meeting.id,
        total,
        len(full_text),
        LLM_MODEL,
    )

    def on_chunk(done: int, chunk_total: int, elapsed: float) -> None:
        """refine() 이 청크 하나를 끝낼 때마다 부른다. 여기서만 DB 를 갱신한다."""
        meeting.chunk_done = done
        # 99% 로 묶는다 — 100% 는 DONE 커밋과 함께여야 사용자가 "100%인데 안 끝났다"로
        # 오해하지 않는다(전사 진행률과 같은 규칙).
        meeting.progress_pct = min(99, int(done / chunk_total * 100))
        remaining = chunk_total - done
        # 남은 청크 × 지금까지의 청크당 평균. 상수 계수가 아니라 이 회의의 실측이다.
        # 9단계의 "계수 학습"(회의 간 누적)과는 별개이며, 여기서는 아무것도 누적하지 않는다.
        meeting.eta_sec = int(elapsed * remaining) if remaining > 0 else None
        session.commit()
        log.info(
            "SUMMARIZING meeting_id=%s 청크 %d/%d (%.1f초) eta=%s초",
            meeting.id,
            done,
            chunk_total,
            elapsed,
            meeting.eta_sec,
        )

    # 5단계 주입 — 참석자·태그 마스터가 `/api/generate` 의 동적 enum 이 되어 존재하지
    # 않는 담당자·태그를 모델이 문법 수준에서 만들어낼 수 없다(PRD 9.4). 마스터가
    # 비어 있으면 전부 None 이 되어 4단계와 동일하게 동작한다.
    tag_options = {cat.name: cat.values for cat in master.categories if cat.values}
    return refine(
        chunks,
        owners=master.owners or None,
        owner_aliases=master.owner_aliases or None,
        tag_options=tag_options or None,
        # 전사본을 넘겨 **담당자에도 최소 근거 검사**를 건다(6단계 이월 필수 항목).
        # 참석자 태그는 근거가 없으면 폐기되는데 같은 사람에게 일이 배정되는 것은
        # 통과하던 비대칭을 닫는다. 검사 규칙은 태그와 같은 함수를 쓴다.
        transcript=full_text,
        on_chunk=on_chunk,
    )


def _store_summary(
    session, meeting: Meeting, result: SummaryResult, proc_sec: int | None
) -> None:
    """요약 결과를 커밋하고 DONE 으로 전이한다 (PRD 6.2·11장).

    `summaries` 는 회의 1건당 1행(UNIQUE)이므로 재요약 시 새 행을 만들지 않고 덮는다.
    `action_items` 는 여러 행이라 **`source='llm'` 행만 지우고 새로 넣는다** — 사람이
    추가·수정한 행(`source='human'`)을 재요약이 지우면 수정이 한 번에 사라진다.
    PRD 10.2 가 태그에 대해 정한 "`source=human` 우선" 규칙과 같은 원칙이다.

    `tags_existing`/`tags_new` 의 저장은 `_apply_auto_tags` 가 이 함수보다 **먼저**
    수행한다 — 태그는 상태가 아직 `SUMMARIZING` 일 때 붙어야 하고(PRD 6.2 "요약 + 자동
    태깅"), 제목 자동 생성이 그 결과를 읽기 때문이다.

    ── 사람 수정 보호 (7단계 필수 이월, 4·5단계 judge 가 두 번 지적) ─────────────

    예전에는 `row.edited = False` 를 **무조건** 실행했다. 태그에는 `source=human`
    우선 규칙이 있는데 요약에는 아무 보호가 없었고, 6단계까지는 재요약 경로 자체가
    없어 도달 불가였을 뿐이다. 7단계가 그 경로를 만든다.

    보호 규칙: **기존 요약이 `edited=True` 면 본문을 덮지 않는다.** 사용자가 재시도를
    지시하며 덮어쓰기에 동의한 경우, api 가 큐잉 직전에 `edited=False` 로 내려
    (`routers/meetings.py` 의 `_clear_edit_guard`) 보호를 푼다 — **동의를 그 시점에
    데이터로 기록하는 것**이 이 설계의 핵심이다. 워커에 `force` 플래그를 넘기지 않는
    이유는 재배달(`acks_late`)로 같은 메시지가 다시 도착했을 때 옛 동의가 되살아나면
    안 되기 때문이다.
    """
    row = session.scalar(select(Summary).where(Summary.meeting_id == meeting.id))
    protected = row is not None and row.edited

    if protected:
        log.warning(
            "meeting_id=%s 요약이 사람 수정본(edited=True)이라 덮어쓰지 않는다. "
            "덮어쓰려면 상세 화면에서 재시도를 지시하라(그때 확인을 받는다).",
            meeting.id,
        )
    else:
        if row is None:
            row = Summary(meeting_id=meeting.id)
            session.add(row)
        row.summary_md = result.summary_md
        row.discussion = result.discussion
        row.decisions = result.decisions
        row.next_agenda = result.next_agenda
        row.project_notes = result.project_notes
        # 참석자 마스터에 붙이지 못해 비워진 담당자 + 근거를 찾지 못해 제외한 참석자.
        # 여기 남겨야 상세 API·화면이 "N건이 제외됐다"를 보여 줄 수 있다(5·7단계 이월).
        row.owner_dropped = result.dropped_owners or []
        row.edited = False  # LLM 이 새로 쓴 내용이므로 "사람이 수정함" 표시를 되돌린다

    if not protected:
        session.execute(
            delete(ActionItem).where(
                ActionItem.meeting_id == meeting.id, ActionItem.source == "llm"
            )
        )
        # **사람이 손댄 행과 같은 내용을 다시 넣지 않는다** (7단계 필수 이월).
        #   `PATCH /api/meetings/{id}` 는 액션아이템 목록을 통째로 `source='human'` 으로
        #   갈아 끼운다(부분 수정 API 가 없다 — 그것은 Phase 2). 그래서 재요약이
        #   `llm` 행만 지우고 새로 넣으면 **같은 할 일이 human + llm 두 줄로 남는다.**
        #   중복 판정 키는 요약 내부 중복 제거와 같은 (내용, 담당자)다.
        human_keys = {
            (norm_key(item.content or ""), norm_key(item.owner or ""))
            for item in session.execute(
                select(ActionItem).where(
                    ActionItem.meeting_id == meeting.id, ActionItem.source == "human"
                )
            )
            .scalars()
            .all()
        }
        skipped = 0
        for item in result.action_items:
            key = (norm_key(item.get("content") or ""), norm_key(item.get("owner") or ""))
            if key in human_keys:
                skipped += 1
                continue
            session.add(
                ActionItem(
                    meeting_id=meeting.id,
                    content=item.get("content"),
                    owner=item.get("owner") or None,
                    due_date=item.get("due_date") or None,
                    source="llm",
                )
            )
        if skipped:
            log.info(
                "meeting_id=%s 사람이 이미 가진 액션아이템 %d건은 다시 넣지 않는다",
                meeting.id,
                skipped,
            )

    meeting.status = STATUS_DONE
    meeting.progress_pct = 100
    meeting.eta_sec = None
    meeting.chunk_done = result.chunk_total
    meeting.chunk_total = result.chunk_total
    meeting.llm_model = LLM_MODEL
    if proc_sec is not None:
        meeting.proc_sec = proc_sec  # 9단계 ETA 계수 학습이 쓸 실측값 (누적은 9단계)
    meeting.error = None
    session.commit()


def _apply_auto_tags(
    session,
    meeting: Meeting,
    result: SummaryResult,
    master: TagMaster,
    transcript: str | None = None,
) -> None:
    """자동 태깅 + 제목 자동 생성 (PRD 10.2·10.3). `DONE` 전환 **전에** 부른다.

    **실패해도 회의를 FAILED 로 떨구지 않는다.** 전사 45~80분 + 요약 3~5분이 끝난
    회의를 태그 저장 실패 하나로 되돌리는 것은 D11 이 금지한 종류의 비용 불균형이다.
    태그가 없는 회의록은 여전히 쓸모가 있다 — 경고만 남기고 요약 저장으로 넘어간다.
    """
    try:
        # 전사본을 함께 넘겨 **녹취록에 이름이 나오지 않은 참석자 태그를 버린다.**
        # 동적 enum 은 없는 이름을 지어내는 것만 막고, 마스터에 있는 이름을 근거 없이
        # 고르는 것은 막지 못한다(5단계 실측 — tagging.GROUNDED_CATEGORIES 주석).
        #
        # 폐기한 참석자는 `dropped_out` 으로 받아 **`dropped_owners` 와 같은 자리에
        # 실어 보낸다**(7단계 이월 — 참석자 폐기가 로그 한 줄로만 남던 문제).
        # `summaries.owner_dropped` → 상세 화면 배너라는 기존 가시화 경로를 그대로
        # 쓰고 새 경로를 만들지 않는다. 배너 문구는 두 사유를 함께 설명한다.
        dropped_participants: list[str] = []
        assignments = classify(
            result.tags_existing,
            result.tags_new,
            master,
            transcript=transcript,
            dropped_out=dropped_participants,
        )
        for name in dropped_participants:
            if name not in result.dropped_owners:
                result.dropped_owners.append(name)
        if dropped_participants:
            log.warning(
                "meeting_id=%s 근거를 찾지 못해 제외한 참석자 %d명: %s "
                "(상세 화면에 노출한다)",
                meeting.id,
                len(dropped_participants),
                dropped_participants,
            )
        applied = apply_tags(
            session,
            meeting.id,
            assignments,
            dropped_owners=result.dropped_owners,
            # `dropped_owners` 도 같은 근거 검사를 받게 한다 — 그 경로만 검사를
            # 건너뛰면 환각 이름이 참석자 마스터에 항목으로 영구히 남는다.
            transcript=transcript,
        )
        session.flush()

        # 제목 자동 생성 (PRD 10.3): `2026-08-06 주간 정례`.
        # **아직 기본 제목인 회의만** 덮는다. 사용자가 손으로 지은 제목이나 업로드
        # draft 로 이미 회의 유형이 붙은 제목을 자동 태깅이 다시 바꾸면, 재처리
        # 한 번에 제목이 사람 몰래 달라진다.
        #
        # `meeting_type_value` 는 **`status='confirmed'` 인 회의 유형만** 본다.
        # 근거 없는 회의 유형은 이제 `suggested` 로 내려가므로(tagging 의 최소 근거
        # 규칙) 제목까지 번지지 않는다. 실측: 녹취록에 "킥오프"가 0회인데 제목이
        # `2026-08-06 킥오프` 가 됐고, 제목을 되돌릴 UI 는 아직 없다.
        day = meeting.meeting_date
        if day is not None and (meeting.title or "") == auto_title(day):
            kind = meeting_type_value(session, meeting.id)
            if kind:
                meeting.title = auto_title(day, kind)
                log.info("제목 자동 생성 meeting_id=%s → %r", meeting.id, meeting.title)

        session.commit()
        log.info(
            "자동 태깅 완료 meeting_id=%s confirmed=%d suggested=%d",
            meeting.id,
            applied.confirmed,
            applied.suggested,
        )
    except Exception:
        log.exception("자동 태깅 실패 — 요약은 그대로 저장한다 meeting_id=%s", meeting.id)
        session.rollback()


# ── 태스크 ───────────────────────────────────────────────────────────────────


@celery_app.task(name=PROCESS_MEETING_TASK, bind=True)
def process_meeting(self, meeting_id: int) -> dict:
    """정규화 → 전사 → TRANSCRIBED → 요약 → DONE.

    반환값은 celery result backend 에만 남는다. UI 는 DB 만 읽는다(단일 진실 공급원).
    예외를 다시 던지지 않는 이유: 실패는 DB 의 `status=FAILED` + `error` 가 정본이고,
    celery 쪽 FAILURE 상태는 아무도 읽지 않는다. 조용히 끝내 로그를 한 곳으로 모은다.
    """
    session = SessionLocal()
    task_started = time.monotonic()
    try:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            # 레코드 커밋 후에 큐잉하므로 정상 흐름에서는 발생하지 않는다.
            # 예외 상황(수동 삭제 등)에서 재시도해도 살아나지 않으므로 조용히 끝낸다.
            log.warning("process_meeting: 레코드 없음 meeting_id=%s", meeting_id)
            return {"meeting_id": meeting_id, "accepted": False, "reason": "not_found"}

        # **재배달 방어 (PRD D11 "자동 재시도 없음").**
        #
        #   `task_acks_late=True` 라 워커 크래시나 브로커 visibility timeout 으로 같은
        #   메시지가 다시 배달될 수 있다. DONE 은 예전부터 막았지만 **FAILED 에는 가드가
        #   없어** 재배달 한 번이 정규화 → 45~80분 CPU 전사 → GPU 요약을 통째로 다시
        #   돌렸다. 아무도 지시하지 않은 재시도이며, GPU 전력이 상한(390W)에 붙는 구간이
        #   무인으로 재개된다. 실패 재시도는 7단계의 재처리 버튼이 상태를 되돌린 뒤
        #   큐잉하므로 이 가드에 걸리지 않는다.
        if meeting.status in (STATUS_DONE, STATUS_FAILED):
            log.warning(
                "process_meeting: 이미 끝난 레코드(%s) — 재배달로 보고 건너뛴다 "
                "meeting_id=%s (재시도는 사람이 지시한다 — PRD D11)",
                meeting.status,
                meeting.id,
            )
            return {
                "meeting_id": meeting.id,
                "accepted": False,
                "reason": f"already_{meeting.status.lower()}",
            }

        # 태그 마스터를 **한 번만** 읽어 전사 힌트·요약 enum·저장이 같은 스냅숏을 본다.
        # 처리 중에 관리자가 항목을 추가해도 한 회의 안에서 스키마와 저장 기준이
        # 어긋나지 않는다(어긋나면 enum 에 없던 값이 confirmed 로 저장된다).
        master = load_master(session)

        # 전사를 다시 하지 않아도 되는 경우: 재배달(acks_late) 또는 요약 도중 크래시.
        # 전사본이 실제로 남아 있을 때만 건너뛴다 — 상태만 믿고 건너뛰면 빈 요약을 만든다.
        resumed_text: str | None = None
        if meeting.status in _TRANSCRIBE_DONE_STATUSES:
            row = session.scalar(
                select(Transcript).where(Transcript.meeting_id == meeting.id)
            )
            if row is not None and (row.full_text or "").strip():
                resumed_text = row.full_text
                log.warning(
                    "process_meeting: 전사본이 이미 있다 — 전사를 건너뛰고 요약부터 "
                    "진행한다 meeting_id=%s status=%s chars=%d",
                    meeting.id,
                    meeting.status,
                    len(resumed_text),
                )

        if resumed_text is not None:
            # ── SUMMARIZING → DONE (전사 재사용) ─────────────────────────────
            # **proc_sec 을 건드리지 않는다(None).** 이미 들어 있는 값은 전사 실측이고,
            # 요약 시간을 더하면 재요약을 반복할 때마다 값이 부풀어(98초 → 308초 → …)
            # 9단계 ETA 계수 학습이 쓸 데이터가 망가진다. 새로 재는 것도 답이 아니다 —
            # 전사 45~80분이 통계에서 사라진다. 지배항인 전사 실측을 그대로 남긴다.
            summary = _summarize_meeting(session, meeting, resumed_text, master)
            _apply_auto_tags(session, meeting, summary, master, transcript=resumed_text)
            _store_summary(session, meeting, summary, None)
            log.info(
                "DONE meeting_id=%s (전사 재사용) 청크=%d 요약=%.1f초",
                meeting.id,
                summary.chunk_total,
                summary.elapsed_sec,
            )
            return {
                "meeting_id": meeting.id,
                "status": STATUS_DONE,
                "resumed": True,
                "chunks": summary.chunk_total,
            }

        if not meeting.audio_key:
            _fail(session, meeting_id, "오디오 파일 정보가 없습니다.")
            return {"meeting_id": meeting_id, "status": STATUS_FAILED}

        src = Path(AUDIO_DIR) / meeting.audio_key
        if not src.exists():
            # 7일 보관 만료(D9) 후 재처리를 시도한 경우가 대표적이다.
            _fail(session, meeting_id, "오디오 파일이 서버에 없습니다(보관 기간 만료 또는 삭제).")
            return {"meeting_id": meeting_id, "status": STATUS_FAILED}

        # ── NORMALIZING ──────────────────────────────────────────────────────
        meeting.status = STATUS_NORMALIZING
        meeting.progress_pct = 0
        meeting.error = None
        meeting.stt_model = WHISPER_MODEL
        session.commit()
        log.info("NORMALIZING meeting_id=%s audio=%s", meeting.id, meeting.audio_key)

        duration = probe_duration_sec(src)
        # 125분 초과는 정규화·전사 CPU 를 쓰기 전에 거른다 (PRD 12장).
        check_duration_limit(duration)

        meeting.duration_sec = int(round(duration))
        meeting.eta_sec = int(duration * TRANSCRIBE_ETA_FACTOR)
        session.commit()

        last_commit = time.monotonic()

        def on_progress(processed_sec: float, total_sec: float) -> None:
            """transcribe() 가 5초 주기로 부른다 (PRD 6.3). 여기서만 DB 를 갱신한다."""
            nonlocal last_commit
            # 99% 로 묶는다 — 100% 는 TRANSCRIBED 커밋과 함께여야 사용자가 "100%인데
            # 안 끝났다"로 오해하지 않는다.
            pct = min(99, int(processed_sec / total_sec * 100))
            remaining = max(0.0, total_sec - processed_sec)
            meeting.progress_pct = pct
            meeting.eta_sec = int(remaining * TRANSCRIBE_ETA_FACTOR)
            session.commit()
            log.info(
                "TRANSCRIBING meeting_id=%s %d%% (%.0f/%.0f초) eta=%s초 interval=%.1f초",
                meeting.id,
                pct,
                processed_sec,
                total_sec,
                meeting.eta_sec,
                time.monotonic() - last_commit,
            )
            last_commit = time.monotonic()

        # 사내 고유명사 힌트 (PRD 9.5). 태그 마스터의 제품·프로젝트 항목명을 나열한다 —
        # 3단계 전사본에서 `한글과컴퓨터` → `h5` 오인식이 관측됐다. 마스터가 비어 있으면
        # None 이라 3·4단계와 같은 동작이다.
        initial_prompt = build_initial_prompt(master)

        # 화자분리를 할지 먼저 정한다 — 그래야 전사 커밋 시점의 상태를 고를 수 있다.
        # `DIARIZATION=none` 이면 `DIARIZING` 을 아예 지나가지 않는다(PRD 15장 완료기준 5).
        diar_backend, diar_warning = resolve_backend()
        if diar_warning:
            log.warning("meeting_id=%s %s", meeting.id, diar_warning)

        # wav 중간파일은 이 with 블록을 벗어나는 순간 삭제된다 — 예외 경로 포함 (PRD D9).
        # **화자분리도 이 안에서 한다.** 밖으로 나오면 wav 가 이미 지워져 있다.
        with normalized_wav(src) as wav:
            meeting.status = STATUS_TRANSCRIBING
            meeting.progress_pct = 0
            session.commit()
            log.info(
                "TRANSCRIBING 시작 meeting_id=%s duration=%.1f초 wav=%s initial_prompt=%r",
                meeting.id,
                duration,
                wav.name,
                initial_prompt,
            )
            result = transcribe(
                wav,
                language=meeting.language or "ko",
                duration_sec=duration,
                on_progress=on_progress,
                initial_prompt=initial_prompt,
            )

            # ── 전사 결과 즉시 커밋 (D11 의 재시도 분기점) ───────────────────
            # 화자분리를 할 회의는 `DIARIZING` 으로 커밋한다 — 라벨을 붙이기 **전에**
            # 전사본을 남겨야 화자분리 도중 죽어도 45~80분이 사라지지 않는다.
            transcribe_sec = int(time.monotonic() - task_started)
            diarizing = diar_backend != BACKEND_NONE
            _store_transcript(
                session,
                meeting,
                result,
                transcribe_sec,
                status=STATUS_DIARIZING if diarizing else STATUS_TRANSCRIBED,
                # DIARIZING 은 진행률을 낼 수 없다 → 예상 소요시간만 (PRD 6.3, 계수 0.25).
                eta_sec=estimate_eta_sec(duration) if diarizing else None,
            )
            log.info(
                "전사 커밋 meeting_id=%s segments=%d chars=%d duration=%.1f초 proc=%d초 "
                "RTF=%.2f → %s",
                meeting.id,
                len(result.segments),
                len(result.full_text),
                duration,
                transcribe_sec,
                (result.elapsed_sec / duration) if duration > 0 else 0.0,
                STATUS_DIARIZING if diarizing else STATUS_TRANSCRIBED,
            )

            # ── DIARIZING (실패해도 통과 — PRD 6.2) ──────────────────────────
            if diarizing:
                _diarize_meeting(session, meeting, wav, result.segments)
            else:
                # **`none` 이 나오는 유일한 자리다** — 설정으로 껐다는 뜻이고, 실패는
                # `_diarize_meeting` 이 `failed` 로 적는다. 두 경우를 같은 값으로
                # 기록하면 화면이 실패를 "하지 않음"으로 단정한다.
                meeting.diarization_backend = BACKEND_NONE
                session.commit()

        # ── TRANSCRIBED ──────────────────────────────────────────────────────
        if meeting.status != STATUS_TRANSCRIBED:
            meeting.status = STATUS_TRANSCRIBED
            meeting.eta_sec = None  # 요약 ETA 는 아래 요약 루프가 채운다
            session.commit()
        log.info(
            "TRANSCRIBED meeting_id=%s diarization=%s (이어서 SUMMARIZING)",
            meeting.id,
            meeting.diarization_backend,
        )

        # ── SUMMARIZING k/m → DONE ───────────────────────────────────────────
        # 여기서 실패해도 위에서 커밋한 전사본은 그대로 남는다(PRD D11). 상태만
        # FAILED 로 바뀌고, 7단계의 "요약만 재시도" 가 그 전사본을 재사용한다.
        summary = _summarize_meeting(session, meeting, result.full_text, master)
        _apply_auto_tags(session, meeting, summary, master, transcript=result.full_text)
        proc_sec = int(time.monotonic() - task_started)
        _store_summary(session, meeting, summary, proc_sec)

        log.info(
            "DONE meeting_id=%s 청크=%d 요약=%.1f초 전체=%d초 (오디오 %.0f초)",
            meeting.id,
            summary.chunk_total,
            summary.elapsed_sec,
            proc_sec,
            duration,
        )
        return {
            "meeting_id": meeting.id,
            "status": STATUS_DONE,
            "duration_sec": meeting.duration_sec,
            "transcribe_sec": transcribe_sec,
            "proc_sec": proc_sec,
            "segments": len(result.segments),
            "chunks": summary.chunk_total,
        }

    except AudioError as exc:
        # 길이 초과·변환 실패·손상 파일. 메시지가 이미 사용자용 한국어 문장이다.
        _fail(session, meeting_id, str(exc))
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "audio"}
    except SummarizeError as exc:
        # 청크 상한 초과·Ollama 타임아웃·JSON 파싱 실패. 메시지가 사용자용 한국어 문장이다.
        # **전사본은 보존된다**(PRD D11) — _fail 은 아무 산출물도 지우지 않는다.
        _fail(session, meeting_id, str(exc))
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "summarize"}
    except Exception as exc:  # 전사·요약 실패 등 예상 밖의 오류
        log.exception("process_meeting 실패 meeting_id=%s", meeting_id)
        _fail(session, meeting_id, f"처리 중 오류가 발생했습니다: {exc}")
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "unexpected"}
    finally:
        session.close()


# 전사본이 없으면 요약만 재시도할 수 없다. api 가 먼저 걸러내지만(400), 큐에 들어간 뒤
# 전사가 지워졌을 수도 있으므로 워커에서도 확인한다.
NO_TRANSCRIPT_ERROR = (
    "전사본이 없어 요약만 재시도할 수 없습니다. 원본 오디오가 남아 있으면 "
    "'전체 재처리'를 사용해 주세요."
)


@celery_app.task(name=RESUMMARIZE_TASK, bind=True)
def resummarize(self, meeting_id: int) -> dict:
    """**요약만 재시도** — 저장된 전사본을 재사용한다 (PRD D11 · 12장).

    전사(45~80분)와 요약(3~5분)의 비용 차가 20배 이상이라는 것이 D11 의 근거다.
    이 태스크는 오디오를 만지지 않으므로 **7일이 지나 원본이 삭제된 회의에서도 동작한다**
    — 그것이 "회의록 본문은 남는다"(D9)와 짝을 이루는 설계다.

    사람 수정 보호: 사용자가 손본 요약을 덮어쓸지는 **api 가 큐잉 전에 확인**한다
    (`routers/meetings.py`). 여기서는 확인하지 않는다 — 확인을 두 곳에 두면 한 곳이
    낡는다.
    """
    session = SessionLocal()
    try:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            log.warning("resummarize: 레코드 없음 meeting_id=%s", meeting_id)
            return {"meeting_id": meeting_id, "accepted": False, "reason": "not_found"}

        # 재배달 방어 — `process_meeting` 과 같은 규칙(PRD D11 "자동 재시도 없음").
        if meeting.status in (STATUS_DONE, STATUS_FAILED):
            log.warning(
                "resummarize: 이미 끝난 레코드(%s) — 재배달로 보고 건너뛴다 meeting_id=%s",
                meeting.status,
                meeting.id,
            )
            return {
                "meeting_id": meeting.id,
                "accepted": False,
                "reason": f"already_{meeting.status.lower()}",
            }

        row = session.scalar(
            select(Transcript).where(Transcript.meeting_id == meeting.id)
        )
        full_text = (row.full_text or "") if row is not None else ""
        if not full_text.strip():
            _fail(session, meeting_id, NO_TRANSCRIPT_ERROR)
            return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "no_transcript"}

        started = time.monotonic()
        master = load_master(session)
        log.info(
            "RESUMMARIZE 시작 meeting_id=%s chars=%d (전사 재사용 — 오디오를 읽지 않는다)",
            meeting.id,
            len(full_text),
        )

        summary = _summarize_meeting(session, meeting, full_text, master)
        _apply_auto_tags(session, meeting, summary, master, transcript=full_text)
        # **proc_sec 을 건드리지 않는다(None).** 들어 있는 값은 전사 실측이고, 재요약
        # 시간을 덮으면 9단계 ETA 계수 학습이 쓸 지배항이 사라진다(process_meeting 의
        # 전사 재사용 분기와 같은 판단).
        _store_summary(session, meeting, summary, None)

        elapsed = time.monotonic() - started
        log.info(
            "DONE meeting_id=%s (요약만 재시도) 청크=%d %.1f초",
            meeting.id,
            summary.chunk_total,
            elapsed,
        )
        return {
            "meeting_id": meeting.id,
            "status": STATUS_DONE,
            "resummarized": True,
            "chunks": summary.chunk_total,
            "elapsed_sec": int(elapsed),
        }
    except SummarizeError as exc:
        # 전사본은 그대로 남는다(PRD D11) — 다시 "요약만 재시도"를 누를 수 있다.
        _fail(session, meeting_id, str(exc))
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "summarize"}
    except Exception as exc:
        log.exception("resummarize 실패 meeting_id=%s", meeting_id)
        _fail(session, meeting_id, f"요약 중 오류가 발생했습니다: {exc}")
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "unexpected"}
    finally:
        session.close()
