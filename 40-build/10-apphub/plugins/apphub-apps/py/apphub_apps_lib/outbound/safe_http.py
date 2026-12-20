"""带跨域重定向保护的 HTTP 打开器（下载器与钉盘文本读取共用）。

规则：
- 只允许 http/https；禁止跳转到其它协议，禁止 https → http 降级；
- 跨源跳转时剥离签名/认证等自定义头，只保留基础请求头，避免把临时签名头带给第三方；
- 同源跳转保留原请求头（包括 Authorization 与签名头）。
"""

from __future__ import annotations

import urllib.error
import urllib.request
from urllib.parse import urlsplit

from apphub.application.shared.urls import http_origin

# Range/If-Range 不含凭据，跨源跳转保留可避免续传退化为全量重下。
_KEEP_ON_CROSS_ORIGIN = {
    "user-agent",
    "accept",
    "accept-encoding",
    "content-type",
    "range",
    "if-range",
}


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        current = urlsplit(req.full_url)
        target = urlsplit(str(newurl or ""))
        if target.scheme.lower() not in ("http", "https"):
            raise urllib.error.HTTPError(
                newurl,
                code,
                f"拒绝跳转到非 HTTP(S) 地址：{newurl}",
                headers,
                fp,
            )
        if current.scheme.lower() == "https" and target.scheme.lower() != "https":
            raise urllib.error.HTTPError(
                newurl,
                code,
                "拒绝从 HTTPS 降级跳转到 HTTP",
                headers,
                fp,
            )
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            current_origin = http_origin(req.full_url)
            target_origin = http_origin(redirected.full_url)
            same_origin = current_origin is not None and current_origin == target_origin
            if same_origin:
                # urllib 不复制 add_unredirected_header 的头；同源跳转时按旧行为补回 Authorization。
                auth = req.get_header("Authorization")
                if auth and not redirected.has_header("Authorization"):
                    redirected.add_unredirected_header("Authorization", auth)
            else:
                # 跨域重定向：去掉签名/认证头，避免泄露给第三方。
                keys = {
                    *redirected.headers.keys(),
                    *redirected.unredirected_hdrs.keys(),
                }
                for key in keys:
                    if key.lower() not in _KEEP_ON_CROSS_ORIGIN:
                        redirected.remove_header(key)
        return redirected


def open_safe_url(request: urllib.request.Request, *, timeout: float):
    """用受限重定向策略打开 HTTP(S) 请求。"""
    return urllib.request.build_opener(_SafeRedirectHandler()).open(
        request, timeout=timeout
    )


__all__ = ["open_safe_url"]
