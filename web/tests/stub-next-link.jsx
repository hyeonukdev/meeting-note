// next/link 대체. 라우팅은 이 하네스의 검증 대상이 아니다.
export default function Link({ href, children, ...rest }) {
  return (
    <a href={href} {...rest}>
      {children}
    </a>
  );
}
