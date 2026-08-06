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
            <h1 className="site-title">회의록</h1>
            <p className="site-sub">녹음 · 전사 · 요약 — 전 과정 로컬 처리</p>
          </header>
          <main>{children}</main>
        </div>
      </body>
    </html>
  );
}
