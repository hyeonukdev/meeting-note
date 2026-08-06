'use client';

// 태그 마스터 관리 (5단계) — 카테고리·항목 CRUD 를 **한 페이지**에서 (PRD 10.2).
//
// 이 화면이 자동 태깅의 정확도를 결정한다. 여기 등록된 참석자·항목만 동적 enum 이 되고
// (PRD 9.4), 제품·프로젝트 항목명이 전사 `initial_prompt` 이 된다(PRD 9.5). 그래서
// "지금 이 값이 자동 태깅에 쓰이는가"를 화면에서 바로 읽을 수 있어야 한다 — 비활성
// 항목은 흐리게 + `비활성` 배지로 구분한다.
//
// 삭제와 비활성화를 나눈 이유는 서버 주석(`app/routers/tags.py`)과 같다: 비활성화는
// 과거 회의록의 분류를 남기고, 삭제는 지운다. 그래서 삭제만 확인을 받는다.

import Link from 'next/link';
import { useCallback, useEffect, useState } from 'react';

import {
  createTagCategory,
  createTagOption,
  deleteTagCategory,
  deleteTagOption,
  listTagCategories,
  patchTagCategory,
  patchTagOption,
} from '../../../lib/api';

const KIND_LABEL = { single: '단일 선택', multi: '다중 선택' };

/** 별칭 입력(쉼표 구분) ↔ 배열. 별칭은 enum 비교 **전에** 흡수된다(PRD 11장). */
function parseAliases(text) {
  return String(text || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

function OptionRow({ option, onPatch, onDelete }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(option.value);
  const [aliases, setAliases] = useState((option.aliases || []).join(', '));
  const [busy, setBusy] = useState(false);

  async function save() {
    setBusy(true);
    try {
      await onPatch(option.id, { value: value.trim(), aliases: parseAliases(aliases) });
      setEditing(false);
    } finally {
      setBusy(false);
    }
  }

  if (editing) {
    return (
      <li className="tag-option-row">
        <input
          className="tag-input"
          type="text"
          value={value}
          aria-label="항목 이름"
          onChange={(e) => setValue(e.target.value)}
        />
        <input
          className="tag-input"
          type="text"
          value={aliases}
          placeholder="별칭 (쉼표 구분)"
          aria-label="별칭"
          onChange={(e) => setAliases(e.target.value)}
        />
        <span className="tag-option-actions">
          <button type="button" className="btn-mini" disabled={busy || !value.trim()} onClick={save}>
            저장
          </button>
          <button
            type="button"
            className="btn-mini"
            disabled={busy}
            onClick={() => {
              setValue(option.value);
              setAliases((option.aliases || []).join(', '));
              setEditing(false);
            }}
          >
            취소
          </button>
        </span>
      </li>
    );
  }

  return (
    <li className={`tag-option-row${option.active ? '' : ' is-inactive'}`}>
      <span className="tag-option-value">
        {option.value}
        {option.active ? null : <span className="badge badge-queued">비활성</span>}
      </span>
      <span className="tag-option-aliases">
        {option.aliases && option.aliases.length ? `별칭: ${option.aliases.join(', ')}` : ''}
      </span>
      <span className="tag-option-actions">
        <button type="button" className="btn-mini" onClick={() => setEditing(true)}>
          수정
        </button>
        <button
          type="button"
          className="btn-mini"
          onClick={() => onPatch(option.id, { active: !option.active })}
        >
          {option.active ? '비활성화' : '활성화'}
        </button>
        <button
          type="button"
          className="btn-mini btn-danger"
          onClick={() => {
            // 삭제는 이 항목이 붙은 과거 회의록의 태그까지 지운다(FK CASCADE).
            if (window.confirm(`'${option.value}' 항목을 삭제할까요?\n이 항목이 붙은 회의의 태그도 함께 사라집니다.`)) {
              onDelete(option.id);
            }
          }}
        >
          삭제
        </button>
      </span>
    </li>
  );
}

function CategoryCard({ category, onReload, onError }) {
  const [newValue, setNewValue] = useState('');
  const [newAliases, setNewAliases] = useState('');
  const [renaming, setRenaming] = useState(false);
  const [name, setName] = useState(category.name);
  const [kind, setKind] = useState(category.kind);
  const [busy, setBusy] = useState(false);

  const run = useCallback(
    async (fn) => {
      setBusy(true);
      onError('');
      try {
        await fn();
        await onReload();
      } catch (err) {
        onError(err.message);
      } finally {
        setBusy(false);
      }
    },
    [onReload, onError],
  );

  return (
    <section className={`card tag-category${category.active ? '' : ' is-inactive'}`}>
      <div className="tag-category-head">
        {renaming ? (
          <>
            <input
              className="tag-input"
              type="text"
              value={name}
              aria-label="카테고리 이름"
              onChange={(e) => setName(e.target.value)}
            />
            <select
              className="tag-input"
              value={kind}
              aria-label="선택 방식"
              onChange={(e) => setKind(e.target.value)}
            >
              <option value="multi">다중 선택</option>
              <option value="single">단일 선택</option>
            </select>
            <button
              type="button"
              className="btn-mini"
              disabled={busy || !name.trim()}
              onClick={() =>
                run(async () => {
                  await patchTagCategory(category.id, { name: name.trim(), kind });
                  setRenaming(false);
                })
              }
            >
              저장
            </button>
            <button
              type="button"
              className="btn-mini"
              onClick={() => {
                setName(category.name);
                setKind(category.kind);
                setRenaming(false);
              }}
            >
              취소
            </button>
          </>
        ) : (
          <>
            <h2 className="card-title tag-category-name">
              {category.name}
              <span className="badge badge-queued">{KIND_LABEL[category.kind] || category.kind}</span>
              {category.active ? null : <span className="badge badge-failed">비활성</span>}
            </h2>
            <span className="tag-option-actions">
              <button type="button" className="btn-mini" onClick={() => setRenaming(true)}>
                수정
              </button>
              <button
                type="button"
                className="btn-mini"
                disabled={busy}
                onClick={() => run(() => patchTagCategory(category.id, { active: !category.active }))}
              >
                {category.active ? '비활성화' : '활성화'}
              </button>
              <button
                type="button"
                className="btn-mini btn-danger"
                disabled={busy}
                onClick={() => {
                  if (
                    window.confirm(
                      `'${category.name}' 카테고리를 삭제할까요?\n항목과 회의에 붙은 태그가 모두 사라집니다.`,
                    )
                  ) {
                    run(() => deleteTagCategory(category.id));
                  }
                }}
              >
                삭제
              </button>
            </span>
          </>
        )}
      </div>

      {category.options && category.options.length ? (
        <ul className="tag-option-list">
          {category.options.map((option) => (
            <OptionRow
              key={option.id}
              option={option}
              onPatch={(id, body) => run(() => patchTagOption(id, body))}
              onDelete={(id) => run(() => deleteTagOption(id))}
            />
          ))}
        </ul>
      ) : (
        <p className="muted">항목이 없습니다. 아래에서 추가하세요.</p>
      )}

      <form
        className="tag-add-row"
        onSubmit={(e) => {
          e.preventDefault();
          const value = newValue.trim();
          if (!value) return;
          run(async () => {
            await createTagOption({
              category_id: category.id,
              value,
              aliases: parseAliases(newAliases),
            });
            setNewValue('');
            setNewAliases('');
          });
        }}
      >
        <input
          className="tag-input"
          type="text"
          value={newValue}
          placeholder="새 항목"
          aria-label={`${category.name} 새 항목`}
          onChange={(e) => setNewValue(e.target.value)}
        />
        <input
          className="tag-input"
          type="text"
          value={newAliases}
          placeholder="별칭 (쉼표 구분, 선택)"
          aria-label={`${category.name} 새 항목 별칭`}
          onChange={(e) => setNewAliases(e.target.value)}
        />
        <button type="submit" className="btn-mini" disabled={busy || !newValue.trim()}>
          추가
        </button>
      </form>
    </section>
  );
}

export default function TagSettings() {
  const [categories, setCategories] = useState([]);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState('');
  const [newName, setNewName] = useState('');
  const [newKind, setNewKind] = useState('multi');
  const [busy, setBusy] = useState(false);

  const reload = useCallback(async () => {
    try {
      const data = await listTagCategories({ includeInactive: true });
      setCategories(data || []);
      setError('');
    } catch (err) {
      setError(err.message);
    } finally {
      setLoaded(true);
    }
  }, []);

  useEffect(() => {
    reload();
  }, [reload]);

  async function addCategory(event) {
    event.preventDefault();
    const name = newName.trim();
    if (!name) return;
    setBusy(true);
    setError('');
    try {
      await createTagCategory({ name, kind: newKind, sort: (categories.length + 1) * 10 });
      setNewName('');
      await reload();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <p className="back-link">
        <Link href="/">← 목록으로</Link>
      </p>

      <section className="card">
        <h2 className="card-title">태그 카테고리 추가</h2>
        <form className="tag-add-row" onSubmit={addCategory}>
          <input
            className="tag-input"
            type="text"
            value={newName}
            placeholder="카테고리 이름"
            aria-label="새 카테고리 이름"
            onChange={(e) => setNewName(e.target.value)}
          />
          <select
            className="tag-input"
            value={newKind}
            aria-label="새 카테고리 선택 방식"
            onChange={(e) => setNewKind(e.target.value)}
          >
            <option value="multi">다중 선택</option>
            <option value="single">단일 선택</option>
          </select>
          <button type="submit" className="btn-mini" disabled={busy || !newName.trim()}>
            추가
          </button>
        </form>
        <p className="hint">
          여기 등록한 항목만 자동 태깅이 고를 수 있습니다. 제품·프로젝트/에픽 항목명은 전사
          단계의 고유명사 힌트로도 쓰입니다.
        </p>
      </section>

      {error ? <p className="msg-error">{error}</p> : null}

      {loaded && categories.length === 0 && !error ? (
        <p className="muted">카테고리가 없습니다.</p>
      ) : null}

      {categories.map((category) => (
        <CategoryCard
          key={category.id}
          category={category}
          onReload={reload}
          onError={setError}
        />
      ))}
    </>
  );
}
