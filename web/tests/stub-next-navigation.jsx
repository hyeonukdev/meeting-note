// next/navigation 대체. 라우팅 자체는 검증 대상이 아니지만 **회의 삭제 후 목록으로
// 돌아가는지**는 검증 대상이라 push 를 기록한다.
export function useParams() {
  return globalThis.__NAV_PARAMS || { id: '61' };
}

export function useRouter() {
  return {
    push: (url) => (globalThis.__NAV_PUSHES ||= []).push(url),
    replace: () => {},
    refresh: () => {},
    back: () => {},
    prefetch: () => {},
  };
}

export function usePathname() {
  return '/meetings/61';
}
