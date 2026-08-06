import Link from 'next/link';

import './globals.css';

export const metadata = {
  title: '회의록',
  description: '회의 녹음을 자동으로 전사·요약하는 사내 도구',
};

export default function RootLayout({ children }) {
  return (
    <html lang="ko">
      <body>
        <div className="shell">
          <header className="site-header">
            <div className="site-head-row">
              <div>
                <h1 className="site-title">
                  <Link href="/">회의록</Link>
                </h1>
                <p className="site-sub">녹음 · 전사 · 요약 — 전 과정 로컬 처리</p>
              </div>
              {/* 태그 관리(5단계)로 가는 유일한 경로. 링크가 없으면 페이지를 만들어도
                  주소를 아는 사람만 쓸 수 있다. */}
              <nav className="site-nav">
                <Link href="/settings/tags">태그 관리</Link>
              </nav>
            </div>
          </header>
          <main>{children}</main>
        </div>
      </body>
    </html>
  );
}
