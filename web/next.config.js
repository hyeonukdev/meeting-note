/** @type {import('next').NextConfig} */
const nextConfig = {
  // Caddy 뒤 컨테이너에서 돌리므로 standalone 산출물만 실어 이미지를 가볍게 유지한다.
  output: 'standalone',
  reactStrictMode: true,
};

module.exports = nextConfig;
