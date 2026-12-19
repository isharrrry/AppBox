"""URL 规范化小工具。"""

from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _RepoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            # 仅允许令牌沿同源链路传递。一旦跨源，后续跳转也不能恢复它。
            redirected.remove_header("Authorization")
            origin = http_origin(req.full_url)
            auth = req.get_header("Authorization")
            if auth and origin and origin == http_origin(redirected.full_url):
                redirected.add_unredirected_header("Authorization", auth)
        return redirected


def open_repository_url(request: Request, *, timeout: float):
    return build_opener(_RepoRedirect()).open(request, timeout=timeout)


def http_origin(value: str) -> tuple[str, str, int] | None:
    """比较协议、主机、有效端口，拒绝嵌入认证信息的地址。"""
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or "\\" in parts.netloc or parts.port == 0):
            return None
        return parts.scheme, parts.hostname.encode("idna").decode("ascii"), parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None


def ascii_http_url(value: str) -> str:
    """将 HTTP(S) URL 中的 Unicode 路径/查询编码为可安全传给 urllib 的 ASCII URL。"""
    text = str(value or "").strip()
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return text
    host = (parts.hostname or "").encode("idna").decode("ascii")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="=&%/:?@!$'()*+,;-._~")
    fragment = quote(parts.fragment, safe="=&%/:?@!$'()*+,;-._~")
    return urlunsplit((parts.scheme, netloc, path, query, fragment))
